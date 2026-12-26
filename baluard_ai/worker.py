"""Independent advisory event producer, with a durable local outbox."""
from contextlib import contextmanager
from datetime import datetime, timezone
import json
import logging
import sqlite3
import time
from uuid import uuid4

from .events import read_capture, image_color_mode
from .history import archive
from .profiles import ProfileError
from .services import ServiceError, infer, profile_for
from .transport import OUTPUT_KEY, publish

LOG = logging.getLogger("baluard.ai")
RETENTION_SECONDS = 7 * 86400


class Journal:
    def __init__(self, path):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        with self.db() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("""CREATE TABLE IF NOT EXISTS jobs (
                event_id TEXT PRIMARY KEY, updated REAL NOT NULL, state TEXT NOT NULL,
                result TEXT)""")
            # Leave any previous advisory records intact; Telegram is no longer used.
            columns = {row[1] for row in db.execute("PRAGMA table_info(jobs)")}
            if "output_event" not in columns:
                db.execute("ALTER TABLE jobs ADD COLUMN output_event TEXT")

    @contextmanager
    def db(self):
        db = sqlite3.connect(self.path, timeout=5)
        try:
            with db:
                yield db
        finally:
            db.close()

    def get(self, event_id):
        with self.db() as db:
            row = db.execute("SELECT state,result,output_event FROM jobs WHERE event_id=?", (event_id,)).fetchone()
        return ((row[0], json.loads(row[1]) if row[1] else None, json.loads(row[2]) if row[2] else None)
                if row else (None, None, None))

    def put(self, event_id, state, result=None, output=None):
        with self.db() as db:
            db.execute("""INSERT INTO jobs(event_id,updated,state,result,output_event) VALUES(?,?,?,?,?)
                          ON CONFLICT(event_id) DO UPDATE SET updated=excluded.updated,
                          state=excluded.state,result=excluded.result,output_event=excluded.output_event""",
                       (event_id, time.time(), state, json.dumps(result) if result is not None else None,
                        json.dumps(output) if output is not None else None))
            db.execute("DELETE FROM jobs WHERE updated < ?", (time.time() - RETENTION_SECONDS,))


def eligible(cfg, event):
    return event.active and event.kind in cfg.kinds and (not cfg.cameras or event.camera in cfg.cameras)


def interpretation(cfg, event, result, inference_ms, profile=None, color_mode=None):
    now = datetime.now(timezone.utc).isoformat()
    return {
        "schema_version": 1,
        "event_id": str(uuid4()),
        "routing_key": OUTPUT_KEY,
        "published_at": now,
        "payload": {
            "event_type": "camera_interpretation",
            "source": "baluard-ai", "camera": event.camera, "kind": event.kind,
            "priority": "high", "observed_at": event.observed_at, "analyzed_at": now,
            "parent_event_id": event.event_id, "parent_delivery_id": event.delivery_id,
            "model": cfg.model, "inference_ms": inference_ms,
            "analysis": {k: result[k] for k in ("subject_visible", "description", "limitations")},
            **({"engine": "yolox", "detections": result["detections"]} if "detections" in result else {}),
            **({"image_color_mode": color_mode} if color_mode is not None else {}),
            **({"profile_revision": profile.revision, "max_side": profile.max_side,
                "num_predict": profile.num_predict} if profile is not None else {}),
        },
    }


def process(cfg, journal, event):
    """Only acknowledge input after a confirmed output or an explicit terminal outcome."""
    if not eligible(cfg, event):
        return "filtered"
    state, result, output = journal.get(event.event_id)
    if state and state not in ("inferred", "pending_publish"):
        return "duplicate"
    age = event.age
    if age > cfg.max_age or age < -60:
        journal.put(event.event_id, "stale", result, output)
        return "stale"
    if result is None:
        try:
            profile = profile_for(cfg, event.kind, event.camera)
        except ProfileError:
            LOG.warning("Invalid profile for event %s; no inference", event.event_id)
            journal.put(event.event_id, "invalid_profile")
            return "invalid_profile"
        capture = read_capture(cfg.snapshot_root, event, cfg.snapshot_wait, max_side=profile.max_side)
        if capture is None:
            journal.put(event.event_id, "missing_snapshot")
            return "missing_snapshot"
        if event.age > cfg.max_age:
            journal.put(event.event_id, "stale")
            return "stale"
        jpeg = capture.prepared
        color_mode = image_color_mode(jpeg)
        started = time.monotonic()
        for attempt in range(2):
            try:
                result = infer(cfg, event, jpeg, profile=profile, color_mode=color_mode)
                break
            except ServiceError as exc:
                LOG.warning("inference failed: %s (%s)", event.event_id, exc)
                if attempt == 0 and event.age < cfg.max_age:
                    time.sleep(2)
                else:
                    archive(cfg, event, capture, profile, color_mode, failure="inference_failed")
                    journal.put(event.event_id, "inference_failed")
                    return "inference_failed"
        output = interpretation(cfg, event, result, round((time.monotonic()-started)*1000), profile, color_mode)
        archive(cfg, event, capture, profile, color_mode, output=output)
    if output is None:
        # Legacy local result from 0.1; do not invent inference timing.
        output = interpretation(cfg, event, result, None)
    if event.age > cfg.max_age:
        journal.put(event.event_id, "stale", result, output)
        return "stale"
    if not cfg.publish_enabled:
        journal.put(event.event_id, "dry_run", result, output)
        return "dry_run"
    # Commit stable new ID and envelope before attempting a mandatory, confirmed publish.
    journal.put(event.event_id, "pending_publish", result, output)
    publish(cfg, output)
    journal.put(event.event_id, "published", result, output)
    return "published"
