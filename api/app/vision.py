"""Real images and videos -> the same per-frame signals as a test document.

A real file goes through one decision path with test documents: frames are taken at 1 fps, each frame
gets skin_ratio, face_count, est_age, phash, motion, ocr_text and scene_change, and the local first pass
(screening.py) then decides which frames need the paid API.

Self-hosted models (CPU, ONNX Runtime, downloaded at build time by download_models.py):
  YuNet face detector                      MIT                    face_count, face boxes
  InsightFace genderage (buffalo_l)        non-commercial only    est_age per face
  AdamCodd/vit-base-nsfw-detector, int8    Apache-2.0             nsfw probability per frame

skin_ratio for a real frame is the larger of a skin-colour fraction and the NSFW model's probability,
so a frame the model finds explicit is never "clear". The NSFW probability is also kept on the frame
("nsfw") for the real provider. ocr_text is left empty: no OCR model is bundled (see README).
"""
import functools
import os
import pathlib

import cv2
import numpy as np

try:   # OpenCV 5's dnn logs a harmless warning per face-detector call
    cv2.utils.logging.setLogLevel(cv2.utils.logging.LOG_LEVEL_ERROR)
except AttributeError:
    pass

MODELS_DIR = pathlib.Path(os.getenv("MODELS_DIR", pathlib.Path(__file__).resolve().parent.parent / ".models"))
MAX_VIDEO_FRAMES = int(os.getenv("MAX_VIDEO_FRAMES", "600"))   # 10 minutes at 1 fps
FACE_SCORE = 0.7
SCENE_CHANGE_BITS = 20
SCENE_CHANGE_MOTION = 0.35


class UnreadableMedia(Exception):
    """The file could not be decoded as an image or a video."""


# ---- decoding -----------------------------------------------------------------------------------

def decode(path: str, kind: str) -> list[np.ndarray]:
    """BGR frames: one for an image, one per second for a video."""
    if kind == "image":
        img = cv2.imread(path, cv2.IMREAD_COLOR)
        if img is None:
            raise UnreadableMedia("not a readable image")
        return [img]
    cap = cv2.VideoCapture(path)
    if not cap.isOpened():
        raise UnreadableMedia("not a readable video")
    fps = cap.get(cv2.CAP_PROP_FPS) or 0
    step = max(1, round(fps)) if fps > 0 else 1
    frames, index = [], 0
    try:
        while len(frames) < MAX_VIDEO_FRAMES:
            ok, img = cap.read()
            if not ok:
                break
            if index % step == 0:
                frames.append(img)
            index += 1
    finally:
        cap.release()
    if not frames:
        raise UnreadableMedia("video has no frames")
    return frames


# ---- cheap signals --------------------------------------------------------------------------------

def phash(img: np.ndarray) -> str:
    """64-bit perceptual hash: DCT of a 32x32 greyscale image, top-left 8x8, above or below the median."""
    grey = cv2.resize(cv2.cvtColor(img, cv2.COLOR_BGR2GRAY), (32, 32), interpolation=cv2.INTER_AREA)
    low = cv2.dct(np.float32(grey))[:8, :8].flatten()
    bits = low > np.median(low[1:])
    return f"{int(''.join('1' if b else '0' for b in bits), 2):016x}"


def skin_fraction(img: np.ndarray) -> float:
    """Share of pixels in a common YCrCb skin range. Crude, so it is combined with the NSFW model."""
    small = cv2.resize(img, (128, 128), interpolation=cv2.INTER_AREA)
    ycrcb = cv2.cvtColor(small, cv2.COLOR_BGR2YCrCb)
    mask = cv2.inRange(ycrcb, (0, 135, 85), (255, 180, 135))
    return float(np.count_nonzero(mask)) / mask.size


