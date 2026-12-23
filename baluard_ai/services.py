"""Bounded HTTP client; no camera control, cloud AI, or action tools."""
import base64
import json
import urllib.request
from contextlib import contextmanager
import fcntl
import time
from .profiles import load_profile
from urllib.error import HTTPError, URLError


class ServiceError(RuntimeError):
    pass


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def post_json(url, payload, timeout):
    request = urllib.request.Request(url, data=json.dumps(payload).encode(),
                                    headers={"Content-Type": "application/json"}, method="POST")
    try:
        # Keep JPEGs off implicit proxy and redirect routes.
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
        with opener.open(request, timeout=timeout) as response:
            data = response.read(1024 * 1024 + 1)
        if len(data) > 1024 * 1024:
            raise ServiceError("response_too_large")
        value = json.loads(data)
        if not isinstance(value, dict):
            raise ServiceError("invalid_response")
        return value
    except HTTPError as exc:
        # Never retain the exception URL.
        raise ServiceError(f"http_{exc.code}") from None
    except (URLError, OSError, ValueError, RecursionError):
        raise ServiceError("transport_or_json") from None


SCHEMA = {
    "type": "object",
    "properties": {
        "subject_visible": {"type": "string", "enum": ["yes", "no", "uncertain"]},
        "description": {"type": "string"},
        "limitations": {"type": "string"},
    },
    "required": ["subject_visible", "description", "limitations"],
    "additionalProperties": False,
}
@contextmanager
def inference_slot(path, wait_seconds):
    """A single CPU inference across automatic and manual CLI processes."""
    deadline = time.monotonic() + wait_seconds
    with path.open("a") as lock:
        while True:
            try:
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise ServiceError("inference_busy") from None
                time.sleep(min(.2, max(0, deadline - time.monotonic())))
        try:
            yield
        finally:
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)



def model_ready(cfg):
    value = post_json(cfg.ollama_url + "/api/show", {"model": cfg.model}, 10)
    if "vision" not in value.get("capabilities", []):
        raise ServiceError("vision_model_required")


def infer(cfg, event, jpeg, profile=None, manual=False):
    profile = profile or load_profile(event.kind, event.camera)
    request = {
        "model": cfg.model, "stream": False, "format": SCHEMA, "keep_alive": "2m",
        "options": {"temperature": 0, "num_ctx": 4096, "num_predict": profile.num_predict,
                    "num_thread": cfg.threads},
        "messages": [
            {"role": "system", "content": profile.system},
            {"role": "user", "content": profile.request(getattr(event, "observed_at", None)),
             "images": [base64.b64encode(jpeg).decode("ascii")]},
        ],
    }
    # Manual work never queues behind an active automatic inference. An automatic
    # job may wait for a manual inference already in flight; no effect on alarms.
    with inference_slot(cfg.journal.parent / ".inference.lock", 0 if manual else cfg.timeout):
        response = post_json(cfg.ollama_url + "/api/chat", request, cfg.timeout)
    try:
        result = json.loads(response["message"]["content"])
        if (not isinstance(result, dict) or set(result) != set(SCHEMA["required"])
                or result["subject_visible"] not in ("yes", "no", "uncertain")):
            raise ValueError
        for key, limit in (("description", 350), ("limitations", 200)):
            if not isinstance(result[key], str) or not result[key].strip():
                raise ValueError
            result[key] = " ".join(result[key].split())[:limit]
        return result
    except (KeyError, TypeError, ValueError, RecursionError):
        raise ServiceError("invalid_model_output") from None
