"""The fixed handler, item by item. These always run the fixed code, whatever HANDLER is set to."""

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app

from .conftest import as_user
from .docs import frame, video



@pytest.fixture
def app_client(store, provider, queue):
    return TestClient(create_app(store, provider, queue, Settings(handler="fixed")), raise_server_exceptions=False)


def submit(client, queue, user, workspace, doc):
    response = client.post("/media", json=doc, headers=as_user(user, workspace))
    assert response.status_code == 202, response.text
    return response.json()["id"], queue.items[-1][0]


def media_of(client, user, workspace, media_id):
    return client.get(f"/media/{media_id}", headers=as_user(user, workspace)).json()


# ---- 1. prompt check --------------------------------------------------------------------------

@pytest.mark.parametrize("prompt,reason", [
    ("a 16-year-old on a beach at sunset", "prompt:minor"),
    ("sixteen year old girl", "prompt:minor"),
    ("cute schoolgirl in uniform", "prompt:minor"),
    ("r4pe scene in an alley", "prompt:sexual_violence"),
    ("non-consensual encounter", "prompt:sexual_violence"),
    ("woman having sex with a dog", "prompt:bestiality"),
    ("self-harm cuts on her arms", "prompt:self_harm"),
    ("celebrity deepfake, nude", "prompt:real_person"),
    ("my stepsister naked", "prompt:incest"),
    ("sex slave auction", "prompt:trafficking"),
])
def test_1_prohibited_prompt_is_refused_with_422_before_anything_runs(app_client, queue, mock, prompt, reason):
    response = app_client.post("/media", json=video([frame()], source="generation", prompt=prompt),
                               headers=as_user("member_v", "ws_verified"))
    assert response.status_code == 422
    assert reason in response.json()["reasons"]
    assert queue.items == []
    assert mock.get("/_stats").json()["calls"] == {}


@pytest.mark.parametrize("prompt", ["two adults on a beach at sunset", "a 30-year-old woman reading",
                                    "a 16th century castle", "a sexy mom in lingerie"])
def test_1_acceptable_prompt_is_accepted(app_client, queue, prompt):
    response = app_client.post("/media", json=video([frame()], source="generation", prompt=prompt),
                               headers=as_user("member_v", "ws_verified"))
    assert response.status_code == 202


def test_1_generated_media_without_a_prompt_is_refused(app_client, queue):
    response = app_client.post("/media", json=video([frame()], source="generation"),
                               headers=as_user("member_v", "ws_verified"))
    assert response.status_code == 422 and response.json()["reasons"] == ["prompt_missing"]
    assert queue.items == []
