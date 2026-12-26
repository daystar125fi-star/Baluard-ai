#!/bin/sh
# Run before replacing the current (possibly Gemma) AI container.
# Save a consistent SQLite copy and the original snapshots that still exist.
set -eu
docker exec -i baluard-pro-ai python - <<'PY'
from datetime import datetime, timezone
from pathlib import Path
import json
import os
import shutil
import sqlite3
import sys
import uuid

import yaml

os.umask(0o077)
with open(os.environ.get("BALUARD_AI_CONFIG", "/configuration/ai.yaml"), encoding="utf-8") as file:
    cfg = yaml.safe_load(file)
source = Path(cfg["snapshots"]["root"])
journal = Path(cfg["runtime"]["journal"])
reserve = cfg.get("history", {}).get("min_free_mib", 10240) * 1024**2
if not source.is_dir() or not journal.is_file():
    sys.exit("No se encontró el directorio de capturas o el journal actual.")
if shutil.disk_usage(journal.parent).free < reserve + journal.stat().st_size:
    sys.exit("Espacio insuficiente para conservar el histórico; no se ha borrado nada.")

root = journal.parent / "legacy-history"
root.mkdir(mode=0o700, exist_ok=True)
stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
out = root / (stamp + "-" + uuid.uuid4().hex[:8])
out.mkdir(mode=0o700)
copied = skipped = 0
status = "complete"
db_ok = False
try:
    # SQLite's online backup API includes committed WAL records; don't copy only
    # the main file and risk losing committed results.
    with sqlite3.connect(journal.as_uri() + "?mode=ro", uri=True, timeout=10) as src:
        with sqlite3.connect(out / "jobs.sqlite") as dst:
            src.backup(dst)
    db_ok = True
    with (out / "manifest.jsonl").open("x", encoding="utf-8") as manifest:
        for folder in sorted(source.iterdir()):
            if folder.is_symlink() or not folder.is_dir():
                continue
            for image in sorted(folder.iterdir()):
                if image.is_symlink() or not image.is_file() or image.suffix.lower() not in (".jpg", ".jpeg"):
                    continue
                try:
                    stat = image.stat()
                    if shutil.disk_usage(out).free < reserve + stat.st_size:
                        status = "low_disk"
                        break
                    relative = Path("snapshots", folder.name, image.name)
                    target = out / relative
                    target.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
                    # Preserve original bytes, independent of AI or MQ. The
                    # listener may purge a snapshot concurrently; report skips.
                    try:
                        with image.open("rb") as src, target.open("xb") as dst:
                            shutil.copyfileobj(src, dst)
                        if target.stat().st_size != stat.st_size:
                            raise OSError("snapshot changed")
                    except OSError:
                        target.unlink(missing_ok=True)
                        raise
                    manifest.write(json.dumps({"image": str(relative),
                                               "snapshot_mtime": stat.st_mtime,
                                               "status": "unlabelled"}) + "\n")
                    manifest.flush()
                    copied += 1
                except OSError:
                    skipped += 1
            if status != "complete":
                break
    if skipped and status == "complete":
        status = "partial"
except (OSError, sqlite3.Error) as exc:
    status = "failed"
    print("Copia interrumpida:", type(exc).__name__, file=sys.stderr)
finally:
    summary = {"status": status, "journal_backed_up": db_ok, "copied": copied,
               "skipped": skipped,
               "note": "The original snapshots and existing SQLite predictions are preserved independently. Not human labels."}
    with (out / "summary.json").open("x", encoding="utf-8") as file:
        json.dump(summary, file, indent=2)
    print(f"Histórico: {out} | {json.dumps(summary)}")
sys.exit(0 if status == "complete" else 1)
PY
