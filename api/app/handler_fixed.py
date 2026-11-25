"""The fixed screening handler (HANDLER=fixed). Each step maps to a rule in the brief or a symptom:

  claim        one runner per job; a redelivery while the first attempt runs is skipped (rule 8, symptom 4)
  reuse        a provider result already saved is decided from, never paid for again    (rule 8)
  every frame  all frames go to the provider, not just the first 8                      (rule 9, symptom 2)
  fail closed  no usable answer from the provider means held, never published    (rule 5, symptom 1)
  save first   the provider result is stored before deciding, so a crash after scoring
               loses nothing: the redelivered job decides from the stored result

The prompt check (rule 4, symptom 3) is in main.py.
"""
from dataclasses import dataclass

from .log import event
from .provider import ProviderError
from .rules import decide


@dataclass(frozen=True)
class Policy:
    lease_seconds: float = 60.0

    @classmethod
    def from_settings(cls, settings) -> "Policy":
        return cls(lease_seconds=settings.lease_seconds)


def run_job(job_id: str, store, provider, policy: Policy = Policy()) -> str:
    """Screen one job. Returns the outcome: done, duplicate, skipped, callback or held."""
    claim = store.claim_job(job_id, policy.lease_seconds)
    if claim is None:
        event("job_skipped", job=job_id, why="already claimed or finished")
        return "duplicate"

    job = store.get_job(job_id)
    media = store.get_media(job["media_id"])
    ctx = {"workspace": media["workspace_id"], "media": media["id"], "job": job_id, "attempt": claim["attempt"]}
    event("job_started", after_crash=claim["crashed"], **ctx)

    if media["status"] != "pending":
        store.finish_job(job_id, "done")
        event("job_skipped", why=f"media already {media['status']}", **ctx)
        return "skipped"

    saved = store.get_scores(media["id"])
    if saved is not None:
        event("provider_result_reused", **ctx)
        apply_scores(media, saved, store, ctx)
        store.finish_job(job_id, "done")
        return "done"

    frames = media["doc"]["frames"]
    try:
        result = provider.score(media["id"], frames)
    except ProviderError as exc:
        event("provider_failed", error=str(exc), **ctx)
        return _hold_and_fail(store, job_id, media, ["provider_unavailable"], ctx)

    if result["status"] == "processing":
        event("awaiting_callback", frames=len(frames), **ctx)
        return "callback"

    if store.save_scores(media["id"], result["frames"]):
        event("provider_scored", frames=len(result["frames"]), **ctx)
    apply_scores(media, store.get_scores(media["id"]), store, ctx)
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
