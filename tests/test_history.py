from dataclasses import replace
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import json
import os
import unittest
from unittest.mock import patch

from PIL import Image
import yaml

from baluard_ai.config import load
from baluard_ai.events import parse_event, ROUTING_KEY
from baluard_ai.worker import Journal, process
from baluard_ai.services import ServiceError
from test_ai import body, jpeg, RESULT


class HistoryTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        env = patch.dict(os.environ, {"RABBITMQ_USER": "test", "RABBITMQ_PASSWORD": "fake"})
        env.start()
        self.addCleanup(env.stop)
        self.cfg_path = Path(__file__).parent.parent / "ai.yaml"
        cfg = load(self.cfg_path)
        self.assertTrue(cfg.history.enabled)
        self.cfg = replace(cfg, snapshot_root=self.root/"snapshots", snapshot_wait=0,
                           journal=self.root/"state"/"jobs.sqlite", publish_enabled=True)
        self.journal = Journal(self.cfg.journal)
        self.event = parse_event(body(), ROUTING_KEY)
        folder = self.cfg.snapshot_root / self.event.camera
        folder.mkdir(parents=True)
        self.original = jpeg()
        self.source = folder / self.event.snapshot_filename
        self.source.write_bytes(self.original)
        free = patch("baluard_ai.history.shutil.disk_usage",
                     return_value=SimpleNamespace(free=100 * 1024**3))
        self.disk_usage = free.start()
        self.addCleanup(free.stop)

    def cases(self):
        return list((self.cfg.journal.parent / "ai-history").glob("*/*/*/result.json"))

    @patch("baluard_ai.worker.publish")
    @patch("baluard_ai.worker.infer")
    def test_original_json_annotated_and_duplicate(self, infer, publish):
        infer.return_value = dict(RESULT, detections=[
            {"class": "person", "confidence": .45, "confirmed": False, "bbox": [.1,.1,.3,.7]}])
        self.assertEqual(process(self.cfg,self.journal,self.event), "published")
        self.assertEqual(process(self.cfg,self.journal,self.event), "duplicate")
        self.assertEqual(len(self.cases()), 1)
        p = self.cases()[0]
        record = json.loads(p.read_text())
        self.assertEqual(record["status"], "inferred")
        self.assertEqual(record["model"], "yolox_l")
        self.assertEqual(record["parent_event_id"], self.event.event_id)
        self.assertEqual(record["image_sha256"], sha256(self.original).hexdigest())
        self.assertEqual((p.parent/"original.jpg").read_bytes(), self.original)
        self.assertEqual(self.source.read_bytes(), self.original)
        self.assertEqual(record["inference"]["analysis"]["subject_visible"], "uncertain")
        self.assertEqual(record["inference"]["detections"], infer.return_value["detections"])
        self.assertEqual(record["annotated_image"], "annotated.jpg")
        with Image.open(p.parent/"annotated.jpg") as marked:
            self.assertEqual(marked.size, (1920,1080))
        self.assertEqual(p.stat().st_mode & 0o777, 0o600)
        infer.assert_called_once()
        publish.assert_called_once()
        # The outbox's cleanup is not the dataset's retention policy.
        with self.journal.db() as db:
            db.execute("DELETE FROM jobs")
        self.assertEqual(len(self.cases()), 1)

    @patch("baluard_ai.worker.publish")
    @patch("baluard_ai.worker.infer", return_value=dict(RESULT, subject_visible="no", detections=[]))
    def test_negative_is_archived_even_without_publish(self, infer, publish):
        self.assertEqual(process(replace(self.cfg,publish_enabled=False), self.journal,self.event),"dry_run")
        p = self.cases()[0]
        self.assertEqual(json.loads(p.read_text())["inference"]["analysis"]["subject_visible"],"no")
        publish.assert_not_called()

    @patch("baluard_ai.worker.time.sleep")
    @patch("baluard_ai.worker.publish")
    @patch("baluard_ai.worker.infer", side_effect=ServiceError("detector_failed"))
    def test_failed_inference_keeps_original_without_label(self, infer, publish, sleep):
        self.assertEqual(process(self.cfg,self.journal,self.event),"inference_failed")
        p = self.cases()[0]
        r = json.loads(p.read_text())
        self.assertEqual(r["status"],"inference_failed")
        self.assertIsNone(r["inference"])
        self.assertEqual((p.parent/"original.jpg").read_bytes(), self.original)
        publish.assert_not_called()

    @patch("baluard_ai.worker.publish")
    @patch("baluard_ai.worker.infer", return_value=RESULT)
    def test_low_disk_preserves_flow_and_reports(self, infer,publish):
        self.disk_usage.return_value.free = 1
        with self.assertLogs("baluard.ai.history", level="ERROR") as log:
            self.assertEqual(process(self.cfg,self.journal,self.event),"published")
        self.assertTrue(any("history=low_disk" in line for line in log.output))
        self.assertEqual(len(self.cases()),0)
        publish.assert_called_once()

    @patch("baluard_ai.worker.publish")
    @patch("baluard_ai.worker.infer", return_value=RESULT)
    @patch("baluard_ai.history._write", side_effect=OSError("disk failed"))
    def test_disk_failure_does_not_publish_partial_case(self, write,infer,publish):
        with self.assertLogs("baluard.ai.history",level="ERROR") as log:
            self.assertEqual(process(self.cfg,self.journal,self.event),"published")
        self.assertTrue(any("history=archive_failed" in line for line in log.output))
        self.assertEqual(len(self.cases()),0)
        self.assertEqual(list(self.root.rglob(".partial-*")),[])
        publish.assert_called_once()

    @patch("baluard_ai.worker.publish", side_effect=[RuntimeError("confirm lost"),None])
    @patch("baluard_ai.worker.infer", return_value=RESULT)
    def test_reconnect_keeps_single_archive(self,infer,publish):
        with self.assertRaises(RuntimeError):
            process(self.cfg,self.journal,self.event)
        self.assertEqual(process(self.cfg,self.journal,self.event),"published")
        self.assertEqual(len(self.cases()),1)
        infer.assert_called_once()

    @patch("baluard_ai.worker.publish")
    @patch("baluard_ai.worker.infer", return_value=RESULT)
    def test_explicit_disabled(self,infer,publish):
        cfg=replace(self.cfg,history=replace(self.cfg.history,enabled=False))
        self.assertEqual(process(cfg,self.journal,self.event),"published")
        self.assertEqual(len(self.cases()),0)

    def test_config_compatible_and_validated(self):
        path = self.root/"ai.yaml"
        data = yaml.safe_load(self.cfg_path.read_text())
        data["history"] = {"enabled": False,"annotated": False,"min_free_mib":2048}
        path.write_text(yaml.safe_dump(data))
        self.assertEqual(load(path).history.min_free_mib,2048)
        self.assertFalse(load(path).history.enabled)
        for value in ({"enabled":"false"},{"min_free_mib":0},{"retention_days":7}):
            data["history"]=value
            path.write_text(yaml.safe_dump(data))
            with self.assertRaises(ValueError):
                load(path)
