"""Single advisory job; durable local results, independent of the alarm pipeline."""
from contextlib import contextmanager
import json
import logging
import sqlite3
import time

from .events import read_snapshot
from .services import ServiceError, infer, message, send_telegram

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
                result TEXT, telegram_id INTEGER)""")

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
            row = db.execute("SELECT state,result FROM jobs WHERE event_id=?", (event_id,)).fetchone()
        return (row[0], json.loads(row[1]) if row[1] else None) if row else (None, None)

    def put(self, event_id, state, result=None, mid=None):
        with self.db() as db:
            db.execute("""INSERT INTO jobs(event_id,updated,state,result,telegram_id) VALUES(?,?,?,?,?)
                          ON CONFLICT(event_id) DO UPDATE SET updated=excluded.updated,
                          state=excluded.state,result=excluded.result,telegram_id=excluded.telegram_id""",
                       (event_id, time.time(), state, json.dumps(result) if result is not None else None, mid))
            db.execute("DELETE FROM jobs WHERE updated < ?", (time.time() - RETENTION_SECONDS,))


def eligible(cfg, event):
    return event.active and event.kind in cfg.kinds and (not cfg.cameras or event.camera in cfg.cameras)


def process(cfg, journal, event):
    """Return a terminal outcome; infrastructure exceptions leave delivery unacknowledged."""
    if not eligible(cfg, event):
        return "filtered"
    state, result = journal.get(event.event_id)
    if state and state not in ("inferred", "sending"):
        return "duplicate"
    if state == "sending":
        # A previous process may have crashed after Telegram accepted the request.
        # Avoid a repeated notification; status is intentionally unknown.
        journal.put(event.event_id, "telegram_unknown", result)
        return "telegram_unknown"
    age = event.age
    if age > cfg.max_age or age < -60:
        journal.put(event.event_id, "stale", result)
        return "stale"
    if result is None:
        jpeg = read_snapshot(cfg.snapshot_root, event, cfg.snapshot_wait)
        if jpeg is None:
            journal.put(event.event_id, "missing_snapshot")
            return "missing_snapshot"
        if event.age > cfg.max_age:
            journal.put(event.event_id, "stale")
            return "stale"
        # One bounded retry for temporarily unavailable or malformed inference.
        for attempt in range(2):
            try:
                result = infer(cfg, event, jpeg)
                break
            except ServiceError as exc:
                LOG.warning("inference failed: %s (%s)", event.event_id, exc)
                if attempt == 0 and event.age < cfg.max_age:
                    time.sleep(2)
                else:
                    journal.put(event.event_id, "inference_failed")
                    return "inference_failed"
        journal.put(event.event_id, "inferred", result)
    if event.age > cfg.max_age:
        journal.put(event.event_id, "stale", result)
        return "stale"
    if cfg.dry_run:
        journal.put(event.event_id, "dry_run", result)
        return "dry_run"
    # Commit send intent before calling the external API. Do not retry an uncertain
    # delivery, because the external API offers no idempotency key.
    journal.put(event.event_id, "sending", result)
    try:
        mid = send_telegram(cfg, message(cfg, event, result))
    except ServiceError as exc:
        LOG.warning("Telegram not confirmed: %s (%s)", event.event_id, exc)
        journal.put(event.event_id, "telegram_unknown", result)
        return "telegram_unknown"
    journal.put(event.event_id, "sent", result, mid)
    return "sent"
