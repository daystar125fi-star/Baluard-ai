"""Private, append-only development dataset, separate from the seven-day outbox."""
from datetime import datetime, timezone
from hashlib import sha256
from io import BytesIO
import json
from collections import Counter
import logging
import os
from pathlib import Path
import shutil
import tempfile
from threading import Lock
from uuid import uuid4

from PIL import Image, ImageDraw

from .events import parse_time

LOG = logging.getLogger("baluard.ai.history")
MIB = 1024 * 1024
_COUNTS = Counter()
_LOCK = Lock()


def metrics():
    with _LOCK:
        return ["# TYPE baluard_ai_history_total counter", *[
            f'baluard_ai_history_total{{outcome="{key}"}} {value}'
            for key, value in sorted(_COUNTS.items())
        ]]


def archive(cfg, event, capture, profile, color_mode, output=None, failure=None):
    try:
        outcome = _archive(cfg, event, capture, profile, color_mode, output, failure)
    except Exception as exc:
        # Even an unexpected archival bug must not interrupt the AI event flow.
        LOG.error("event_id=%s history=archive_failed error=%s", event.event_id, type(exc).__name__)
        outcome = "archive_failed"
    with _LOCK:
        _COUNTS[outcome] += 1
    return outcome


def annotated_jpeg(prepared, detections):
    # Draw on the exact prepared frame so box coordinates are in the same space.
    # The unmodified original is stored separately and never used as a canvas.
    with Image.open(BytesIO(prepared)) as decoded:
        image = decoded.convert("RGB")
    draw = ImageDraw.Draw(image)
    w, h = image.size
    width = max(2, round(min(w, h) / 400))
    for item in detections:
        x1, y1, x2, y2 = item["bbox"]
        box = (round(x1 * (w - 1)), round(y1 * (h - 1)),
               round(x2 * (w - 1)), round(y2 * (h - 1)))
        color = "#36dc73" if item["confirmed"] else "#ffb52e"
        draw.rectangle(box, outline=color, width=width)
        label = f"{item['class']} {item['confidence']:.2f}"
        draw.text((box[0], max(0, box[1] - 14)), label, fill=color, stroke_width=1,
                  stroke_fill="black")
    stream = BytesIO()
    image.save(stream, format="JPEG", quality=90)
    return stream.getvalue()


def _write(path, data):
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "wb") as file:
        file.write(data)
        file.flush()
        os.fsync(file.fileno())


def _archive(cfg, event, capture, profile, color_mode, output=None, failure=None):
    """Archive a complete case or report a visible failure, never block alarms.

    The archive lives beside the existing persistent journal, not in the reader's
    snapshot mount. Its contents are not subject to journal or listener retention.
    Re-delivery of a published result does not call this function again.
    """
    if not cfg.history.enabled:
        return "disabled"
    root = cfg.journal.parent / "ai-history"
    try:
        # Keep a generous reserve on the shared persistent filesystem. Never
        # silently delete existing cases to make room for a new one.
        root.mkdir(parents=True, mode=0o700, exist_ok=True)
        if shutil.disk_usage(root).free < cfg.history.min_free_mib * MIB + 3 * len(capture.original):
            LOG.error("event_id=%s history=low_disk; sample not archived", event.event_id)
            return "low_disk"

        now = datetime.now(timezone.utc)
        run_id = output["event_id"] if output else str(uuid4())
        folder = root / event.camera / parse_time(event.observed_at).astimezone(timezone.utc).strftime("%Y-%m-%d")
        folder.mkdir(parents=True, mode=0o700, exist_ok=True)
        final = folder / f"{event.event_id}-{run_id}"
        # Never overwrite a historical prediction, even when a model is changed.
        if final.exists():
            LOG.warning("event_id=%s history=already_exists", event.event_id)
            return "already_exists"
        record = {
            "schema_version": 1,
            "status": "inferred" if output else "inference_failed",
            "failure": failure,
            "archived_at": now.isoformat(),
            "id": run_id,
            "camera": event.camera,
            "kind": event.kind,
            "parent_event_id": event.event_id,
            "parent_delivery_id": event.delivery_id,
            "observed_at": event.observed_at,
            "snapshot_filename": event.snapshot_filename,
            "image": "original.jpg",
            "image_sha256": sha256(capture.original).hexdigest(),
            "inference_input_sha256": sha256(capture.prepared).hexdigest(),
            "engine": cfg.engine,
            "model": cfg.model,
            "profile_revision": profile.revision,
            "max_side": profile.max_side,
            "image_color_mode": color_mode,
            "inference": output["payload"] if output else None,
            "detector": ({"confidence": cfg.detector.confidence,
                          "uncertain_confidence": cfg.detector.uncertain_confidence,
                          "tiles": cfg.detector.tiles} if cfg.engine == "yolox" else None),
            "annotated_image": None,
        }
        # The model's prediction is explicitly not a human-validated label.
        marked = None
        detections = output["payload"].get("detections") if output else None
        if cfg.history.annotated and detections is not None:
            try:
                marked = annotated_jpeg(capture.prepared, detections)
                record["annotated_image"] = "annotated.jpg"
            except (OSError, ValueError, KeyError, TypeError, OverflowError) as exc:
                record["annotation_error"] = type(exc).__name__
                LOG.warning("event_id=%s history=annotation_failed; preserving original and result",
                            event.event_id)
        data = (json.dumps(record, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        needed = len(capture.original) + len(data) + (len(marked) if marked is not None else 0)
        if shutil.disk_usage(root).free < cfg.history.min_free_mib * MIB + needed:
            LOG.error("event_id=%s history=low_disk; sample not archived", event.event_id)
            return "low_disk"

        tmp = Path(tempfile.mkdtemp(prefix=".partial-", dir=folder))
        try:
            _write(tmp / "original.jpg", capture.original)
            if marked is not None:
                _write(tmp / "annotated.jpg", marked)
            _write(tmp / "result.json", data)
            # Atomic publication of the complete pair; incomplete directories are
            # never part of the dataset. Persist directory entries as well.
            fd = os.open(tmp, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
            tmp.rename(final)
            fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        finally:
            if tmp.exists():
                shutil.rmtree(tmp, ignore_errors=True)
        LOG.info("event_id=%s history=archived status=%s", event.event_id, record["status"])
        return "archived"
    except (OSError, ValueError, KeyError, TypeError, OverflowError) as exc:
        # Privacy: no image contents or filesystem paths in logs.
        LOG.error("event_id=%s history=archive_failed error=%s", event.event_id, type(exc).__name__)
        return "archive_failed"
