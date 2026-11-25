"""DELIBERATELY BROKEN. This is the screening handler as it behaved during the incident.

It exists so the incident can be reproduced and the failing tests can be shown before the fix.
The five defects from the brief (3 and 5 live in main.py, marked the same way):

  BUG 1  a provider timeout is treated as a pass
  BUG 2  only the first 8 frames of a video are scored
  BUG 3  generation prompts are never checked                      (main.py, POST /media)
  BUG 4  a redelivered job runs while the first attempt is still running
  BUG 5  a failed review-queue request is shown as an empty list   (main.py, GET /review)
"""
from .log import event
from .provider import ProviderTimeout
from .rules import decide


def run_job(job_id: str, store, provider) -> None:
    job = store.get_job(job_id)
    media = store.get_media(job["media_id"])
    # BUG 4: nothing claims the job, so a second delivery starts a second scoring run
    attempt = store.start_attempt(job_id)
    ctx = {"workspace": media["workspace_id"], "media": media["id"], "job": job_id, "attempt": attempt}
    event("job_started", **ctx)

    frames = media["doc"]["frames"][:8]          # BUG 2: the rest of the video is never looked at
    try:
        result = provider.score(media["id"], frames)
    except ProviderTimeout:
        # BUG 1: no decision was made, yet the media goes live
        store.set_media_status(media["id"], "published", ["provider_timeout"])
        store.finish_job(job_id, "done")
        event("published_unchecked", **ctx)
        return

    verified = store.workspace_verified(media["workspace_id"])
    status, reasons = decide([f["scores"] for f in result["frames"]], verified)
    store.set_media_status(media["id"], status, reasons)
    store.finish_job(job_id, "done")
    event("job_finished", status=status, **ctx)
