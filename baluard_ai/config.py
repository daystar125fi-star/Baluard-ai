"""Validated, local-only defaults; credentials are environment variables."""
import os
import math
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit
import yaml
from .events import KINDS, SAFE_CAMERA, SAFE_ID


@dataclass(frozen=True)
class DetectorConfig:
    path: Path = Path("/models/yolox_l.onnx")
    confidence: float = .60
    uncertain_confidence: float = .25
    threads: int = 4
    tiles: bool = True


@dataclass(frozen=True)
class HistoryConfig:
    enabled: bool = True
    annotated: bool = True
    min_free_mib: int = 10240


@dataclass(frozen=True)
class Config:
    kinds: frozenset
    cameras: frozenset
    snapshot_root: Path
    snapshot_wait: int
    max_age: int
    model: str
    ollama_url: str
    threads: int
    timeout: int
    publish_enabled: bool
    journal: Path
    queue: str
    hosts: tuple
    mq_user: str
    mq_password: str
    engine: str = "yolox"
    detector: DetectorConfig = DetectorConfig()
    history: HistoryConfig = HistoryConfig()


def integer(data, key, low, high):
    value = data[key]
    if type(value) is not int or not low <= value <= high:
        raise ValueError(f"{key} must be an integer in {low}..{high}")
    return value


def load(path):
    with open(path, encoding="utf-8") as file:
        data = yaml.safe_load(file)
    required = {"events", "snapshots", "publishing", "runtime"}
    if not isinstance(data, dict) or not required <= set(data) or set(data) - required - {"engine", "detector", "ollama", "history"}:
        raise ValueError("Invalid configuration sections")
    e, s, t, r = (data[key] for key in ("events", "snapshots", "publishing", "runtime"))
    o = data.get("ollama", {"url":"http://ollama:11434", "model":"gemma3:4b", "threads":6, "timeout_seconds":120})
    expected = ((e, {"kinds", "cameras", "max_age_seconds"}), (s, {"root", "wait_seconds"}),
                (o, {"url", "model", "threads", "timeout_seconds"}), (t, {"enabled"}),
                (r, {"journal", "queue"}))
    if any(not isinstance(v, dict) or set(v) != keys for v, keys in expected):
        raise ValueError("Unexpected configuration fields")
    if not isinstance(e["kinds"], list) or not e["kinds"] or any(
        not isinstance(k, str) or k not in KINDS for k in e["kinds"]
    ):
        raise ValueError("Invalid event kinds")
    if not isinstance(e["cameras"], list) or any(
        not isinstance(c, str) or not SAFE_CAMERA.fullmatch(c) for c in e["cameras"]
    ):
        raise ValueError("Invalid camera allowlist")
    if type(t["enabled"]) is not bool:
        raise ValueError("publishing.enabled must be boolean")
    if not isinstance(r["queue"], str) or not r["queue"].startswith("baluard.ai.") or not SAFE_ID.fullmatch(r["queue"].replace(".", "_")):
        raise ValueError("Use a dedicated baluard.ai.* queue")
    url = urlsplit(o["url"])
    if url.scheme not in ("http", "https") or not url.hostname or url.username or url.password or url.path not in ("", "/") or url.query or url.fragment:
        raise ValueError("Use a trusted Ollama base URL")
    if not isinstance(o["model"], str) or not o["model"] or len(o["model"]) > 120 or any(c.isspace() for c in o["model"]):
        raise ValueError("Invalid model")
    if not Path(s["root"]).is_absolute() or not Path(r["journal"]).is_absolute():
        raise ValueError("Paths must be absolute")
    hosts = tuple(dict.fromkeys(x.strip() for x in os.environ.get(
        "RABBITMQ_HOSTS", "rabbitmq-1,rabbitmq-2,rabbitmq-3").split(",") if x.strip()))
    if not hosts:
        raise ValueError("Missing broker hosts")
    mq_user, mq_password = os.getenv("RABBITMQ_USER", ""), os.getenv("RABBITMQ_PASSWORD", "")
    if not mq_user or not mq_password:
        raise ValueError("Missing RabbitMQ credentials")
    engine = data.get("engine", "yolox")
    if engine not in ("yolox", "ollama"):
        raise ValueError("Invalid inference engine")
    d = data.get("detector", {})
    if not isinstance(d, dict) or set(d) - {"path", "confidence", "uncertain_confidence", "threads", "tiles"}:
        raise ValueError("Invalid detector configuration")
    path = Path(d.get("path", "/models/yolox_l.onnx"))
    if not path.is_absolute() or path.suffix != ".onnx" or not SAFE_ID.fullmatch(path.stem):
        raise ValueError("Detector requires an absolute ONNX model path")
    confidence, uncertain = d.get("confidence", .60), d.get("uncertain_confidence", .25)
    if (type(confidence) not in (int, float) or type(uncertain) not in (int, float)
            or not math.isfinite(confidence) or not math.isfinite(uncertain)
            or not 0 < uncertain < confidence <= 1):
        raise ValueError("Invalid detector confidence thresholds")
    detector = DetectorConfig(path, confidence, uncertain,
                              integer({"threads": d.get("threads", 4)}, "threads", 1, 16),
                              d.get("tiles", True))
    if type(detector.tiles) is not bool:
        raise ValueError("detector.tiles must be a boolean")
    h = data.get("history", {})
    if not isinstance(h, dict) or set(h) - {"enabled", "annotated", "min_free_mib"}:
        raise ValueError("Invalid history configuration")
    if any(type(h.get(key, True)) is not bool for key in ("enabled", "annotated")):
        raise ValueError("history flags must be booleans")
    history = HistoryConfig(h.get("enabled", True), h.get("annotated", True),
                            integer({"min_free_mib": h.get("min_free_mib", 10240)},
                                    "min_free_mib", 512, 1048576))
    return Config(frozenset(e["kinds"]), frozenset(e["cameras"]), Path(s["root"]),
                  integer(s, "wait_seconds", 0, 60), integer(e, "max_age_seconds", 30, 1800),
                  path.stem if engine == "yolox" else o["model"], o["url"].rstrip("/"), integer(o, "threads", 1, 16),
                  integer(o, "timeout_seconds", 10, 300), t["enabled"],
                  Path(r["journal"]), r["queue"], hosts, mq_user, mq_password, engine, detector, history)
