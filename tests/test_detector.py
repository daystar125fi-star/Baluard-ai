from dataclasses import replace
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import json
import os
import unittest
from unittest.mock import patch

import numpy as np
from PIL import Image
import yaml

from baluard_ai.config import load
from baluard_ai.detector import (grid, decoded_candidates, nms, crops, preprocess,
                                 summarize, detect, detector_profile)
from baluard_ai.cli import manual
from baluard_ai.services import infer, model_ready, ServiceError
from baluard_ai.worker import interpretation
from baluard_ai.events import parse_event, ROUTING_KEY

from test_ai import body


def raw_head(shape, cls, score):
    g, strides = grid(shape)
    raw = np.zeros((1, len(g), 85), dtype=np.float32)
    raw[0, 0, :4] = [4, 4, np.log(4), np.log(4)]
    raw[0, 0, 4] = score
    raw[0, 0, 5+cls] = 1
    return raw


class DetectorTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        env = patch.dict(os.environ, {"RABBITMQ_USER": "test", "RABBITMQ_PASSWORD": "fake"})
        env.start()
        self.addCleanup(env.stop)
        self.config_path = Path(__file__).parent.parent / "ai.yaml"
        self.cfg = replace(load(self.config_path), journal=self.root/"journal.db")
        self.image = Image.new("RGB", (1920,1080), (200,20,10))
        self.raw = BytesIO()
        self.image.save(self.raw, "JPEG")

    def test_existing_yaml_defaults_to_yolox_without_changes(self):
        self.assertEqual(self.cfg.engine, "yolox")
        self.assertEqual(self.cfg.model, "yolox_s")
        self.assertEqual(self.cfg.detector.confidence, .6)
        self.assertEqual(self.cfg.detector.uncertain_confidence, .25)
        self.assertEqual(self.cfg.detector.threads, 4)
        self.assertEqual(self.cfg.kinds, {"person","intrusion_person","vehicle"})
        self.assertEqual(self.cfg.cameras, frozenset())

    def test_optin_ollama_and_invalid_threshold(self):
        data = yaml.safe_load(self.config_path.read_text())
        data["engine"] = "ollama"
        path = self.root/"ai.yaml"
        path.write_text(yaml.safe_dump(data))
        cfg = load(path)
        self.assertEqual((cfg.engine,cfg.model), ("ollama","gemma3:4b"))
        data["detector"] = {"confidence": .2,"uncertain_confidence": .3}
        path.write_text(yaml.safe_dump(data))
        with self.assertRaises(ValueError):
            load(path)

    def test_preprocessing_and_crops(self):
        tensor, ratio = preprocess(self.image,(640,640))
        self.assertEqual(tensor.shape,(1,3,640,640))
        np.testing.assert_array_equal(tensor[0,:,0,0],[10,20,200])
        np.testing.assert_array_equal(tensor[0,:,-1,0],[114,114,114])
        self.assertAlmostEqual(ratio, 1/3)
        tiles=list(crops(self.image,True))
        self.assertEqual(len(tiles),5)
        self.assertEqual(len(list(crops(self.image,False))),1)
        self.assertEqual(tiles[0][0].size,self.image.size)

    def test_raw_class_filtering_and_box_coordinates(self):
        output=raw_head((640,640),0,.8)
        rows=decoded_candidates(output,(640,640),1,(640,640),(0,),.25)
        self.assertEqual(len(rows),1)
        self.assertEqual(rows[0][0],0)
        np.testing.assert_allclose(rows[0][2], [16,16,48,48],atol=1e-5)
        self.assertEqual(decoded_candidates(raw_head((640,640),15,.9),(640,640),1,(640,640),(0,),.25),[])
        with self.assertRaises(ValueError):
            decoded_candidates(np.zeros((1,2,85)),(640,640),1,(640,640),(0,),.25)

    def test_nms_and_ternary_output(self):
        rows=nms([(0,.8,(0,0,20,20)),(0,.7,(1,1,21,21)),(0,.4,(70,70,90,90))])
        self.assertEqual(len(rows),2)
        yes=summarize(rows,(100,100),.6,"person")
        self.assertEqual(yes["subject_visible"],"yes")
        self.assertEqual(yes["detections"][0]["bbox"],[0,0,.2,.2])
        self.assertEqual(summarize(rows[1:],(100,100),.6,"person")["subject_visible"],"uncertain")
        self.assertEqual(summarize([],(100,100),.6,"person")["subject_visible"],"no")

    @patch("baluard_ai.detector.session")
    def test_mock_model_pipeline(self, session):
        net=session.return_value
        net.get_inputs.return_value=[SimpleNamespace(shape=[1,3,640,640],type="tensor(float)",name="images")]
        net.get_outputs.return_value=[SimpleNamespace()]
        net.run.return_value=[raw_head((640,640),0,.8)]
        r=detect(self.cfg,self.raw.getvalue(),"person")
        self.assertEqual(r["subject_visible"],"yes")
        self.assertEqual(net.run.call_count,5)
        r=detect(self.cfg,self.raw.getvalue(),"vehicle")
        self.assertEqual(r["subject_visible"],"no")

    @patch("baluard_ai.detector.detect")
    def test_manual_and_event_preserve_legacy_analysis_contract(self, detect):
        detect.return_value=summarize([(0,.8,(0,0,20,20))],(100,100),.6,"person")
        result=manual(self.cfg,self.raw.getvalue(), "person","CAM-TEST")
        self.assertEqual(result["engine"],"yolox")
        self.assertEqual(set(result["analysis"]),{"subject_visible","description","limitations"})
        self.assertEqual(result["detections"][0]["class"],"person")
        event=parse_event(body(),ROUTING_KEY)
        envelope=interpretation(self.cfg,event,detect.return_value,100,detector_profile(self.cfg))
        self.assertEqual(envelope["payload"]["model"],"yolox_s")
        self.assertEqual(set(envelope["payload"]["analysis"]),{"subject_visible","description","limitations"})
        self.assertEqual(envelope["payload"]["detections"],result["detections"])

    @patch("baluard_ai.detector.ready", side_effect=ValueError("test"))
    def test_missing_model_never_falls_back_to_gemma(self, ready):
        with self.assertRaisesRegex(ServiceError,"detector_unavailable"):
            model_ready(self.cfg)
        with patch("baluard_ai.detector.detect", side_effect=ValueError("test")):
            with self.assertRaisesRegex(ServiceError,"detector_failed"):
                infer(self.cfg,SimpleNamespace(kind="person"),self.raw.getvalue())

    def test_optional_ollama_profile(self):
        compose=yaml.safe_load((Path(__file__).parent.parent/"compose.yaml").read_text())
        self.assertEqual(compose["services"]["ollama"]["profiles"],["gemma"])
        self.assertNotIn("depends_on",compose["services"]["baluard-ai"])
        self.assertIn("./models:/models:ro",compose["services"]["baluard-ai"]["volumes"])
