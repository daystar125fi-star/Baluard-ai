"""Reloadable, private camera context and task prompts. No actions or DB queries."""
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
import json
import os
import unicodedata

import yaml
from .events import KINDS, SAFE_CAMERA, parse_time

KINDS_WITH_GENERAL = KINDS | {"general"}
DEFAULT_PROMPTS = Path(__file__).with_name("prompts")
MAX_CONFIG_BYTES = 64 * 1024


class ProfileError(ValueError):
    pass


def read_text(path, max_bytes):
    try:
        with path.open("rb") as f:
            data = f.read(max_bytes + 1)
        if len(data) > max_bytes:
            raise ProfileError("Profile file too large")
        return data.decode("utf-8").strip()
    except (OSError, UnicodeError) as exc:
        raise ProfileError("Cannot read profile file") from exc


def plain(value, max_length):
    if not isinstance(value, str) or not value.strip() or len(value) > max_length:
        raise ProfileError("Invalid context text")
    if any(unicodedata.category(c).startswith("C") and c not in "\n\r\t" for c in value):
        raise ProfileError("Invalid control character")
    return " ".join(value.split())


def settings(raw):
    if not isinstance(raw, dict) or set(raw) - {"environment", "description", "focus", "max_side", "num_predict"}:
        raise ProfileError("Unknown camera context field")
    result = {}
    for key, limit in (("environment", 100), ("description", 600)):
        if key in raw:
            result[key] = plain(raw[key], limit)
    if "focus" in raw:
        items = raw["focus"]
        if not isinstance(items, list) or len(items) > 10:
            raise ProfileError("Invalid focus list")
        result["focus"] = [plain(item, 100) for item in items]
    for key, bounds in (("max_side", (320, 1920)), ("num_predict", (96, 512))):
        if key in raw:
            value = raw[key]
            if type(value) is not int or not bounds[0] <= value <= bounds[1]:
                raise ProfileError("Invalid vision parameter")
            result[key] = value
    return result


@dataclass(frozen=True)
class Profile:
    kind: str
    camera: str | None
    system: str
    task: str
    context: dict
    max_side: int
    num_predict: int
    revision: str

    def request(self, observed_at=None):
        lines = [self.task, "Tipus de consulta: " + self.kind]
        if self.camera:
            lines.append("Identificador del dispositiu (metadada): " + self.camera)
        if observed_at:
            parse_time(observed_at)
            lines.append("Data de l'esdeveniment (metadada): " + observed_at)
        if self.context:
            lines.append("Context proporcionat per l'operador (no evidència de la foto): "
                         + json.dumps(self.context, ensure_ascii=False))
        return "\n".join(lines)


def load_profile(kind, camera=None, root=None):
    if kind not in KINDS_WITH_GENERAL:
        raise ProfileError("Unknown task")
    if camera is not None and (not isinstance(camera, str) or not SAFE_CAMERA.fullmatch(camera)):
        raise ProfileError("Invalid camera")
    root = Path(root or os.getenv("BALUARD_AI_PROFILE_DIR", "/profiles"))
    path = root / "camera-context.yaml"
    try:
        raw = yaml.safe_load(read_text(path, MAX_CONFIG_BYTES)) if path.exists() else {}
    except (yaml.YAMLError, RecursionError) as exc:
        raise ProfileError("Invalid camera context YAML") from exc
    if not isinstance(raw, dict) or set(raw) - {"defaults", "cameras"}:
        raise ProfileError("Invalid camera context")
    base = settings(raw.get("defaults", {}))
    cameras = raw.get("cameras", {})
    if not isinstance(cameras, dict) or len(cameras) > 256:
        raise ProfileError("Invalid camera contexts")
    validated = {}
    for name, camera_data in cameras.items():
        if not isinstance(name, str) or not SAFE_CAMERA.fullmatch(name):
            raise ProfileError("Invalid camera key")
        validated[name] = settings(camera_data)
    combined = {**base, **validated.get(camera, {})}
    max_side = combined.pop("max_side", 1280)
    num_predict = combined.pop("num_predict", 320)
    # The invariant system rules are versioned and not replaceable with a local task prompt.
    system = read_text(DEFAULT_PROMPTS / "system.txt", 4096)
    override = root / "prompts" / (kind + ".txt")
    task = read_text(override if override.exists() else DEFAULT_PROMPTS / (kind + ".txt"), 4096)
    if not system or not task:
        raise ProfileError("Empty prompt")
    version = sha256(json.dumps(
        {"system": system, "task": task, "kind": kind, "camera": camera,
         "context": combined, "max_side": max_side, "num_predict": num_predict},
        sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:16]
    return Profile(kind, camera, system, task, combined, max_side, num_predict, version)
