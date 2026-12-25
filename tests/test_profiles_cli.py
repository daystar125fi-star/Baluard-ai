from dataclasses import replace
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch
import json
import os

from PIL import Image

from baluard_ai.config import load
from baluard_ai.events import normalize_image, image_color_mode
from baluard_ai.profiles import load_profile, ProfileError
from baluard_ai.services import infer, inference_slot, ServiceError, COLOR_NOTE
from baluard_ai.cli import manual

RESULT = {"subject_visible": "yes", "description": "Persona visible.", "limitations": "Cap limitació rellevant."}


class ProfilesAndManual(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        env = patch.dict(os.environ, {"BALUARD_AI_PROFILE_DIR": str(self.root),
                                     "RABBITMQ_USER": "test", "RABBITMQ_PASSWORD": "fake"})
        env.start()
        self.addCleanup(env.stop)
        self.cfg = replace(load(Path(__file__).parent.parent/"ai.yaml"), journal=self.root/"journal.sqlite", engine="ollama", model="gemma3:4b")

    def png(self):
        out = BytesIO()
        Image.new("RGB", (1920,1080), "blue").save(out, "PNG")
        return out.getvalue()

    def test_default_and_per_camera_reload_revision(self):
        a = load_profile("person", "CAM-1")
        self.assertEqual(a.max_side,1280)
        self.assertIn("persona",a.task)
        self.assertIn("mans",a.task)
        self.assertIn("roba",a.task)
        self.assertIn("objecte no identificable",a.task)
        self.assertIn("barba",a.task)
        self.assertIn("cabell",a.task)
        self.assertIn("blanc i negre",a.task)
        (self.root/"camera-context.yaml").write_text(
            "defaults: {max_side: 896}\ncameras:\n  CAM-1:\n    environment: Exterior\n    focus: [postura]\n")
        b = load_profile("person", "CAM-1")
        self.assertEqual(b.max_side,896)
        self.assertEqual(b.context, {"environment":"Exterior", "focus":["postura"]})
        self.assertNotEqual(a.revision,b.revision)
        self.assertEqual(b.revision, load_profile("person","CAM-1").revision)
        self.assertIn("2026-01-02",b.request("2026-01-02T03:04:05+00:00"))
        self.assertNotIn("Exterior",load_profile("person","CAM-2").request())

    def test_location_first_for_all_default_tasks(self):
        for kind in ("general", "person", "intrusion_person", "vehicle"):
            task = load_profile(kind, "CAM-1").task
            with self.subTest(kind=kind):
                self.assertIn("comença description", task)
                self.assertIn("element fix del context", task)
                self.assertIn("relació espacial és clara", task)
                self.assertIn("no es pot confirmar el punt de referència", task)
                self.assertIn("Els exemples no són fets de la foto", task)

    def test_prompt_override_keeps_system_rules(self):
        d = self.root/"prompts"
        d.mkdir()
        (d/"general.txt").write_text("Descriu la qualitat de la imatge.")
        p = load_profile("general")
        self.assertEqual(p.task,"Descriu la qualitat de la imatge.")
        self.assertIn("no evidència",p.system)
        self.assertIn("no facis identificació facial",p.system.lower())

    def test_invalid_profiles_fail_closed(self):
        for raw in ("defaults: {max_side: 12}", "cameras: {../x: {}}", "defaults: {action: siren}", "defaults: [x]"):
            (self.root/"camera-context.yaml").write_text(raw)
            with self.subTest(raw=raw), self.assertRaises(ProfileError):
                load_profile("person","CAM-1")
        with self.assertRaises(ProfileError):
            load_profile("../person")

    def test_manual_png_to_valid_resized_jpeg(self):
        raw = self.png()
        jpeg = normalize_image(raw,896)
        with Image.open(BytesIO(jpeg)) as image:
            self.assertEqual(image.format,"JPEG")
            self.assertEqual(image.size,(896,504))
        with self.assertRaises(ValueError):
            normalize_image(b"not an image")

    def gray(self, watermark=False):
        pic = Image.new("RGB", (192,108), (130,130,130))
        if watermark:
            pic.paste((255,0,0), (0,0,10,5))
        out = BytesIO()
        pic.save(out, "JPEG")
        return out.getvalue()

    def test_detects_monochrome_and_ignores_small_overlay(self):
        self.assertEqual(image_color_mode(self.gray()), "monochrome_or_low_saturation")
        self.assertEqual(image_color_mode(self.gray(True)), "monochrome_or_low_saturation")
        self.assertEqual(image_color_mode(normalize_image(self.png())), "color_present")
        self.assertEqual(image_color_mode(b"not an image"), "unknown")

    @patch("baluard_ai.services.post_json", return_value={"message":{"content":json.dumps(RESULT)}})
    def test_grayscale_forces_uncertainty_note(self, post):
        event = SimpleNamespace(kind="person",camera=None)
        result = infer(self.cfg,event,self.gray())
        self.assertIn(COLOR_NOTE,result["limitations"])
        self.assertLessEqual(len(result["limitations"]),200)
        request = post.call_args.args[1]
        self.assertIn("no especifiquis colors reals", request["messages"][1]["content"].lower())
        post.return_value = {"message":{"content":json.dumps({**RESULT, "limitations":"x"*200})}}
        long = infer(self.cfg,event,self.gray())
        self.assertTrue(long["limitations"].endswith(COLOR_NOTE))
        self.assertLessEqual(len(long["limitations"]),200)

    @patch("baluard_ai.cli.infer", return_value=RESULT)
    def test_manual_returns_profile_without_event(self, model):
        payload = manual(self.cfg, self.png())
        self.assertEqual(payload["mode"],"manual")
        self.assertEqual(payload["kind"],"general")
        self.assertEqual(payload["analysis"],RESULT)
        self.assertEqual(len(payload["image_sha256"]),64)
        self.assertEqual(len(payload["profile_revision"]),16)
        self.assertTrue(model.call_args.kwargs["manual"])
        self.assertNotIn("event_id",payload)

    @patch("baluard_ai.services.post_json", return_value={"message":{"content":json.dumps(RESULT)}})
    def test_busy_manual_does_not_infer(self, post):
        event = SimpleNamespace(kind="general",camera=None)
        with inference_slot(self.root/".inference.lock",0):
            with self.assertRaisesRegex(ServiceError,"inference_busy"):
                infer(self.cfg,event,b"jpeg",manual=True)
        post.assert_not_called()
        self.assertEqual(infer(self.cfg,event,b"jpeg",manual=True),RESULT)

    @patch("baluard_ai.services.post_json", return_value={"message":{"content":json.dumps(RESULT)}})
    def test_request_contains_task_context_but_no_automation(self, post):
        (self.root/"camera-context.yaml").write_text("defaults: {num_predict: 160}\ncameras: {CAM-1: {environment: exterior}}")
        event = SimpleNamespace(kind="person",camera="CAM-1",observed_at="2026-01-02T03:04:05+00:00")
        infer(self.cfg,event,b"jpeg")
        payload = post.call_args.args[1]
        self.assertEqual(payload["options"]["num_predict"],160)
        self.assertIn("exterior",payload["messages"][1]["content"])
        self.assertIn("metadada",payload["messages"][1]["content"])
        self.assertFalse("tools" in payload)
