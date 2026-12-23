from dataclasses import replace
from datetime import datetime, timedelta, timezone
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
import hashlib
import json
import os
import threading
import time
import unittest
from unittest.mock import Mock, patch

import yaml
from PIL import Image

from baluard_ai.config import load
from baluard_ai.events import ROUTING_KEY, InvalidEvent, parse_event, read_snapshot
from baluard_ai.main import bind
from baluard_ai.services import ServiceError, infer, message, model_ready
from baluard_ai.worker import Journal, process


def body(**overrides):
    payload = {"camera": "CAM-TEST", "observed_at": datetime.now(timezone.utc).isoformat(),
               "kind": "person", "source": "test", "active": 1,
               "event_id": "detection-001"}
    payload.update(overrides)
    return json.dumps({"schema_version": 1, "routing_key": ROUTING_KEY, "event_id": "delivery-001",
                       "published_at": datetime.now(timezone.utc).isoformat(), "payload": payload}).encode()


RESULT = {"subject_visible": "uncertain", "description": "Silueta poc clara.", "limitations": "Imatge fosca."}


def jpeg():
    stream = BytesIO()
    Image.new("RGB", (1920, 1080), "blue").save(stream, "JPEG")
    return stream.getvalue()


class AI(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        with patch.dict(os.environ, {"RABBITMQ_USER": "test", "RABBITMQ_PASSWORD": "fake",
                                    "TELEGRAM_BOT_TOKEN": "fake", "TELEGRAM_CHAT_ID": "123"}):
            self.cfg = load(Path(__file__).parent.parent / "ai.yaml")
        self.cfg = replace(self.cfg, snapshot_root=self.root, snapshot_wait=0, journal=self.root/"journal.db", dry_run=False)
        self.journal = Journal(self.cfg.journal)
        self.event = parse_event(body(), ROUTING_KEY)

    def store_image(self, event=None):
        event = event or self.event
        folder = self.root / event.camera
        folder.mkdir(exist_ok=True)
        path = folder / event.snapshot_filename
        path.write_bytes(jpeg())
        return path

    def test_contract_uses_original_observed_at_and_ids(self):
        stamp = "2026-01-02T03:04:05.123456+00:00"
        e = parse_event(body(observed_at=stamp, source="cgi"), ROUTING_KEY)
        expected = hashlib.sha256(b'["CAM-TEST","2026-01-02T03:04:05.123456+00:00","person","cgi"]').hexdigest()
        self.assertEqual(e.snapshot_filename, expected + ".jpg")
        self.assertEqual(e.event_id, "detection-001")
        self.assertEqual(e.delivery_id, "delivery-001")
        self.assertFalse(parse_event(body(active=0), ROUTING_KEY).active)

    def test_invalid_messages(self):
        for value in (body(camera="../other"), body(active="1"), body(kind=[]), body(observed_at="2026-01-01"),
                      body(source="abc\n123"), b"{}", b"x" * 70000):
            with self.subTest(value=value[:100]), self.assertRaises(InvalidEvent):
                parse_event(value, ROUTING_KEY)
        with self.assertRaises(InvalidEvent):
            parse_event(body(), "health.other")

    def test_snapshot_identity_resize_and_wait(self):
        self.assertIsNone(read_snapshot(self.root, self.event, 0))
        thread = threading.Thread(target=lambda: (time.sleep(.1), self.store_image()))
        thread.start()
        image = read_snapshot(self.root, self.event, 2)
        thread.join()
        self.assertIsNotNone(image)
        with Image.open(BytesIO(image)) as decoded:
            self.assertEqual(decoded.width, 1280)
            self.assertEqual(decoded.height, 720)

    def test_rejects_symlink_and_corrupt_jpeg(self):
        p = self.store_image()
        target = self.root / "other.jpg"
        p.rename(target)
        p.symlink_to(target)
        self.assertIsNone(read_snapshot(self.root, self.event, 0))
        p.unlink()
        p.write_bytes(b"\xff\xd8garbage\xff\xd9")
        self.assertIsNone(read_snapshot(self.root, self.event, 0))

    def test_own_queue_without_exchange_mutation(self):
        ch = Mock()
        bind(ch, self.cfg.queue)
        ch.exchange_declare.assert_called_once_with(exchange="baluard.events", passive=True)
        args = ch.queue_declare.call_args.kwargs
        self.assertEqual(args["queue"], "baluard.ai.reolink.v1")
        self.assertEqual(args["arguments"]["x-overflow"], "drop-head")
        self.assertEqual(args["arguments"]["x-message-ttl"], 300000)
        self.assertEqual(args["arguments"]["x-max-length"], 100)
        ch.queue_bind.assert_called_once_with(exchange="baluard.events", queue=self.cfg.queue, routing_key=ROUTING_KEY)
        ch.basic_publish.assert_not_called()

    @patch("baluard_ai.worker.send_telegram", return_value=42)
    @patch("baluard_ai.worker.infer", return_value=RESULT)
    def test_end_to_end_and_dedup(self, model, send):
        self.store_image()
        self.assertEqual(process(self.cfg, self.journal, self.event), "sent")
        # A new broker envelope with the same originating detection will not repeat.
        self.assertEqual(process(self.cfg, self.journal, replace(self.event, delivery_id="second")), "duplicate")
        self.assertEqual(self.journal.get(self.event.event_id), ("sent", RESULT))
        model.assert_called_once()
        send.assert_called_once()
        self.assertIn("BALUARD IA", send.call_args.args[1])
        self.assertIn("CAM-TEST", send.call_args.args[1])

    @patch("baluard_ai.worker.send_telegram")
    @patch("baluard_ai.worker.infer")
    def test_filter_stale_and_missing_no_inference(self, model, send):
        self.assertEqual(process(self.cfg, self.journal, replace(self.event, active=False)), "filtered")
        self.assertEqual(process(replace(self.cfg, cameras=frozenset({"other"})), self.journal, self.event), "filtered")
        old = replace(self.event, event_id="old", observed_at=(datetime.now(timezone.utc)-timedelta(days=1)).isoformat())
        self.assertEqual(process(self.cfg, self.journal, old), "stale")
        self.assertEqual(process(self.cfg, self.journal, self.event), "missing_snapshot")
        model.assert_not_called()
        send.assert_not_called()

    @patch("baluard_ai.worker.send_telegram")
    @patch("baluard_ai.worker.infer", return_value=RESULT)
    def test_dry_run_stores_no_send(self, model, send):
        self.store_image()
        self.assertEqual(process(replace(self.cfg, dry_run=True), self.journal, self.event), "dry_run")
        self.assertEqual(self.journal.get(self.event.event_id), ("dry_run", RESULT))
        send.assert_not_called()

    @patch("baluard_ai.worker.send_telegram", side_effect=ServiceError("transport_or_json"))
    @patch("baluard_ai.worker.infer", return_value=RESULT)
    def test_uncertain_telegram_not_repeated(self, model, send):
        self.store_image()
        self.assertEqual(process(self.cfg, self.journal, self.event), "telegram_unknown")
        self.assertEqual(process(self.cfg, self.journal, self.event), "duplicate")
        send.assert_called_once()

    @patch("baluard_ai.worker.send_telegram")
    @patch("baluard_ai.worker.infer")
    def test_recovery_after_interrupted_send(self, model, send):
        self.journal.put(self.event.event_id, "sending", RESULT)
        self.assertEqual(process(self.cfg, self.journal, self.event), "telegram_unknown")
        send.assert_not_called()
        model.assert_not_called()

    @patch("baluard_ai.worker.send_telegram", return_value=43)
    @patch("baluard_ai.worker.infer")
    def test_recovery_after_inference(self, model, send):
        self.journal.put(self.event.event_id, "inferred", RESULT)
        self.assertEqual(process(self.cfg, self.journal, self.event), "sent")
        model.assert_not_called()
        send.assert_called_once()

    @patch("baluard_ai.worker.time.sleep")
    @patch("baluard_ai.worker.send_telegram")
    @patch("baluard_ai.worker.infer", side_effect=ServiceError("invalid_model_output"))
    def test_inference_failure_bounded_and_no_send(self, model, send, sleep):
        self.store_image()
        self.assertEqual(process(self.cfg, self.journal, self.event), "inference_failed")
        self.assertEqual(model.call_count, 2)
        send.assert_not_called()

    @patch("baluard_ai.services.post_json")
    def test_ollama_contract_and_invalid_output(self, post):
        post.return_value = {"capabilities": ["completion", "vision"]}
        model_ready(self.cfg)
        post.return_value = {"message": {"content": json.dumps(RESULT)}}
        self.assertEqual(infer(self.cfg, self.event, b"jpeg"), RESULT)
        url, data, timeout = post.call_args.args
        self.assertTrue(url.endswith("/api/chat"))
        self.assertEqual(data["messages"][1]["images"], ["anBlZw=="])
        self.assertEqual(data["options"]["num_thread"], 6)
        self.assertFalse(data["stream"])
        post.return_value = {"message":{"content":"not JSON"}}
        with self.assertRaises(ServiceError):
            infer(self.cfg, self.event, b"jpeg")

    def test_message_clearly_advisory(self):
        text = message(self.cfg, self.event, RESULT)
        self.assertIn("No concloent", text)
        self.assertIn("no modifica l'alerta original", text)

    def test_compose_uses_read_only_subpath(self):
        c = yaml.safe_load((Path(__file__).parent.parent / "compose.yaml").read_text())
        s = c["services"]["baluard-ai"]
        snap = next(x for x in s["volumes"] if isinstance(x,dict))
        self.assertEqual(snap["volume"]["subpath"], "event-snapshots")
        self.assertTrue(snap["read_only"])
        self.assertTrue(c["volumes"]["snapshots"]["external"])
        self.assertNotIn("ports", s)
        self.assertNotIn("ports", c["services"]["ollama"])


if __name__ == "__main__":
    unittest.main()
