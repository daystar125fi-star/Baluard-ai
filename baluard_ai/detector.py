"""Local COCO YOLOX ONNX detector. No generative prompts or external requests."""
from dataclasses import dataclass
from functools import lru_cache
from hashlib import sha256
from io import BytesIO
import json

import numpy as np
from PIL import Image

# COCO class indices in the official YOLOX models. The general CLI defaults to people.
CLASSES = {0: "person", 1: "bicycle", 2: "car", 3: "motorcycle", 5: "bus", 7: "truck"}
TARGETS = {"person": (0,), "intrusion_person": (0,), "general": (0,),
           "vehicle": (1, 2, 3, 5, 7)}
MAX_SIDE = 4096
MAX_DETECTIONS = 50
LIMITATIONS = "Una sola captura i detecció probabilística; no confirma identitat, intenció ni si és dins la finca."


@dataclass(frozen=True)
class DetectorProfile:
    revision: str
    max_side: int = MAX_SIDE
    num_predict: int = 0


def detector_profile(cfg):
    d = cfg.detector
    revision = sha256(json.dumps({"engine": "yolox", "version": 1, "model": cfg.model,
                                  "confidence": d.confidence, "uncertain": d.uncertain_confidence,
                                  "tiles": d.tiles, "threads": d.threads, "max_side": MAX_SIDE},
                                 sort_keys=True).encode()).hexdigest()[:16]
    return DetectorProfile(revision)


@lru_cache(maxsize=2)
def session(path, threads):
    # The official model is explicitly installed by the operator. Never download
    # a model when processing an image; no GPU or external provider is used.
    import onnxruntime as ort
    ort.disable_telemetry_events()
    if not path.is_file():
        raise ValueError("missing detector model")
    opts = ort.SessionOptions()
    opts.intra_op_num_threads = threads
    opts.inter_op_num_threads = 1
    opts.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
    net = ort.InferenceSession(str(path), sess_options=opts, providers=["CPUExecutionProvider"])
    input_shape(net)
    return net


def input_shape(net):
    # Official YOLOX COCO fixed-shape exports, raw head outputs (strides 8/16/32).
    inputs = net.get_inputs()
    outputs = net.get_outputs()
    if len(inputs) != 1 or len(outputs) != 1:
        raise ValueError("unexpected detector contract")
    shape = inputs[0].shape
    if (len(shape) != 4 or shape[:2] != [1, 3] or inputs[0].type != "tensor(float)"
            or shape[2:] not in ([416, 416], [640, 640])):
        raise ValueError("unsupported YOLOX input")
    return tuple(shape[2:])


def ready(cfg):
    session(cfg.detector.path, cfg.detector.threads)


def preprocess(image, shape):
    h, w = shape
    ratio = min(w / image.width, h / image.height)
    resized = image.resize((max(1, int(image.width * ratio)), max(1, int(image.height * ratio))),
                           Image.Resampling.BILINEAR)
    # YOLOX official demo uses BGR pixels in [0,255], padded at bottom/right.
    padded = np.full((h, w, 3), 114, dtype=np.float32)
    pixels = np.asarray(resized, dtype=np.float32)[:, :, ::-1]
    padded[:pixels.shape[0], :pixels.shape[1]] = pixels
    return np.ascontiguousarray(padded.transpose(2, 0, 1)[None]), ratio


