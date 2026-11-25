"""Moderation provider adapters, selected by MODERATION_PROVIDER in .env.

mock -> the metered test mock on port 8001 (the reviewers swap in their own).
real -> added in a later commit.
"""
import httpx


class ProviderError(Exception):
    """The provider did not give a usable answer."""


class ProviderTimeout(ProviderError):
    pass


class MockPaidProvider:
    """Client for the paid-API mock. ASSUMPTION: scoring route is POST /v1/score (not given in the brief)."""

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
            raise ProviderTimeout(str(exc)) from exc
        except httpx.HTTPError as exc:
            raise ProviderError(str(exc)) from exc
        if response.status_code == 202:
            return {"status": "processing"}
        if response.status_code != 200:
            raise ProviderError(f"provider answered {response.status_code}")
        body = response.json()
        if "frames" not in body:
            raise ProviderError("malformed provider response")
        return {"status": "scored", "frames": body["frames"]}


def build_provider(settings):
    if settings.moderation_provider == "mock":
        return MockPaidProvider(settings.provider_url, settings.provider_timeout, settings.callback_url)
    raise NotImplementedError("MODERATION_PROVIDER=real is added in a later commit")
