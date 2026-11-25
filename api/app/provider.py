"""Moderation provider adapters, selected by MODERATION_PROVIDER in .env.

mock -> the metered test mock on port 8001 (the reviewers swap in their own).
real -> self-hosted models for real files, this mock for test documents (provider_real.py).

Every failure is raised as a specific ProviderError subclass so the handler can treat them differently
(see handler_fixed.py for the retry rules):

  ProviderTimeout      no answer in time
  ProviderUnavailable  connection refused / reset
  ProviderRateLimited  429, with the provider's Retry-After if it sent one
  ProviderInProgress   409: an earlier call with the same Idempotency-Key is still running
  ProviderServerError  5xx
  ProviderMalformed    200 with an unusable body
  ProviderRejected     other 4xx: our request is wrong, so retrying cannot help
"""
import math

import httpx

LABELS = ("minor", "sexual_violence", "bestiality", "self_harm", "real_person", "explicit")


class ProviderError(Exception):
    """The provider did not give a usable answer."""


class ProviderTimeout(ProviderError):
    pass


class ProviderUnavailable(ProviderError):
    pass


class ProviderRateLimited(ProviderError):
    def __init__(self, message: str, retry_after: float | None = None):
        super().__init__(message)
        self.retry_after = retry_after


class ProviderInProgress(ProviderRateLimited):
    """409: an earlier call with the same Idempotency-Key is still running (typically one that timed
    out on our side). Retry later; the provider is up, so the circuit breaker does not count it."""


class ProviderServerError(ProviderError):
    pass


class ProviderMalformed(ProviderError):
    pass


class ProviderRejected(ProviderError):
    pass


RETRYABLE = (ProviderTimeout, ProviderUnavailable, ProviderRateLimited, ProviderServerError)


def parse_scored_frames(body) -> list[dict]:
    """Validate a provider result and return its frames as [{"index", "scores": {label: 0..1}}].

    Each frame may carry its scores nested or flat (the brief does not fix the shape):
        {"index": 0, "scores": {"minor": 0.02, "explicit": 0.91}}
        {"index": 0, "minor": 0.02, "explicit": 0.91}
    "index" defaults to the frame's position. Used for both the synchronous answer and the callback.
    Labels the provider did not return are left out, so the decision rules see them as not scored
    and hold the media. Unknown keys are ignored; a known label with a bad value is malformed.
    """
    if not isinstance(body, dict) or not isinstance(body.get("frames"), list):
        raise ProviderMalformed("result has no frames list")
    frames = []
    for position, item in enumerate(body["frames"]):
        if not isinstance(item, dict):
            raise ProviderMalformed(f"frame {position} is not an object")
        if "scores" in item:
            raw_scores = item["scores"]
            if not isinstance(raw_scores, dict):
                raise ProviderMalformed(f"frame {position} has invalid scores")
        else:
            raw_scores = {k: v for k, v in item.items() if k in LABELS}
            if not raw_scores:
                raise ProviderMalformed(f"frame {position} has no scores")
        index = item.get("index", position)
        if not isinstance(index, int) or isinstance(index, bool) or index < 0:
            raise ProviderMalformed(f"frame {position} has an invalid index")
        scores = {}
        for label, value in raw_scores.items():
            if label not in LABELS:
                continue
            if isinstance(value, bool) or not isinstance(value, (int, float)) or math.isnan(value) \
                    or not 0.0 <= value <= 1.0:
                raise ProviderMalformed(f"frame {position} has an invalid {label} score")
            scores[label] = float(value)
        frames.append({"index": index, "scores": scores})
    return frames


class MockPaidProvider:
    """Client for the paid-API mock. The brief does not give the scoring route: it defaults to
    POST /v1/score and is set by PROVIDER_SCORE_PATH, so a different mock is a config change."""

    name = "mock"

    def __init__(self, base_url: str, timeout: float, callback_url: str, score_path: str = "/v1/score",
                 transport: httpx.BaseTransport | None = None, idempotency_key: bool = True):
        self.client = httpx.Client(base_url=base_url, timeout=timeout, transport=transport)
        self.callback_url = callback_url
        self.score_path = "/" + score_path.lstrip("/")
        self.idempotency_key = idempotency_key   # part of the fix: off for HANDLER=broken (the incident)

    def score(self, media_id: str, frames: list) -> dict:
        """Returns {"status": "scored", "frames": [...]} or {"status": "processing"} (result comes by callback)."""
        try:
            # the same key on every call for this media item, including retries after a timeout: a
            # provider that honours it returns the stored result instead of billing a second time
            response = self.client.post(
                self.score_path,
                json={"media_id": media_id, "frames": frames, "callback_url": self.callback_url},
                headers={"Idempotency-Key": media_id} if self.idempotency_key else None,
            )
        except httpx.TimeoutException as exc:
            raise ProviderTimeout(str(exc) or "timed out") from exc
        except httpx.HTTPError as exc:
            raise ProviderUnavailable(str(exc) or type(exc).__name__) from exc

        if response.status_code == 202:
            return {"status": "processing"}
        if response.status_code == 409:
            raise ProviderInProgress("provider answered 409: earlier call still running", _retry_after(response))
        if response.status_code == 429:
            raise ProviderRateLimited("provider answered 429", _retry_after(response))
        if response.status_code >= 500:
            raise ProviderServerError(f"provider answered {response.status_code}")
        if response.status_code != 200:
            raise ProviderRejected(f"provider answered {response.status_code}")
        try:
            body = response.json()
        except ValueError as exc:
            raise ProviderMalformed("provider answered with invalid JSON") from exc
        return {"status": "scored", "frames": parse_scored_frames(body)}


def _retry_after(response: httpx.Response) -> float | None:
    try:
        return max(0.0, float(response.headers.get("Retry-After", "")))
    except ValueError:
        return None


def build_provider(settings):
    """MODERATION_PROVIDER=mock: everything goes to the paid-API mock. =real: real files go to the
    self-hosted models (+ OpenAI if OPENAI_API_KEY is set), test documents still go to the mock."""
    paid = MockPaidProvider(settings.provider_url, settings.provider_timeout, settings.callback_url,
                            settings.provider_score_path, idempotency_key=settings.handler == "fixed")
    if settings.moderation_provider == "mock":
        return paid
    if settings.moderation_provider == "real":
        from .provider_real import build_real
        return build_real(settings, paid)
    raise ValueError(f"unknown MODERATION_PROVIDER {settings.moderation_provider!r}: use real or mock")