@lru_cache(maxsize=2)
def grid(shape):
    h, w = shape
    grids, strides = [], []
    for stride in (8, 16, 32):
        y, x = np.indices((h // stride, w // stride))
        g = np.stack((x, y), axis=-1).reshape(-1, 2)
        grids.append(g)
        strides.append(np.full((len(g), 1), stride))
    return np.concatenate(grids), np.concatenate(strides)


def decoded_candidates(raw, shape, ratio, image_size, targets, threshold):
    g, strides = grid(shape)
    raw = np.asarray(raw)
    if raw.shape != (1, len(g), 85) or not np.isfinite(raw).all():
        raise ValueError("unexpected YOLOX output")
    pred = raw[0]
    # The raw official exports include sigmoid object and COCO class scores.
    if np.any(pred[:, 4:] < 0) or np.any(pred[:, 4:] > 1):
        raise ValueError("invalid YOLOX probabilities")
    # Use the winning COCO class, not the best requested class regardless of
    # alternatives; an animal must not become a person just because of filtering.
    classes = pred[:, 5:].argmax(axis=1)
    scores = pred[:, 4] * pred[np.arange(len(pred)), 5 + classes]
    indices = np.flatnonzero((scores >= threshold) & np.isin(classes, targets))
    if not len(indices):
        return []
    p = pred[indices]
    centers = (p[:, :2] + g[indices]) * strides[indices] / ratio
    sizes = np.exp(np.clip(p[:, 2:4], -20, 20)) * strides[indices] / ratio
    boxes = np.concatenate((centers - sizes / 2, centers + sizes / 2), axis=1)
    w, h = image_size
    boxes = np.clip(boxes, [0, 0, 0, 0], [w, h, w, h])
    return [(int(classes[i]), float(scores[i]), tuple(map(float, b)))
            for i, b in zip(indices, boxes) if b[2] > b[0] and b[3] > b[1]]


def iou(a, b):
    area = max(0, min(a[2], b[2])-max(a[0], b[0])) * max(0, min(a[3], b[3])-max(a[1], b[1]))
    union = (a[2]-a[0])*(a[3]-a[1]) + (b[2]-b[0])*(b[3]-b[1]) - area
    return area / union if union else 0


def nms(candidates):
    kept = []
    # Bound CPU and result size; confidence-first, cross-tile class-wise NMS.
    for candidate in sorted(candidates, key=lambda x: -x[1])[:1000]:
        if any(c[0] == candidate[0] and iou(c[2], candidate[2]) > .45 for c in kept):
            continue
        kept.append(candidate)
        if len(kept) >= MAX_DETECTIONS:
            break
    return kept


def crops(image, tiles):
    w, h = image.size
    yield image, 0, 0
    if tiles and max(w, h) > 960 and min(w, h) > 480:
        # Whole image and four overlapping crops for distant subjects.
        cw, ch = int(w*.6), int(h*.6)
        for x in (0, w-cw):
            for y in (0, h-ch):
                yield image.crop((x, y, x+cw, y+ch)), x, y


def detect(cfg, jpeg, kind):
    d = cfg.detector
    net = session(d.path, d.threads)
    shape = input_shape(net)
    with Image.open(BytesIO(jpeg)) as source:
        image = source.convert("RGB")
    candidates = []
    for tile, x, y in crops(image, d.tiles):
        tensor, ratio = preprocess(tile, shape)
        raw = net.run(None, {net.get_inputs()[0].name: tensor})[0]
        for cls, score, (x1,y1,x2,y2) in decoded_candidates(raw,shape,ratio,tile.size,TARGETS[kind],d.uncertain_confidence):
            candidates.append((cls, score, (x1+x,y1+y,x2+x,y2+y)))
    return summarize(nms(candidates), image.size, d.confidence, kind)


def summarize(candidates, image_size, confidence, kind):
    w, h = image_size
    detections = [
        {"class": CLASSES[cls], "confidence": round(score, 4), "confirmed": score >= confidence,
         "bbox": [round(x/w if i%2 == 0 else x/h, 5) for i,x in enumerate(box)]}
        for cls, score, box in candidates
    ]
    confirmed = sum(d["confirmed"] for d in detections)
    subject = "vehicles" if kind == "vehicle" else "persones"
    if confirmed:
        visible = "yes"
        description = f"Presència de {subject} detectada. Requadres confirmats: {confirmed} (poden solapar-se)."
    elif detections:
        visible = "uncertain"
        description = f"Possible detecció de {subject}, amb confiança insuficient."
    else:
        visible = "no"
        description = f"El detector no ha identificat {subject} en aquesta captura."
    if detections:
        description += f" Puntuació màxima: {max(d['confidence'] for d in detections):.0%}."
    return {"subject_visible": visible, "description": description,
            "limitations": LIMITATIONS, "detections": detections}
