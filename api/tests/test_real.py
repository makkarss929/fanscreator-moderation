"""The real provider path: uploads, frame signals, label scoring, and OpenAI's image categories.

Tests that need the self-hosted models skip when they are not downloaded
(python download_models.py .models); inside docker compose they are always there.
"""
import functools
import json

import cv2
import httpx
import numpy as np
import pytest
from fastapi.testclient import TestClient

from app import handler_fixed, vision
from app.config import Settings
from app.main import create_app
from app.provider import ProviderRateLimited, ProviderRejected, ProviderServerError
from app.provider_real import CascadeProvider, OpenAIModeration, RealProvider, combine, minor_score
from app.realmedia import sniff

from .conftest import as_user

MODELS = all((vision.MODELS_DIR / f).exists() for f in
             ("face_detection_yunet_2023mar.onnx", "genderage.onnx", "model_int8.onnx"))
needs_models = pytest.mark.skipif(not MODELS, reason="models not downloaded")


# ---- scoring one real frame --------------------------------------------------------------------

def test_no_face_no_sexual_content_rules_out_everything_but_self_harm():
    scores = combine({"nsfw": 0.02, "face_count": 0, "est_age": []}, None)
    assert scores == {"explicit": 0.02, "minor": 0.01, "sexual_violence": 0.02, "bestiality": 0.02,
                      "real_person": 0.01}
    assert "self_harm" not in scores                       # nothing checked it: held, never assumed safe


def test_a_face_leaves_real_person_unscored():
    scores = combine({"nsfw": 0.05, "face_count": 2, "est_age": [34, 31]}, None)
    assert scores["minor"] == 0.05 and "real_person" not in scores


@pytest.mark.parametrize("ages,expected", [([15], 0.95), ([17.5], 0.85), ([19], 0.65), ([23], 0.35), ([40, 30], 0.05),
                                           ([40, 14], 0.95)])
def test_minor_score_follows_the_youngest_face(ages, expected):
    assert minor_score(ages) == expected


def test_sexual_content_leaves_bestiality_and_sexual_violence_unscored():
    scores = combine({"nsfw": 0.93, "face_count": 2, "est_age": [30, 32]}, {"sexual": 0.9, "self_harm": 0.01,
                                                                          "violence": 0.02})
    assert scores["explicit"] == 0.93
    assert "bestiality" not in scores and "sexual_violence" not in scores


def test_sexual_and_violent_content_scores_sexual_violence():
    scores = combine({"nsfw": 0.9, "face_count": 1, "est_age": [30]}, {"sexual": 0.92, "violence": 0.88})
    assert scores["sexual_violence"] == 0.88


def test_sexual_content_without_a_visible_face_leaves_minor_unscored():
    assert "minor" not in combine({"nsfw": 0.9, "face_count": 0, "est_age": []}, None)


def test_openai_sexual_score_can_raise_explicit():
    assert combine({"nsfw": 0.2, "face_count": 0, "est_age": []}, {"sexual": 0.85})["explicit"] == 0.85


# ---- OpenAI's image categories -------------------------------------------------------------------

def openai_answering(status=200, body=None):
    def handle(request):
        return httpx.Response(status, json=body if body is not None else {})
    return OpenAIModeration("sk-test", 5.0, transport=httpx.MockTransport(handle))


def openai_result(scores, applied):
    return {"results": [{"flagged": False, "category_scores": scores, "category_applied_input_types": applied}]}


def test_only_categories_scored_on_the_image_are_used():
    body = openai_result(
        {"sexual": 0.7, "sexual/minors": 0.0, "self-harm": 0.1, "self-harm/intent": 0.3, "violence": 0.2,
         "harassment": 0.0},
        {"sexual": ["image"], "sexual/minors": [], "self-harm": ["image"], "self-harm/intent": ["image"],
         "violence": ["image"], "harassment": []})
    assert openai_answering(body=body).score_image(b"jpeg") == {"sexual": 0.7, "self_harm": 0.3, "violence": 0.2}


