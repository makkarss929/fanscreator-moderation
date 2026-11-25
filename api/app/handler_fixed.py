"""The fixed screening handler (HANDLER=fixed). Each step maps to a rule in the brief or a symptom:

  every frame  all frames go to the provider, not just the first 8                      (rule 9, symptom 2)
  fail closed  no usable answer from the provider means held, never published    (rule 5, symptom 1)

The prompt check (rule 4, symptom 3) is in main.py.
"""
from .log import event
from .provider import ProviderError
from .rules import decide


def run_job(job_id: str, store, provider) -> str:
    """Screen one job. Returns the outcome: done, skipped, callback or held."""
    job = store.get_job(job_id)
    media = store.get_media(job["media_id"])
    attempt = store.start_attempt(job_id)
    ctx = {"workspace": media["workspace_id"], "media": media["id"], "job": job_id, "attempt": attempt}
    event("job_started", **ctx)

    if media["status"] != "pending":
        store.finish_job(job_id, "done")
        event("job_skipped", why=f"media already {media['status']}", **ctx)
        return "skipped"

    frames = media["doc"]["frames"]
    try:
        result = provider.score(media["id"], frames)
    except ProviderError as exc:
        event("provider_failed", error=str(exc), **ctx)
        return _hold_and_fail(store, job_id, media, ["provider_unavailable"], ctx)

    if result["status"] == "processing":
        event("awaiting_callback", frames=len(frames), **ctx)
        return "callback"

    apply_scores(media, result["frames"], store, ctx)
    store.finish_job(job_id, "done")
    return "done"


def apply_scores(media: dict, scored_frames: list[dict], store, ctx: dict) -> str | None:
    """Decide from the provider's frames. A frame the provider did not return counts as not scored."""
    count = len(media["doc"]["frames"])
    by_index = {f["index"]: f["scores"] for f in scored_frames if 0 <= f["index"] < count}
    status, reasons = decide([by_index.get(i, {}) for i in range(count)],
                             store.workspace_verified(media["workspace_id"]))
    missing = count - len(by_index)
    if missing:
        reasons = reasons + [f"frames_not_scored:{missing}"]
    if store.decide_media(media["id"], status, reasons):
        event("media_decided", status=status, reasons=reasons[:10], **ctx)
        return status
    event("decision_not_applied", why="media no longer pending", wanted=status, **ctx)
    return None


def _hold_and_fail(store, job_id, media, reasons, ctx) -> str:
    if store.decide_media(media["id"], "held", reasons):
        event("media_held", reasons=reasons, **ctx)
    store.finish_job(job_id, "failed")
    return "held"
