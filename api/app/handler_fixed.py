"""The fixed screening handler (HANDLER=fixed). Each step maps to a rule in the brief or a symptom:

  claim        one runner per job; a redelivery while the first attempt runs is skipped (rule 8, symptom 4)
  reuse        a provider result already saved is decided from, never paid for again    (rule 8)
  every frame  every frame is checked, not just the first 8 (rule 9, symptom 2): clear frames are
               decided locally, and only the frames that need it go to the paid API (screening.py)
  retries      timeouts, 429s, 5xx, connection errors and malformed answers are retried
               up to max_attempts calls, with backoff; a 429's Retry-After is respected
  fail closed  no decision after the last attempt means held, never published          (rule 5, symptom 1)
  breaker      while the provider is known to be down (breaker.py), a job that needs it is held at
               once instead of retrying, so a burst cannot clog the queue during an outage
  save first   the provider result is stored before deciding, so a crash after scoring
               loses nothing: the redelivered job decides from the stored result
  lost result  "call started" is recorded before the first paid call. A redelivered job that finds
               it set but no stored result crashed mid-call; that call may have been billed, so the
               media is held (provider_result_lost) rather than paid for again, unless the provider
               honours the Idempotency-Key (PROVIDER_IDEMPOTENT=true), in which case it is re-sent
  async        a 202 waits for the signed callback, which applies the scores once      (rules 7, 8)

The prompt check (rule 4, symptom 3) and the review-queue error (symptom 5) are in main.py.
"""
import time
from dataclasses import dataclass

from . import faults, realmedia, vision
from .log import event
from .provider import (ProviderInProgress, ProviderMalformed, ProviderRateLimited, ProviderRejected,
                       ProviderServerError, ProviderTimeout, ProviderUnavailable)
from .rules import decide
from .screening import frame_scores, plan


@dataclass(frozen=True)
class Policy:
    max_attempts: int = 3
    retry_backoff: float = 0.5
    max_backoff: float = 5.0
    lease_seconds: float = 60.0
    media_dir: str = "/data/media"
    provider_idempotent: bool = False

    @classmethod
    def from_settings(cls, settings) -> "Policy":
        return cls(settings.max_attempts, settings.retry_backoff, settings.max_backoff, settings.lease_seconds,
                   settings.media_dir, settings.provider_idempotent)


RETRY_KINDS = {ProviderInProgress: "in_progress", ProviderTimeout: "timeout", ProviderUnavailable: "unreachable", ProviderRateLimited: "rate_limited",
               ProviderServerError: "server_error", ProviderMalformed: "malformed"}


OUTAGE_KINDS = {"timeout", "unreachable", "server_error"}     # what the circuit breaker counts


