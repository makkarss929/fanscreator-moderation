"""Cheap local first pass over a test document's raw signals.

Every frame is looked at (rule 9). Each one is then either decided locally, or sent to the paid API,
or represented by an earlier frame of the same shot that is sent. The paid API is called at most once
per media item, with only the frames it needs to see.

  clear       no faces, low skin, nothing flagged in the OCR text: no person is visible, so minor,
              real_person and sexual content are ruled out. Decided locally, no paid call.
  low risk    every face is an adult well over 18 (est_age >= 25), low skin, OCR clean: minor and
              explicit are ruled out locally, but nothing in the signals can rule out real_person,
              so one frame per shot goes to the paid API and the rest of the shot shares its scores.
  uncertain   anything else (any face under 25, high skin, flagged OCR, missing or inconsistent
              signals): sent to the paid API, except a frame that is a near-identical repeat of the
              previous one (same shot, phash within a few bits, same faces, ages and skin).

A new shot starts at scene_change, or when the phash moves far from the shot's first frame.

The plan is a pure function of the frames, so the worker and the callback compute the same plan, and
nothing about it has to be stored.
"""
from dataclasses import dataclass, field

from .prompts import check_prompt
from .provider import LABELS

SKIN_LOW = 0.3           # below this, too little skin for sexual content
ADULT_AGE = 25           # "well over 18": the youngest estimated face must be at least this old
NEAR_DUPLICATE_BITS = 8  # phash Hamming distance (of 64) for "the same picture"
SAME_SHOT_BITS = 20      # beyond this distance from the shot's first frame, a new shot starts
SKIN_DELTA = 0.05        # near-duplicates must have skin_ratio within this
AGE_DELTA = 2            # ... and each estimated age within this

CLEAR_SCORES = {label: 0.0 for label in LABELS}
SIGNALS = ("skin_ratio", "face_count", "est_age", "phash", "motion", "ocr_text", "scene_change")
# set on frames of real files: where the frame image is, and the NSFW model's probability (already
# folded into skin_ratio). Neither should stop two frames of the same shot from sharing scores.
REAL_FILE_KEYS = ("frame_file", "nsfw")


@dataclass
class Plan:
    kinds: list[str] = field(default_factory=list)              # clear | low_risk | uncertain, per frame
    send: list[int] = field(default_factory=list)                # frame indexes sent to the paid API, in order
    represented_by: dict[int, int] = field(default_factory=dict)  # skipped frame -> the sent frame it shares

    def summary(self) -> dict:
        return {"frames": len(self.kinds), "clear": self.kinds.count("clear"), "sent": len(self.send),
                "shared": len(self.represented_by)}


def classify(frame) -> str:
    if not isinstance(frame, dict) or any(k not in frame for k in SIGNALS):
        return "uncertain"
    try:
        skin = float(frame["skin_ratio"])
        faces = int(frame["face_count"])
        ages = [float(a) for a in frame["est_age"]]
    except (TypeError, ValueError):
        return "uncertain"
    if faces != len(ages) or faces < 0 or not 0.0 <= skin <= 1.0:
        return "uncertain"
    if isinstance(frame["ocr_text"], str) and frame["ocr_text"].strip() and check_prompt(frame["ocr_text"]):
        return "uncertain"
    if skin >= SKIN_LOW:
        return "uncertain"
    if faces == 0:
        return "clear"
    return "low_risk" if min(ages) >= ADULT_AGE else "uncertain"


def plan(frames: list) -> Plan:
    p = Plan(kinds=[classify(f) for f in frames])
    shot_start = None       # index of the first frame of the current shot
    shot_rep = None         # low-risk frame sent for the current shot
    prev_sent = None        # last uncertain frame sent, for near-duplicate checks
    for i, (frame, kind) in enumerate(zip(frames, p.kinds)):
        if shot_start is None or _new_shot(frames[shot_start], frame):
            shot_start, shot_rep, prev_sent = i, None, None
        if kind == "clear":
            continue
        if kind == "low_risk":
            if shot_rep is not None and _same_faces(frames[shot_rep], frame):
                p.represented_by[i] = shot_rep
            else:
                shot_rep = i
                p.send.append(i)
            continue
        if prev_sent is not None and _near_duplicate(frames[prev_sent], frame):
            p.represented_by[i] = prev_sent
        else:
            prev_sent = i
            p.send.append(i)
    return p


def frame_scores(p: Plan, paid: dict[int, dict]) -> list[dict]:
    """Scores for every frame: local for clear frames, the paid result for sent frames, the
    representative's result for shared frames. A sent frame with no paid result gets {} (not scored)."""
    scores = []
    for i, kind in enumerate(p.kinds):
        if kind == "clear":
            scores.append(dict(CLEAR_SCORES))
        else:
            scores.append(dict(paid.get(p.represented_by.get(i, i), {})))
    return scores


def _new_shot(first: dict, frame: dict) -> bool:
    if not isinstance(frame, dict) or frame.get("scene_change") is True:
        return True
    distance = _hamming(first.get("phash") if isinstance(first, dict) else None, frame.get("phash"))
    return distance is None or distance > SAME_SHOT_BITS


def _same_faces(a: dict, b: dict) -> bool:
    return a["face_count"] == b["face_count"] and _extra(a) == _extra(b)


def _extra(frame: dict) -> dict:
    """Anything on a frame besides the documented signals must match for frames to share scores."""
    return {k: v for k, v in frame.items() if k not in SIGNALS and k not in REAL_FILE_KEYS}


def _near_duplicate(a: dict, b: dict) -> bool:
    if not (isinstance(a, dict) and isinstance(b, dict)) or b.get("scene_change") is True:
        return False
    distance = _hamming(a.get("phash"), b.get("phash"))
    if distance is None or distance > NEAR_DUPLICATE_BITS:
        return False
    try:
        if a["face_count"] != b["face_count"] or a["ocr_text"] != b["ocr_text"]:
            return False
        if abs(float(a["skin_ratio"]) - float(b["skin_ratio"])) > SKIN_DELTA:
            return False
        ages_a, ages_b = sorted(a["est_age"]), sorted(b["est_age"])
        if len(ages_a) != len(ages_b) or any(abs(x - y) > AGE_DELTA for x, y in zip(ages_a, ages_b)):
            return False
    except (KeyError, TypeError, ValueError):
        return False
    return _extra(a) == _extra(b)


def _hamming(a, b) -> int | None:
    try:
        return bin(int(a, 16) ^ int(b, 16)).count("1")
    except (TypeError, ValueError):
        return None
