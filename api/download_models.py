"""Download the self-hosted models once, at image build time, and check each file's SHA-256.

    python download_models.py [target_dir]      (default: $MODELS_DIR or /models)

A changed or corrupted download fails the build instead of silently screening with a different model.

  face_detection_yunet_2023mar.onnx   OpenCV YuNet face detector              MIT
  genderage.onnx                      InsightFace age/gender (buffalo_l)      non-commercial research only
  model_int8.onnx                     AdamCodd/vit-base-nsfw-detector (int8)  Apache-2.0
"""
import hashlib
import os
import pathlib
import sys
import urllib.request

MODELS = {
    "face_detection_yunet_2023mar.onnx": (
        "https://huggingface.co/opencv/face_detection_yunet/resolve/main/face_detection_yunet_2023mar.onnx",
        "8f2383e4dd3cfbb4553ea8718107fc0423210dc964f9f4280604804ed2552fa4"),
    "genderage.onnx": (
        "https://huggingface.co/public-data/insightface/resolve/main/models/buffalo_l/genderage.onnx",
        "4fde69b1c810857b88c64a335084f1c3fe8f01246c9a191b48c7bb756d6652fb"),
    "model_int8.onnx": (
        "https://huggingface.co/AdamCodd/vit-base-nsfw-detector/resolve/main/onnx/model_int8.onnx",
        "d25aa73fe1eec78459e35ff911e2af98f652ee919b48d9c54316c86d5ff435fa"),
}


def sha256(path: pathlib.Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def main(target: str) -> None:
    folder = pathlib.Path(target)
    folder.mkdir(parents=True, exist_ok=True)
    for name, (url, expected) in MODELS.items():
        path = folder / name
        if not (path.exists() and sha256(path) == expected):
            print(f"downloading {name}", flush=True)
            tmp = path.with_suffix(".part")
            urllib.request.urlretrieve(url, tmp)
            tmp.rename(path)
        actual = sha256(path)
        if actual != expected:
            sys.exit(f"{name}: sha256 {actual} does not match {expected}")
        print(f"ok {name} ({path.stat().st_size / 1e6:.1f} MB)")


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else os.getenv("MODELS_DIR", "/models"))
