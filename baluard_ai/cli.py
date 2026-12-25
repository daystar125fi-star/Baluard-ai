"""Manual, stdin-only inference; deliberately no AMQP, journal writes or notifications."""
from datetime import datetime, timezone
from hashlib import sha256
from types import SimpleNamespace
import argparse
import json
import os
import sys
import time

from .config import load
from .events import MAX_JPEG_BYTES, normalize_image, image_color_mode, SAFE_CAMERA
from .profiles import KINDS_WITH_GENERAL
from .services import ServiceError, infer, profile_for


def manual(cfg, data, kind="general", camera=None):
    if camera is not None and not SAFE_CAMERA.fullmatch(camera):
        raise ValueError("Invalid camera")
    profile = profile_for(cfg, kind, camera)
    jpeg = normalize_image(data, max_side=profile.max_side)
    color_mode = image_color_mode(jpeg)
    event = SimpleNamespace(kind=kind, camera=camera, observed_at=None)
    started = time.monotonic()
    analysis = infer(cfg, event, jpeg, profile=profile, manual=True, color_mode=color_mode)
    return {
        "mode": "manual", "kind": kind, "camera": camera, "model": cfg.model,
        "analyzed_at": datetime.now(timezone.utc).isoformat(),
        "image_sha256": sha256(data).hexdigest(),
        "profile_revision": profile.revision, "max_side": profile.max_side,
        "num_predict": profile.num_predict, "inference_ms": round((time.monotonic()-started)*1000),
        "image_color_mode": color_mode,
        "analysis": {k: analysis[k] for k in ("subject_visible", "description", "limitations")},
        **({"engine": "yolox", "detections": analysis["detections"]} if "detections" in analysis else {}),
    }


def main():
    parser = argparse.ArgumentParser(description="Manual inference from a still image on stdin; no AMQP.")
    sub = parser.add_subparsers(dest="command", required=True)
    cmd = sub.add_parser("infer")
    cmd.add_argument("--kind", choices=sorted(KINDS_WITH_GENERAL), default="general")
    cmd.add_argument("--camera", default=None)
    args = parser.parse_args()
    os.umask(0o077)
    try:
        cfg = load(os.getenv("BALUARD_AI_CONFIG", "/configuration/ai.yaml"))
        if sys.stdin.isatty():
            raise ValueError("Image bytes required on stdin")
        data = sys.stdin.buffer.read(MAX_JPEG_BYTES+1)
        if len(data) > MAX_JPEG_BYTES:
            raise ValueError("Image exceeds 12 MiB")
        print(json.dumps(manual(cfg, data, args.kind, args.camera), indent=2, ensure_ascii=False))
    except ServiceError as exc:
        print("AI inference failed: " + str(exc), file=sys.stderr)
        raise SystemExit(75 if str(exc) == "inference_busy" else 1) from None
    except (OSError, ValueError, TypeError, KeyError) as exc:
        print("Invalid image or configuration (" + type(exc).__name__ + ")", file=sys.stderr)
        raise SystemExit(2) from None


if __name__ == "__main__":
    main()
