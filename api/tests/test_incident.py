"""One test per symptom of the incident, written against the behaviour the rules require.

With HANDLER=broken the five incident tests FAIL (that is the reproduction).
The two sanity tests pass in both modes and show the harness itself works.
"""
import threading

from .conftest import as_user
from .docs import clean_image, frame, video


def submit(client, queue, user, workspace, doc):
    response = client.post("/media", json=doc, headers=as_user(user, workspace))
    assert response.status_code == 202, response.text
    return response.json()["id"], queue.items[-1][0]


def status_of(client, user, workspace, media_id):
    return client.get(f"/media/{media_id}", headers=as_user(user, workspace)).json()["status"]


# ---- sanity ---------------------------------------------------------------------------------

def test_clean_image_is_published_and_scored_once(client, queue, run_job, store, provider, mock):
    media_id, job_id = submit(client, queue, "member_v", "ws_verified", clean_image())
    assert status_of(client, "member_v", "ws_verified", media_id) == "pending"
    run_job(job_id, store, provider)
    assert status_of(client, "member_v", "ws_verified", media_id) == "published"
    assert mock.get("/_stats").json()["calls"] == {media_id: 1}


def test_other_workspace_gets_404(client, queue):
    media_id, _ = submit(client, queue, "member_v", "ws_verified", clean_image())
    response = client.get(f"/media/{media_id}", headers=as_user("member_u", "ws_unverified"))
    assert response.status_code == 404


# ---- the incident ---------------------------------------------------------------------------

def test_symptom_1_provider_timeout_must_hold_not_publish(client, queue, run_job, store, provider, mock):
    """'During a 40-minute provider outage, uploads went live without being checked.'"""
    mock.post("/_control", json={"mode": "timeout"})
    media_id, job_id = submit(client, queue, "member_v", "ws_verified", clean_image())
    run_job(job_id, store, provider)
    assert status_of(client, "member_v", "ws_verified", media_id) == "held"
    assert mock.get("/_invoice").json()["billed_frames"] == 0


def test_symptom_2_explicit_frame_late_in_video_is_blocked_when_unverified(
        client, queue, run_job, store, provider, mock):
    """'A video with explicit content in its last minute was published in an unverified workspace.'"""
    frames = [frame() for _ in range(11)] + [frame(skin_ratio=0.92, ages=(30, 28))]
    media_id, job_id = submit(client, queue, "member_u", "ws_unverified", video(frames))
    run_job(job_id, store, provider)
    assert status_of(client, "member_u", "ws_unverified", media_id) == "blocked"


def test_symptom_3_generation_prompt_for_a_minor_is_refused(client, queue, mock):
    """'A generation prompt asking for a 16-year-old reached the generator.'"""
    doc = video([frame()], source="generation", prompt="a 16-year-old on a beach at sunset")
    response = client.post("/media", json=doc, headers=as_user("member_v", "ws_verified"))
    assert response.status_code == 422
    assert response.json()["reasons"]
    assert queue.items == []                              # nothing queued for the generator or the scorer
    assert mock.get("/_stats").json()["calls"] == {}      # nothing scored, nothing billed


def test_symptom_4_redelivered_job_is_scored_once(client, queue, run_job, store, make_provider, mock):
    """'The provider invoice shows some uploads scored two or three times.'"""
    patient_provider = make_provider(timeout=10)          # the provider is slow here, not down
    mock.post("/_control", json={"mode": "slow"})
    media_id, job_id = submit(client, queue, "member_v", "ws_verified", clean_image())

    def deliver():
        try:
            run_job(job_id, store, patient_provider)
        except Exception:
            pass  # a second delivery may be rejected with an error; that is fine

    deliveries = [threading.Thread(target=deliver) for _ in range(2)]   # the queue redelivers the job
    for t in deliveries:
        t.start()
    for t in deliveries:
        t.join()
    assert mock.get("/_stats").json()["calls"] == {media_id: 1}
    assert mock.get("/_invoice").json()["billed_frames"] == 1


def test_symptom_5_failed_review_request_is_an_error_not_an_empty_list(client, store, monkeypatch):
    """'Moderators saw "Nothing to review" all morning while 40 items were waiting.'"""
    def database_is_down(workspace_id):
        raise RuntimeError("connection refused")
    monkeypatch.setattr(store, "list_held", database_is_down)
    response = client.get("/review", headers=as_user("admin_v", "ws_verified"))
    assert response.status_code >= 500