def run_job(job_id: str, store, provider, policy: Policy = Policy(), breaker=None) -> str:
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

    if realmedia.needs_preparing(media["doc"]):
        # an uploaded file: decode at 1 fps and compute the frame signals, then screen it like any document
        try:
            doc = realmedia.prepare(media, policy.media_dir)
        except (vision.UnreadableMedia, OSError) as exc:
            event("file_unreadable", error=str(exc), **ctx)
            return _hold_and_fail(store, job_id, media, ["file_unreadable"], ctx)
        store.update_media_doc(media["id"], doc)
        media = {**media, "doc": doc}
        event("file_prepared", frames=len(doc["frames"]), faces=sum(f["face_count"] for f in doc["frames"]),
              max_nsfw=max(f["nsfw"] for f in doc["frames"]), **ctx)

    saved = store.get_scores(media["id"])
    if saved is not None:
        event("provider_result_reused", **ctx)
        apply_scores(media, saved, store, ctx)
        store.finish_job(job_id, "done")
        return "done"

    frames = media["doc"]["frames"]
    screening = plan(frames)
    event("screening_plan", **screening.summary(), **ctx)
    if not screening.send:
        apply_scores(media, [], store, ctx)      # every frame decided locally: no paid call
        store.finish_job(job_id, "done")
        return "done"

    if claim.get("provider_called") and not policy.provider_idempotent:
        # an earlier attempt called the provider and died before saving the answer: paying again could
        # bill twice (rule 8), and publishing unchecked is never an option (rule 5), so a human decides
        event("provider_result_lost", why="earlier attempt crashed after calling the provider", **ctx)
        return _hold_and_fail(store, job_id, media, ["provider_result_lost"], ctx)

    circuit = breaker.allow() if breaker is not None else "closed"
    if circuit == "open":
        event("provider_skipped", why="circuit open", **ctx)
        return _hold_and_fail(store, job_id, media, ["provider_unavailable:circuit_open"], ctx)
    attempts = 1 if circuit == "probe" else policy.max_attempts

    to_send = [frames[i] for i in screening.send]
    store.mark_provider_called(job_id)
    result = None
    for call in range(1, attempts + 1):
        try:
            result = provider.score(media["id"], to_send)
            faults.maybe_crash("after_score", **ctx)   # test only: the crash between scoring and saving
            break
        except ProviderRejected as exc:
            event("provider_failed", kind="rejected", error=str(exc), call=call, retry=False, **ctx)
            if breaker is not None and circuit == "probe":
                breaker.end_probe()
            return _hold_and_fail(store, job_id, media, ["provider_rejected"], ctx)
        except tuple(RETRY_KINDS) as exc:
            kind = RETRY_KINDS[type(exc)]
            opened = breaker is not None and kind in OUTAGE_KINDS and breaker.failure(probing=circuit == "probe")
            if breaker is not None and circuit == "probe" and not opened:
                breaker.end_probe()
            last = call == attempts or opened
            event("provider_failed", kind=kind, error=str(exc), call=call, retry=not last,
                  circuit="open" if opened else circuit, **ctx)
            if last:
                return _hold_and_fail(store, job_id, media, [f"provider_unavailable:{kind}"], ctx)
            time.sleep(_backoff(policy, call, exc))
    if breaker is not None:
        breaker.success()

    if result["status"] == "processing":
        # the provider may post the callback before this line runs; then the job is already done
        if store.await_callback(job_id):
            event("awaiting_callback", frames=len(to_send), **ctx)
        return "callback"

    if store.save_scores(media["id"], result["frames"]):
        event("provider_scored", frames=len(result["frames"]), **ctx)
    apply_scores(media, store.get_scores(media["id"]), store, ctx)
    store.finish_job(job_id, "done")
    return "done"


def apply_scores(media: dict, scored_frames: list[dict], store, ctx: dict) -> str | None:
    """Decide from the local plan plus the provider's frames, whose indexes are positions in the list
    that was sent. A sent frame the provider did not return counts as not scored."""
    screening = plan(media["doc"]["frames"])
    paid = {screening.send[f["index"]]: f["scores"] for f in scored_frames if 0 <= f["index"] < len(screening.send)}
    status, reasons = decide(frame_scores(screening, paid), store.workspace_verified(media["workspace_id"]))
    missing = len(screening.send) - len(paid)
    if missing:
        reasons = reasons + [f"frames_not_scored:{missing}"]
    if store.decide_media(media["id"], status, reasons):
        event("media_decided", status=status, reasons=reasons[:10], **ctx)
        return status
    event("decision_not_applied", why="media no longer pending", wanted=status, **ctx)
    return None


def apply_callback(payload, store, parse) -> tuple[int, dict]:
    """Apply a verified provider callback. Returns (http status, body). Safe to receive more than once:
    the first result saved for a media item wins and later ones are ignored."""
    media_id = payload.get("media_id") if isinstance(payload, dict) else None
    media = store.get_media(media_id) if isinstance(media_id, str) else None
    if media is None:
        event("callback_ignored", why="unknown media", media=media_id)
        return 200, {"ok": True, "applied": False}
    job = store.job_for_media(media_id)
    ctx = {"workspace": media["workspace_id"], "media": media_id, "job": job and job["id"], "attempt": "callback"}
    try:
        frames = parse(payload)
    except ProviderMalformed as exc:
        event("callback_malformed", error=str(exc), **ctx)
        return 422, {"error": "malformed result"}
    if not store.save_scores(media_id, frames):
        event("callback_duplicate", **ctx)
        return 200, {"ok": True, "applied": False}
    event("provider_scored", frames=len(frames), via="callback", **ctx)
    apply_scores(media, frames, store, ctx)
    if job:
        store.finish_job(job["id"], "done")
    return 200, {"ok": True, "applied": True}


def _hold_and_fail(store, job_id, media, reasons, ctx) -> str:
    if store.decide_media(media["id"], "held", reasons):
        event("media_held", reasons=reasons, **ctx)
    store.finish_job(job_id, "failed")
    return "held"


def _backoff(policy: Policy, call: int, exc: Exception) -> float:
    if isinstance(exc, ProviderRateLimited) and exc.retry_after is not None:
        return min(exc.retry_after, policy.max_backoff)
    return min(policy.retry_backoff * 2 ** (call - 1), policy.max_backoff)