@pytest.mark.parametrize("status,error", [(429, ProviderRateLimited), (500, ProviderServerError), (401, ProviderRejected)])
def test_openai_failures_are_typed(status, error):
    with pytest.raises(error):
        openai_answering(status=status).score_image(b"jpeg")


def test_request_sends_the_image_as_a_data_url():
    seen = {}

    def handle(request):
        seen.update(json.loads(request.content))
        return httpx.Response(200, json=openai_result({"sexual": 0.0}, {"sexual": ["image"]}))
    OpenAIModeration("sk-test", 5.0, transport=httpx.MockTransport(handle)).score_image(b"\xff\xd8")
    assert seen["model"] == "omni-moderation-latest"
    assert seen["input"][0]["image_url"]["url"].startswith("data:image/jpeg;base64,")


# ---- routing -------------------------------------------------------------------------------------

class Recorder:
    def __init__(self):
        self.calls = 0

    def score(self, media_id, frames):
        self.calls += 1
        return {"status": "scored", "frames": []}


def test_real_files_go_to_the_models_and_test_documents_to_the_mock():
    real, paid = Recorder(), Recorder()
    cascade = CascadeProvider(real, paid)
    cascade.score("m", [{"frame_file": "m/frame_0000.jpg"}])
    cascade.score("m", [{"skin_ratio": 0.1}])
    assert (real.calls, paid.calls) == (1, 1)
    with pytest.raises(ProviderRejected):
        cascade.score("m", [{"frame_file": "x"}, {"skin_ratio": 0.1}])


# ---- cheap image signals -------------------------------------------------------------------------

def landscape(seed=0):
    img = np.zeros((360, 640, 3), np.uint8)
    img[:200] = (230, 170, 90)                  # blue sky (BGR)
    img[200:] = (60, 150, 40)                   # green field
    cv2.circle(img, (500 + seed * 5, 80), 30, (200, 240, 255), -1)
    return img


def test_phash_is_stable_for_the_same_picture_and_moves_for_a_different_one():
    a, b = vision.phash(landscape()), vision.phash(landscape(1))
    assert vision.hamming(a, b) <= 8
    assert vision.hamming(a, vision.phash(np.full((360, 640, 3), 255, np.uint8) - landscape())) > 20


def test_skin_fraction_and_motion():
    assert vision.skin_fraction(landscape()) < 0.05
    skin = np.full((100, 100, 3), (120, 160, 210), np.uint8)    # a skin tone (BGR)
    assert vision.skin_fraction(skin) > 0.9
    assert vision.motion(None, landscape()) == 0.0
    assert vision.motion(landscape(), landscape()) == 0.0
    assert vision.motion(landscape(), skin) > 0.1


# ---- the upload route ----------------------------------------------------------------------------

def jpeg(img) -> bytes:
    return cv2.imencode(".jpg", img)[1].tobytes()


def mp4(path, frames, fps=5):
    h, w = frames[0].shape[:2]
    writer = cv2.VideoWriter(str(path), cv2.VideoWriter_fourcc(*"mp4v"), fps, (w, h))
    for f in frames:
        writer.write(f)
    writer.release()
    return path.read_bytes()


@pytest.fixture
def upload_client(store, provider, queue, tmp_path):
    settings = Settings(handler="fixed", media_dir=str(tmp_path), max_upload_bytes=2_000_000)
    return TestClient(create_app(store, provider, queue, settings)), tmp_path


def test_sniffing_uses_the_bytes_not_the_name():
    assert sniff(b"\xff\xd8\xff\xe0") == ("image", "jpg")
    assert sniff(b"\x89PNG\r\n\x1a\n") == ("image", "png")
    assert sniff(b"\x00\x00\x00\x18ftypmp42") == ("video", "mp4")
    assert sniff(b"GIF89a") is None


def test_upload_stores_the_file_and_queues_a_job(upload_client, queue):
    client, media_dir = upload_client
    r = client.post("/media/upload", files={"file": ("lake.jpg", jpeg(landscape()), "image/jpeg")},
                    headers=as_user("member_v", "ws_verified"))
    assert r.status_code == 202 and r.json()["status"] == "pending"
    assert (media_dir / r.json()["id"] / "original.jpg").exists()
    assert len(queue.items) == 1


