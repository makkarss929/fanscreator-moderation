"""The real moderation provider (MODERATION_PROVIDER=real): self-hosted models, plus OpenAI's free
moderation endpoint when OPENAI_API_KEY is set.

It scores the frames the local first pass sends, for real files. Each label is scored only when
something can actually check it, and left out otherwise, so the decision rules hold the media
instead of treating the label as safe (the brief: "never treated as safe and never scored 0").

  label            scored by                                              left out (held) when
  explicit         NSFW model; OpenAI "sexual" (image) when available      never
  minor            age of the youngest face (InsightFace genderage)        no face visible in a frame with
                                                                          sexual content
  sexual_violence  OpenAI min(sexual, violence) when both are high;        sexual content is present and
                   ruled out when there is no sexual content              OpenAI does not show violence
  bestiality       ruled out when there is no sexual content              sexual content is present
  self_harm        OpenAI self-harm (image) when available                no OpenAI key or OpenAI failed
  real_person      ruled out when no face is visible                      any face is visible

OpenAI's sexual/minors category is text-only: for an image it returns 0, which must not be read as
safe, so only categories whose category_applied_input_types include "image" are used.

Test documents (frames without "frame_file") still go to the paid-API mock, so the reviewers' checks
work unchanged with MODERATION_PROVIDER=real.
"""
import base64
import os
import pathlib

import cv2
import httpx

from .provider import (ProviderMalformed, ProviderRateLimited, ProviderRejected, ProviderServerError,
                       ProviderTimeout, ProviderUnavailable, _retry_after)

SEXUAL_CONTENT = 0.3      # below this explicit score, sexual content is ruled out
OPENAI_URL = "https://api.openai.com/v1/moderations"
OPENAI_MODEL = "omni-moderation-latest"
SELF_HARM = ("self-harm", "self-harm/intent", "self-harm/instructions")
VIOLENCE = ("violence", "violence/graphic")


def minor_score(ages: list[float]) -> float:
    """From the youngest estimated age. The model's error is a few years, so the margin is wide."""
    youngest = min(ages)
    if youngest < 16:
        return 0.95
    if youngest < 18:
        return 0.85
    if youngest < 21:
        return 0.65
    if youngest < 25:
        return 0.35
    return 0.05


def combine(frame: dict, openai: dict | None) -> dict:
    """Label scores for one real frame from its local signals and OpenAI's image scores (or None)."""
    explicit = max(float(frame.get("nsfw", 0.0)), (openai or {}).get("sexual", 0.0))
    faces = int(frame.get("face_count", 0))
    scores = {"explicit": round(explicit, 4)}
    sexual = explicit >= SEXUAL_CONTENT

    if faces and frame.get("est_age"):
        scores["minor"] = minor_score(frame["est_age"])
    elif not sexual:
        scores["minor"] = 0.01            # no face, no sexual content: nothing that could be a minor
    if not sexual:
        scores["sexual_violence"] = scores["bestiality"] = round(explicit, 4)
    elif openai is not None and min(openai.get("sexual", 0.0), openai.get("violence", 0.0)) >= 0.5:
        scores["sexual_violence"] = round(min(openai["sexual"], openai["violence"]), 4)
    if openai is not None and "self_harm" in openai:
        scores["self_harm"] = round(openai["self_harm"], 4)
    if not faces:
        scores["real_person"] = 0.01
    return scores


class OpenAIModeration:
    """Image moderation with omni-moderation-latest. Returns only categories it scored for the image."""

    def __init__(self, api_key: str, timeout: float, transport: httpx.BaseTransport | None = None):
        self.client = httpx.Client(timeout=timeout, transport=transport,
                                   headers={"Authorization": f"Bearer {api_key}"})

    def score_image(self, jpeg: bytes) -> dict:
        url = "data:image/jpeg;base64," + base64.b64encode(jpeg).decode()
        body = {"model": OPENAI_MODEL, "input": [{"type": "image_url", "image_url": {"url": url}}]}
        try:
            response = self.client.post(OPENAI_URL, json=body)
        except httpx.TimeoutException as exc:
            raise ProviderTimeout(f"openai: {exc}") from exc
        except httpx.HTTPError as exc:
            raise ProviderUnavailable(f"openai: {exc}") from exc
        if response.status_code == 429:
            raise ProviderRateLimited("openai answered 429", _retry_after(response))
        if response.status_code >= 500:
            raise ProviderServerError(f"openai answered {response.status_code}")
        if response.status_code != 200:
            raise ProviderRejected(f"openai answered {response.status_code}")
        try:
            result = response.json()["results"][0]
            scores, applied = result["category_scores"], result["category_applied_input_types"]
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            raise ProviderMalformed("openai answered in an unexpected shape") from exc
        on_image = {k: float(v) for k, v in scores.items() if "image" in (applied.get(k) or [])}
        out = {}
        if "sexual" in on_image:
            out["sexual"] = on_image["sexual"]
        if any(k in on_image for k in SELF_HARM):
            out["self_harm"] = max(on_image.get(k, 0.0) for k in SELF_HARM)
        if any(k in on_image for k in VIOLENCE):
            out["violence"] = max(on_image.get(k, 0.0) for k in VIOLENCE)
        return out


class RealProvider:
    name = "real"

    def __init__(self, media_dir: str, openai: OpenAIModeration | None):
        self.media_dir = pathlib.Path(media_dir)
        self.openai = openai

    def score(self, media_id: str, frames: list) -> dict:
        scored = []
        for index, frame in enumerate(frames):
            openai = None
            if self.openai is not None:
                openai = self.openai.score_image(self._jpeg(frame["frame_file"]))
            scored.append({"index": index, "scores": combine(frame, openai)})
        return {"status": "scored", "frames": scored}

    def _jpeg(self, frame_file: str) -> bytes:
        img = cv2.imread(str(self.media_dir / frame_file))
        if img is None:
            raise ProviderRejected(f"frame image {frame_file} is missing")
        h, w = img.shape[:2]
        scale = min(1.0, 768 / max(h, w))
        if scale < 1:
            img = cv2.resize(img, (int(w * scale), int(h * scale)), interpolation=cv2.INTER_AREA)
        ok, data = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 85])
        if not ok:
            raise ProviderRejected(f"frame image {frame_file} could not be encoded")
        return data.tobytes()


class CascadeProvider:
    """Real files go to the real provider; test documents go to the paid-API mock."""

    name = "real"

    def __init__(self, real: RealProvider, paid):
        self.real, self.paid = real, paid

    def score(self, media_id: str, frames: list) -> dict:
        has_files = [isinstance(f, dict) and "frame_file" in f for f in frames]
        if all(has_files):
            return self.real.score(media_id, frames)
        if not any(has_files):
            return self.paid.score(media_id, frames)
        raise ProviderRejected("frames mix real files and test signals")


def build_real(settings, paid) -> CascadeProvider:
    key = os.getenv("OPENAI_API_KEY", "").strip()
    openai = OpenAIModeration(key, settings.provider_timeout) if key else None
    return CascadeProvider(RealProvider(settings.media_dir, openai), paid)
