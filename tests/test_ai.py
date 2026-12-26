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
from baluard_ai.services import ServiceError, infer, model_ready
from baluard_ai.worker import Journal, process
from baluard_ai.transport import OUTPUT_KEY, publish as send_event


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
        with patch.dict(os.environ, {"RABBITMQ_USER": "test", "RABBITMQ_PASSWORD": "fake"}):
            self.cfg = load(Path(__file__).parent.parent / "ai.yaml")
        self.cfg = replace(self.cfg, engine="ollama", model="gemma3:4b", snapshot_root=self.root, snapshot_wait=0, journal=self.root/"journal.db", publish_enabled=True, history=replace(self.cfg.history, enabled=False))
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

    @patch("baluard_ai.worker.publish")
    @patch("baluard_ai.worker.infer", return_value=RESULT)
    def test_end_to_end_and_dedup(self, model, publish):
        self.store_image()
        self.assertEqual(process(self.cfg, self.journal, self.event), "published")
        self.assertEqual(process(self.cfg, self.journal, replace(self.event, delivery_id="second")), "duplicate")
        state, result, envelope = self.journal.get(self.event.event_id)
        self.assertEqual((state, result), ("published", RESULT))
        self.assertEqual(envelope["routing_key"], OUTPUT_KEY)
        self.assertEqual(envelope["payload"]["parent_event_id"], self.event.event_id)
        self.assertEqual(envelope["payload"]["parent_delivery_id"], self.event.delivery_id)
        self.assertEqual(envelope["payload"]["source"], "baluard-ai")
        self.assertEqual(envelope["payload"]["priority"], "high")
        self.assertNotEqual(envelope["event_id"], self.event.event_id)
        model.assert_called_once()
        publish.assert_called_once_with(self.cfg, envelope)

    @patch("baluard_ai.worker.publish")
    @patch("baluard_ai.worker.infer")
    def test_filter_stale_and_missing_no_inference(self, model, publish):
        self.assertEqual(process(self.cfg, self.journal, replace(self.event, active=False)), "filtered")
        self.assertEqual(process(replace(self.cfg, cameras=frozenset({"other"})), self.journal, self.event), "filtered")
        old = replace(self.event, event_id="old", observed_at=(datetime.now(timezone.utc)-timedelta(days=1)).isoformat())
        self.assertEqual(process(self.cfg, self.journal, old), "stale")
        self.assertEqual(process(self.cfg, self.journal, self.event), "missing_snapshot")
        model.assert_not_called()
        publish.assert_not_called()

    @patch("baluard_ai.worker.publish")
    @patch("baluard_ai.worker.infer", return_value=RESULT)
    def test_dry_run_stores_no_publish(self, model, publish):
        self.store_image()
        self.assertEqual(process(replace(self.cfg, publish_enabled=False), self.journal, self.event), "dry_run")
        self.assertEqual(self.journal.get(self.event.event_id)[:2], ("dry_run", RESULT))
        publish.assert_not_called()

    @patch("baluard_ai.worker.publish", side_effect=[RuntimeError("confirm lost"), None])
    @patch("baluard_ai.worker.infer", return_value=RESULT)
    def test_confirm_loss_reuses_event_id_and_inference(self, model, publish):
        self.store_image()
        with self.assertRaises(RuntimeError):
            process(self.cfg, self.journal, self.event)
        state, result, envelope = self.journal.get(self.event.event_id)
        self.assertEqual(state, "pending_publish")
        self.assertEqual(process(self.cfg, self.journal, self.event), "published")
        self.assertEqual(publish.call_args_list[0], publish.call_args_list[1])
        self.assertEqual(self.journal.get(self.event.event_id)[2], envelope)
        model.assert_called_once()

    @patch("baluard_ai.worker.time.sleep")
    @patch("baluard_ai.worker.publish")
    @patch("baluard_ai.worker.infer", side_effect=ServiceError("invalid_model_output"))
    def test_inference_failure_bounded_and_no_publish(self, model, publish, sleep):
        self.store_image()
        self.assertEqual(process(self.cfg, self.journal, self.event), "inference_failed")
        self.assertEqual(model.call_count, 2)
        publish.assert_not_called()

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

    def test_publisher_confirm_and_mandatory(self):
        import sys
        from types import SimpleNamespace
        conn = Mock()
        fake_pika = SimpleNamespace(BasicProperties=Mock(return_value="props"))
        envelope = {"routing_key": OUTPUT_KEY, "event_id": "test-output", "payload": {}}
        with patch.dict(sys.modules, {"pika": fake_pika}), patch("baluard_ai.transport.connect", return_value=conn):
            send_event(self.cfg, envelope)
        ch = conn.channel.return_value
        ch.exchange_declare.assert_called_once_with(exchange="baluard.events", passive=True)
        ch.confirm_delivery.assert_called_once()
        kwargs = ch.basic_publish.call_args.kwargs
        self.assertTrue(kwargs["mandatory"])
        self.assertEqual(kwargs["routing_key"], OUTPUT_KEY)
        self.assertEqual(json.loads(kwargs["body"]), envelope)
        fake_pika.BasicProperties.assert_called_once_with(content_type="application/json", delivery_mode=2, message_id="test-output")

    def test_compose_uses_read_only_subpath(self):
        c = yaml.safe_load((Path(__file__).parent.parent / "compose.yaml").read_text())
        s = c["services"]["baluard-ai"]
        snap = next(x for x in s["volumes"] if isinstance(x,dict))
        self.assertEqual(snap["volume"]["subpath"], "event-snapshots")
        self.assertTrue(snap["read_only"])
        self.assertTrue(c["volumes"]["snapshots"]["external"])
        self.assertNotIn("ports", s)
        self.assertNotIn("TELEGRAM_BOT_TOKEN", s["environment"])
        self.assertNotIn("ports", c["services"]["ollama"])


if __name__ == "__main__":
    unittest.main()