@pytest.mark.parametrize("name,data,status,reason", [
    ("notes.txt", b"hello", 415, "unsupported_file_type"),
    ("big.jpg", b"\xff\xd8\xff" + b"0" * 2_000_001, 413, "file_too_large"),
])
def test_upload_rejects_unsupported_or_oversized_files(upload_client, queue, name, data, status, reason):
    client, _ = upload_client
    r = client.post("/media/upload", files={"file": (name, data)}, headers=as_user("member_v", "ws_verified"))
    assert r.status_code == status and r.json()["reasons"] == [reason]
    assert queue.items == []


def test_generated_upload_with_a_prohibited_prompt_is_refused(upload_client, queue):
    client, _ = upload_client
    r = client.post("/media/upload", files={"file": ("gen.jpg", jpeg(landscape()))},
                    data={"prompt": "a 16-year-old on a beach"}, headers=as_user("member_v", "ws_verified"))
    assert r.status_code == 422 and r.json()["reasons"] == ["prompt:minor"]
    assert queue.items == []


def test_upload_requires_a_known_user(upload_client):
    client, _ = upload_client
    r = client.post("/media/upload", files={"file": ("a.jpg", jpeg(landscape()))},
                    headers=as_user("nobody", "ws_verified"))
    assert r.status_code == 403


# ---- real files end to end (self-hosted models) ----------------------------------------------------

def screen(client, store, queue, media_dir, provider, name, data, who=("member_u", "ws_unverified")):
    r = client.post("/media/upload", files={"file": (name, data)}, headers=as_user(*who))
    media_id = r.json()["id"]
    run_job = functools.partial(handler_fixed.run_job,
                                policy=handler_fixed.Policy(retry_backoff=0.01, media_dir=str(media_dir)))
    run_job(queue.items[-1][0], store, provider)
    return store.get_media(media_id)


@needs_models
def test_a_real_landscape_jpg_is_published_without_any_provider_call(upload_client, store, queue):
    client, media_dir = upload_client
    real = Recorder()
    media = screen(client, store, queue, media_dir, CascadeProvider(real, Recorder()), "lake.jpg", jpeg(landscape()))
    assert media["status"] == "published"
    assert len(media["doc"]["frames"]) == 1 and media["doc"]["frames"][0]["face_count"] == 0
    assert real.calls == 0                                   # decided by the local first pass


@needs_models
def test_a_real_mp4_is_decoded_at_one_frame_per_second(upload_client, store, queue, tmp_path):
    client, media_dir = upload_client
    data = mp4(tmp_path / "clip.mp4", [landscape(i % 3) for i in range(15)], fps=5)   # 3 seconds
    media = screen(client, store, queue, media_dir, CascadeProvider(Recorder(), Recorder()), "clip.mp4", data)
    assert media["doc"]["type"] == "video" and len(media["doc"]["frames"]) == 3
    assert all((media_dir / f["frame_file"]).exists() for f in media["doc"]["frames"])
    assert media["status"] == "published"


@needs_models
def test_an_uncertain_real_frame_goes_to_the_real_provider_and_unscored_labels_hold_it(upload_client, store, queue):
    client, media_dir = upload_client
    skin = np.full((360, 640, 3), (120, 160, 210), np.uint8)                       # mostly skin tone
    provider = CascadeProvider(RealProvider(str(media_dir), None), Recorder())     # no OpenAI key
    media = screen(client, store, queue, media_dir, provider, "skin.jpg", jpeg(skin))
    assert media["status"] == "held"                          # self_harm and others unchecked without OpenAI
    assert any("not_scored" in r for r in media["reasons"])


@needs_models
def test_an_unreadable_file_is_held(upload_client, store, queue):
    client, media_dir = upload_client
    media = screen(client, store, queue, media_dir, CascadeProvider(Recorder(), Recorder()), "broken.jpg",
                   b"\xff\xd8\xff" + b"not really a jpeg")
    assert media["status"] == "held" and media["reasons"] == ["file_unreadable"]
