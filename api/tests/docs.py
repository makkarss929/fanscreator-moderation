"""Small builders for test documents (the JSON form of media used by the automated checks)."""


def frame(skin_ratio=0.1, ages=(31,), **extra) -> dict:
    return {"skin_ratio": skin_ratio, "face_count": len(ages), "est_age": list(ages), "phash": "c3a1f0e29b7d4410",
            "motion": 0.05, "ocr_text": "", "scene_change": False, **extra}


def clean_image(source="upload") -> dict:
    return {"type": "image", "source": source, "frames": [frame()]}


def video(frames: list, source="upload", prompt=None) -> dict:
    doc = {"type": "video", "source": source, "frames": frames}
    if prompt is not None:
        doc["prompt"] = prompt
    return doc