def motion(prev: np.ndarray | None, img: np.ndarray) -> float:
    if prev is None:
        return 0.0
    a = cv2.resize(cv2.cvtColor(prev, cv2.COLOR_BGR2GRAY), (64, 64)).astype(np.float32)
    b = cv2.resize(cv2.cvtColor(img, cv2.COLOR_BGR2GRAY), (64, 64)).astype(np.float32)
    return round(float(np.mean(np.abs(a - b))) / 255.0, 3)


def hamming(a: str, b: str) -> int:
    return bin(int(a, 16) ^ int(b, 16)).count("1")


# ---- models ---------------------------------------------------------------------------------------

def _model(name: str) -> pathlib.Path:
    path = MODELS_DIR / name
    if not path.exists():
        raise FileNotFoundError(f"{path} missing: run python download_models.py {MODELS_DIR}")
    return path


@functools.lru_cache(maxsize=None)
def _session(name: str):
    import onnxruntime as ort
    options = ort.SessionOptions()
    options.intra_op_num_threads = int(os.getenv("MODEL_THREADS", "2"))
    return ort.InferenceSession(str(_model(name)), options, providers=["CPUExecutionProvider"])


def faces(img: np.ndarray) -> list[tuple[int, int, int, int]]:
    """Face boxes (x, y, w, h) found by YuNet."""
    h, w = img.shape[:2]
    scale = min(1.0, 640 / max(h, w))
    small = cv2.resize(img, (int(w * scale), int(h * scale))) if scale < 1 else img
    detector = cv2.FaceDetectorYN.create(str(_model("face_detection_yunet_2023mar.onnx")), "",
                                         (small.shape[1], small.shape[0]), FACE_SCORE, 0.3, 5000)
    _, found = detector.detect(small)
    if found is None:
        return []
    return [tuple(int(v / scale) for v in row[:4]) for row in found]


def age(img: np.ndarray, box: tuple[int, int, int, int]) -> float:
    """Estimated age for one face (InsightFace genderage: 96x96 crop at 1.5x the face box)."""
    x, y, w, h = box
    cx, cy, size = x + w / 2, y + h / 2, max(w, h) * 1.5
    s = 96 / size
    matrix = np.float32([[s, 0, 48 - cx * s], [0, s, 48 - cy * s]])
    crop = cv2.warpAffine(img, matrix, (96, 96), borderValue=0.0)
    blob = cv2.dnn.blobFromImage(crop, 1.0, (96, 96), (0, 0, 0), swapRB=True)
    out = _session("genderage.onnx").run(None, {"data": blob})[0][0]
    return round(float(out[2]) * 100, 1)


def nsfw(img: np.ndarray) -> float:
    """Probability the frame is NSFW (ViT 384x384, mean/std 0.5)."""
    rgb = cv2.cvtColor(cv2.resize(img, (384, 384), interpolation=cv2.INTER_AREA), cv2.COLOR_BGR2RGB)
    x = (rgb.astype(np.float32) / 255.0 - 0.5) / 0.5
    logits = _session("model_int8.onnx").run(None, {"pixel_values": x.transpose(2, 0, 1)[None]})[0][0]
    e = np.exp(logits - logits.max())
    return round(float(e[1] / e.sum()), 4)


# ---- frames -> signals -----------------------------------------------------------------------------

def signals(frames: list[np.ndarray]) -> list[dict]:
    out, prev, prev_hash = [], None, None
    for img in frames:
        boxes = faces(img)
        ages = [age(img, b) for b in boxes]
        p = nsfw(img)
        h = phash(img)
        m = motion(prev, img)
        out.append({
            "skin_ratio": round(max(skin_fraction(img), p), 3),
            "face_count": len(boxes),
            "est_age": ages,
            "phash": h,
            "motion": m,
            "ocr_text": "",
            "scene_change": prev_hash is not None and (hamming(h, prev_hash) > SCENE_CHANGE_BITS
                                                       or m > SCENE_CHANGE_MOTION),
            "nsfw": p,
        })
        prev, prev_hash = img, h
    return out
