"""Reader for the version-one camera observation contract."""
from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path
import json
import re
import time
from io import BytesIO

from PIL import Image, ImageOps

EXCHANGE = "baluard.events"
ROUTING_KEY = "security.reolink.detection"
KINDS = frozenset({"person", "intrusion_person", "vehicle"})
MAX_EVENT_BYTES = 64 * 1024
MAX_JPEG_BYTES = 12 * 1024 * 1024
SAFE_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")
SAFE_CAMERA = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,79}")


class InvalidEvent(ValueError):
    """Malformed or unsupported observation."""


def parse_time(value):
    if not isinstance(value, str) or len(value) > 80:
        raise InvalidEvent("invalid timestamp")
    try:
        dt = datetime.fromisoformat(value)
    except ValueError:
        raise InvalidEvent("invalid timestamp") from None
    if dt.tzinfo is None:
        raise InvalidEvent("missing timezone")
    return dt


@dataclass(frozen=True)
class Detection:
    delivery_id: str
    event_id: str
    camera: str
    observed_at: str
    kind: str
    source: str
    active: bool

    @property
    def age(self):
        return (datetime.now(timezone.utc) - parse_time(self.observed_at)).total_seconds()

    @property
    def snapshot_filename(self):
        # The exact timestamp string (not a normalized timestamp) is part of the identity.
        data = json.dumps([self.camera, self.observed_at, self.kind, self.source],
                          separators=(",", ":"), ensure_ascii=True).encode("utf-8")
        return sha256(data).hexdigest() + ".jpg"


def parse_event(body, key):
    if key != ROUTING_KEY or len(body) > MAX_EVENT_BYTES:
        raise InvalidEvent("unexpected routing key or size")
    try:
        envelope = json.loads(body)
    except (ValueError, UnicodeError, RecursionError):
        raise InvalidEvent("invalid JSON") from None
    if (not isinstance(envelope, dict) or type(envelope.get("schema_version")) is not int
            or envelope["schema_version"] != 1 or envelope.get("routing_key") != key):
        raise InvalidEvent("invalid envelope")
    parse_time(envelope.get("published_at"))
    delivery_id = envelope.get("event_id")
    p = envelope.get("payload")
    if not isinstance(delivery_id, str) or not SAFE_ID.fullmatch(delivery_id) or not isinstance(p, dict):
        raise InvalidEvent("invalid delivery ID or payload")
    event_id = p.get("event_id") or delivery_id
    if not isinstance(event_id, str) or not SAFE_ID.fullmatch(event_id):
        raise InvalidEvent("invalid source event ID")
    camera, kind, source, stamp, active = (p.get(k) for k in ("camera", "kind", "source", "observed_at", "active"))
    if not isinstance(camera, str) or not SAFE_CAMERA.fullmatch(camera):
        raise InvalidEvent("invalid camera")
    if not isinstance(kind, str) or kind not in KINDS:
        raise InvalidEvent("unsupported kind")
    if not isinstance(source, str) or not 1 <= len(source) <= 128 or not source.isprintable():
        raise InvalidEvent("invalid source")
    parse_time(stamp)
    if type(active) not in (int, bool) or active not in (0, 1):
        raise InvalidEvent("invalid state")
    return Detection(delivery_id, event_id, camera, stamp, kind, source, bool(active))


def normalize_image(data, max_side=1280, formats=("JPEG", "PNG", "WEBP")):
    """Decode bounded still image, resize, strip EXIF and other metadata."""
    if not 4 <= len(data) <= MAX_JPEG_BYTES:
        raise ValueError("Invalid image size")
    try:
        with Image.open(BytesIO(data)) as original:
            if original.format not in formats or original.width * original.height > 24_000_000:
                raise ValueError("Unsupported image format or dimensions")
            if getattr(original, "n_frames", 1) != 1:
                raise ValueError("Only still images are supported")
            image = ImageOps.exif_transpose(original).convert("RGB")
            image.thumbnail((max_side, max_side))
            out = BytesIO()
            image.save(out, format="JPEG", quality=85)
            return out.getvalue()
    except (OSError, Image.DecompressionBombError) as exc:
        raise ValueError("Cannot decode image") from exc


def image_color_mode(data):
    """Conservative pixel-chroma heuristic; not a detection of IR or night mode."""
    try:
        with Image.open(BytesIO(data)) as original:
            sample = original.convert("RGB")
            sample.thumbnail((128, 128))
            pixels = sample.get_flattened_data() if hasattr(sample, 'get_flattened_data') else sample.getdata()
            count = sample.width * sample.height
            if not count:
                return "unknown"
            colored = sum(max(rgb) - min(rgb) >= 18 for rgb in pixels)
            # Ignore a small colored timestamp/overlay and near-gray JPEG noise.
            # A naturally desaturated color scene also correctly warrants caution.
            if colored / count < .05:
                return "monochrome_or_low_saturation"
            return "color_present"
    except (OSError, ValueError, Image.DecompressionBombError):
        return "unknown"


@dataclass(frozen=True)
class Capture:
    original: bytes
    prepared: bytes


def read_capture(root, event, wait_seconds, max_side=1280):
    """Wait for the exact event still. Never substitute a later live frame."""
    root = Path(root).resolve()
    directory = root / event.camera
    path = directory / event.snapshot_filename
    deadline = time.monotonic() + wait_seconds
    while True:
        try:
            if directory.is_symlink() or path.is_symlink() or path.resolve().parent != directory:
                return None
            if path.is_file() and 4 <= path.stat().st_size <= MAX_JPEG_BYTES:
                with path.open("rb") as f:
                    data = f.read(MAX_JPEG_BYTES + 1)
                if data.startswith(b"\xff\xd8") and data.endswith(b"\xff\xd9"):
                    return Capture(data, normalize_image(data, max_side, formats=("JPEG",)))
        except (OSError, ValueError):
            pass
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        time.sleep(min(.5, remaining))

def read_snapshot(root, event, wait_seconds, max_side=1280):
    """Compatibility helper returning the normalized inference input only."""
    capture = read_capture(root, event, wait_seconds, max_side)
    return capture.prepared if capture else None
