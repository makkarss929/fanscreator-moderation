"""Moderation provider adapters, selected by MODERATION_PROVIDER in .env.

mock -> the metered test mock on port 8001 (the reviewers swap in their own).
real -> added in a later commit.

Every failure is raised as a specific ProviderError subclass so the handler can treat them differently
(see handler_fixed.py for the retry rules):

  ProviderTimeout      no answer in time
  ProviderUnavailable  connection refused / reset
  ProviderRateLimited  429, with the provider's Retry-After if it sent one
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


class ProviderServerError(ProviderError):
    pass


class ProviderMalformed(ProviderError):
    pass


class ProviderRejected(ProviderError):
    pass


RETRYABLE = (ProviderTimeout, ProviderUnavailable, ProviderRateLimited, ProviderServerError)


def parse_scored_frames(body) -> list[dict]:
    """Validate a provider result ({"frames": [{"index", "scores": {label: 0..1}}]}) and return its frames.

    Used for both the synchronous answer and the asynchronous callback. Labels the provider did not
    return are left out, so the decision rules see them as not scored and hold the media.
    """
    if not isinstance(body, dict) or not isinstance(body.get("frames"), list):
        raise ProviderMalformed("result has no frames list")
    frames = []
    for position, item in enumerate(body["frames"]):
        if not isinstance(item, dict) or not isinstance(item.get("scores"), dict):
            raise ProviderMalformed(f"frame {position} has no scores")
        index = item.get("index", position)
        if not isinstance(index, int) or isinstance(index, bool) or index < 0:
            raise ProviderMalformed(f"frame {position} has an invalid index")
        scores = {}
        for label, value in item["scores"].items():
            if label not in LABELS:
                continue
            if isinstance(value, bool) or not isinstance(value, (int, float)) or math.isnan(value) \
                    or not 0.0 <= value <= 1.0:
                raise ProviderMalformed(f"frame {position} has an invalid {label} score")
            scores[label] = float(value)
        frames.append({"index": index, "scores": scores})
    return frames


class MockPaidProvider:
    """Client for the paid-API mock. ASSUMPTION: scoring route is POST /v1/score (not given in the brief)."""

    name = "mock"

    def __init__(self, base_url: str, timeout: float, callback_url: str):
        self.client = httpx.Client(base_url=base_url, timeout=timeout)
        self.callback_url = callback_url

    def score(self, media_id: str, frames: list) -> dict:
        """Returns {"status": "scored", "frames": [...]} or {"status": "processing"} (result comes by callback)."""
        try:
            response = self.client.post(
                "/v1/score",
                json={"media_id": media_id, "frames": frames, "callback_url": self.callback_url},
            )
        except httpx.TimeoutException as exc:
            raise ProviderTimeout(str(exc) or "timed out") from exc
        except httpx.HTTPError as exc:
            raise ProviderUnavailable(str(exc) or type(exc).__name__) from exc

        if response.status_code == 202:
            return {"status": "processing"}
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
    if settings.moderation_provider == "mock":
        return MockPaidProvider(settings.provider_url, settings.provider_timeout, settings.callback_url)
    raise NotImplementedError("MODERATION_PROVIDER=real is added in a later commit")
