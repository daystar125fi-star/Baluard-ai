"""Bounded HTTP client; no camera control, cloud AI, or action tools."""
import base64
import json
import urllib.request
from contextlib import contextmanager
import fcntl
import time
from .profiles import load_profile
from .events import image_color_mode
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
    if cfg.engine == "yolox":
        try:
            from .detector import ready
            ready(cfg)
        except Exception as exc:
            raise ServiceError("detector_unavailable_" + type(exc).__name__) from None
        return
    value = post_json(cfg.ollama_url + "/api/show", {"model": cfg.model}, 10)
    if "vision" not in value.get("capabilities", []):
        raise ServiceError("vision_model_required")


MONO = 'monochrome_or_low_saturation'
COLOR_NOTE = 'Imatge monocroma o de saturació molt baixa; els colors reals no es poden verificar.'

def profile_for(cfg, kind, camera):
    if cfg.engine == "yolox":
        from .detector import detector_profile
        return detector_profile(cfg)
    return load_profile(kind, camera)


def infer(cfg, event, jpeg, profile=None, manual=False, color_mode=None):
    if cfg.engine == "yolox":
        from .detector import detect
        with inference_slot(cfg.journal.parent / ".inference.lock", 0 if manual else cfg.timeout):
            try:
                return detect(cfg, jpeg, event.kind)
            except Exception as exc:
                raise ServiceError("detector_failed_" + type(exc).__name__) from None
    profile = profile or load_profile(event.kind, event.camera)
    mode = color_mode or image_color_mode(jpeg)
    image_hint = {
        MONO: 'Anàlisi de píxels: imatge monocroma o de saturació molt baixa. No especifiquis colors reals; només tons aparents clars/foscos.',
        'color_present': 'Anàlisi de píxels: hi ha informació de color; si la llum o la qualitat no són fiables, no donis colors per certs.',
        'unknown': 'El mode cromàtic no s’ha pogut determinar automàticament; comprova la imatge i declara qualsevol limitació.',
    }.get(mode, 'Mode cromàtic desconegut.')
    request = {
        "model": cfg.model, "stream": False, "format": SCHEMA, "keep_alive": "2m",
        "options": {"temperature": 0, "num_ctx": 4096, "num_predict": profile.num_predict,
                    "num_thread": cfg.threads},
        "messages": [
            {"role": "system", "content": profile.system},
            {"role": "user", "content": profile.request(getattr(event, "observed_at", None)) + "\n" + image_hint,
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
        if mode == MONO:
            # Keep the deterministic limitation even if the generative model omits it.
            if COLOR_NOTE not in result["limitations"]:
                prefix = result["limitations"][:max(0, 198-len(COLOR_NOTE))].rstrip(" .,;:")
                if prefix.casefold() in ("cap limitació rellevant", "cap limitació", "sense limitacions", "no hi ha limitacions rellevants"):
                    prefix = ""
                result["limitations"] = (prefix + ". " if prefix else "") + COLOR_NOTE
        return result
    except (KeyError, TypeError, ValueError, RecursionError):
        raise ServiceError("invalid_model_output") from None
