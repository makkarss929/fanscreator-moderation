"""Uploaded real files: storing them, and turning them into frames the screening path understands.

The upload route stores the file under MEDIA_DIR/<media id>/ and creates media whose document has a
"file" and no frames yet. The worker calls prepare() before screening: it decodes the file at 1 fps,
writes each frame as a JPEG (the real provider reads them), computes the frame signals (vision.py) and
saves them on the document. From there a real file is screened exactly like a test document.
"""
import hashlib
import pathlib

import cv2

from . import vision

KINDS = {  # magic bytes -> (media type, extension); the client's filename and content type are not trusted
    b"\xff\xd8\xff": ("image", "jpg"),
    b"\x89PNG\r\n\x1a\n": ("image", "png"),
}


def sniff(head: bytes) -> tuple[str, str] | None:
    for magic, kind in KINDS.items():
        if head.startswith(magic):
            return kind
    if head[4:8] == b"ftyp":       # ISO base media: MP4 / MOV
        return ("video", "mp4")
    return None


def file_doc(data: bytes, filename: str, kind: tuple[str, str], prompt: str | None) -> dict:
    media_type, ext = kind
    doc = {"type": media_type, "source": "generation" if prompt else "upload", "frames": [],
           "file": {"name": filename[:200], "ext": ext, "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()}}
    if prompt:
        doc["prompt"] = prompt
    return doc


def original_path(media_dir: str, media_id: str, ext: str) -> pathlib.Path:
    return pathlib.Path(media_dir) / media_id / f"original.{ext}"


def save(media_dir: str, media_id: str, ext: str, data: bytes) -> None:
    path = original_path(media_dir, media_id, ext)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def needs_preparing(doc: dict) -> bool:
    return "file" in doc and not doc.get("frames")


def prepare(media: dict, media_dir: str) -> dict:
    """Decode, write frame JPEGs and compute signals. Returns the new document. Raises UnreadableMedia."""
    doc = dict(media["doc"])
    path = original_path(media_dir, media["id"], doc["file"]["ext"])
    frames = vision.decode(str(path), doc["type"])
    signals = vision.signals(frames)
    for i, (img, sig) in enumerate(zip(frames, signals)):
        name = f"{media['id']}/frame_{i:04d}.jpg"
        cv2.imwrite(str(pathlib.Path(media_dir) / name), img, [cv2.IMWRITE_JPEG_QUALITY, 90])
        sig["frame_file"] = name
    doc["frames"] = signals
    return doc
