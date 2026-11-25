"""The lenient provider adapter: their mock may differ from my stand-in in route, score shape and
signature format, so each of those is configurable or tolerant (see README, Assumptions)."""
import json

import httpx
import pytest
from fastapi.testclient import TestClient

from app import signing
from app.config import Settings
from app.main import create_app
from app.provider import MockPaidProvider, ProviderMalformed, build_provider, parse_scored_frames

from .conftest import RecordingQueue, as_user
from .docs import frame, video

SECRET = Settings().webhook_secret


# ---- scoring route ----------------------------------------------------------------------------

def provider_answering(path_seen: list, score_path="/v1/score"):
    def handle(request: httpx.Request):
        path_seen.append(request.url.path)
        return httpx.Response(200, json={"frames": [{"index": 0, "scores": {"minor": 0.01}}]})
    return MockPaidProvider("http://paid.test", 1.0, "http://cb.test", score_path, transport=httpx.MockTransport(handle))


def test_default_scoring_route_is_v1_score():
    seen = []
    provider_answering(seen).score("m1", [frame()])
    assert seen == ["/v1/score"]


@pytest.mark.parametrize("configured,expected", [("/moderate", "/moderate"), ("api/v2/classify", "/api/v2/classify")])
def test_scoring_route_comes_from_provider_score_path(monkeypatch, configured, expected):
    monkeypatch.setenv("PROVIDER_SCORE_PATH", configured)
    monkeypatch.setenv("MODERATION_PROVIDER", "mock")
    settings = Settings.from_env()
    assert build_provider(settings).score_path == expected
    monkeypatch.setenv("MODERATION_PROVIDER", "real")          # real files to the models, test documents to the mock
    assert build_provider(Settings.from_env()).paid.score_path == expected
    seen = []
    provider_answering(seen, settings.provider_score_path).score("m1", [frame()])
    assert seen == [expected]


# ---- score shapes -----------------------------------------------------------------------------

def test_nested_scores_are_accepted():
    assert parse_scored_frames({"frames": [{"index": 3, "scores": {"minor": 0.2, "explicit": 0.9}}]}) == \
        [{"index": 3, "scores": {"minor": 0.2, "explicit": 0.9}}]


def test_flat_label_map_is_accepted_and_unknown_keys_ignored():
    body = {"frames": [{"index": 1, "minor": 0.2, "explicit": 0.9, "frame_id": "abc", "latency_ms": 12}]}
    assert parse_scored_frames(body) == [{"index": 1, "scores": {"minor": 0.2, "explicit": 0.9}}]


def test_missing_index_defaults_to_position():
    body = {"frames": [{"minor": 0.1}, {"scores": {"minor": 0.3}}]}
    assert [f["index"] for f in parse_scored_frames(body)] == [0, 1]


@pytest.mark.parametrize("body", [
    {"frames": [{"index": 0, "frame_id": "abc"}]},          # flat, but no known label
    {"frames": [{"index": 0, "scores": [0.1, 0.2]}]},        # scores not an object
    {"frames": [{"index": 0, "minor": 1.7}]},                # out of range
    {"frames": [{"index": 0, "minor": "high"}]},             # not a number
    {"results": []},                                          # no frames list
])
def test_unusable_shapes_are_malformed(body):
    with pytest.raises(ProviderMalformed):
        parse_scored_frames(body)


# ---- signatures -------------------------------------------------------------------------------

RAW = b'{"media_id": "m1", "frames": []}'
DIGEST = signing.sign(SECRET, RAW)


@pytest.mark.parametrize("header", [DIGEST, DIGEST.upper(), f"sha256={DIGEST}", f"SHA256={DIGEST}", f"  {DIGEST} "])
def test_hex_and_prefixed_signatures_are_accepted(header):
    assert signing.verify(SECRET, RAW, header)


@pytest.mark.parametrize("header", ["", None, "nope", f"sha1={DIGEST}", f"sha256={DIGEST[:-1]}0",
                                    signing.sign("other-secret", RAW)])
def test_wrong_or_missing_signatures_are_rejected(header):
    assert not signing.verify(SECRET, RAW, header)


def test_callback_with_a_prefixed_signature_is_applied(store, provider):
    client = TestClient(create_app(store, provider, RecordingQueue(), Settings(handler="fixed")))
    response = client.post("/media", json=video([frame()]), headers=as_user("member_v", "ws_verified"))
    media_id = response.json()["id"]
    payload = json.dumps({"media_id": media_id, "frames": [{"index": 0, "minor": 0.01, "sexual_violence": 0.01,
                          "bestiality": 0.01, "self_harm": 0.01, "real_person": 0.01, "explicit": 0.02}]}).encode()
    posted = client.post("/provider/callback", content=payload,
                         headers={"Content-Type": "application/json", "X-Signature": "sha256=" + signing.sign(SECRET, payload)})
    assert posted.status_code == 200 and posted.json()["applied"] is True
    assert client.get(f"/media/{media_id}", headers=as_user("member_v", "ws_verified")).json()["status"] == "published"
