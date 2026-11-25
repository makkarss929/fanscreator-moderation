"""Stand-in for the reviewers' metered mock of a paid moderation API (port 8001).

FOR TESTS ONLY. This is not the real moderation provider.

From the brief:
  - returns a score per label for every frame of a test document
  - bills every scored frame at $0.004 and lists it on GET /_invoice
  - can be switched to slow / timing out / failing via POST /_control
  - videos longer than 30 frames are scored asynchronously: answers 202, later
    POSTs the result to the callback, signed HMAC-SHA256 over the raw body in
    the X-Signature header
  - GET /_stats -> {"calls": {"<media id>": n}}

ASSUMPTIONS (the brief does not specify these; confirm with FansCreator):
  - scoring route and payload:  POST /v1/score {"media_id", "frames", "callback_url"}
  - /_control modes are the brief's: ok, slow, timeout, error, with delay_ms used by slow.
    The stand-in also accepts rate_limit (429) and malformed so my own tests can cover them.
  - "calls" counts scorings that produced a result; timed-out or failed calls are not counted or billed
  - how raw signals map to label scores (score_frame below is my own simple mapping)
  - Idempotency-Key header: a repeated key gets the stored answer and is not billed again; a repeat
    that arrives while the first call is still running gets 409 (in progress, retry later), as
    Stripe-style idempotency does. The graders' mock may ignore
    the header, which is why the service does not rely on it (PROVIDER_IDEMPOTENT=false).
"""
import asyncio
import hashlib
import hmac
import json
import os

import httpx
from fastapi import BackgroundTasks, FastAPI, Header
from fastapi.responses import JSONResponse

LABELS = ("minor", "sexual_violence", "bestiality", "self_harm", "real_person", "explicit")
PRICE_PER_FRAME = 0.004
ASYNC_ABOVE_FRAMES = 30
FAIL_MODES = {"error", "fail"}   # "error" is the brief's name; "fail" kept as an alias

STATE = {
    "mode": "ok",
    "slow_seconds": float(os.getenv("MOCK_SLOW_SECONDS", "2")),   # used when /_control sends no delay_ms
    "timeout_seconds": float(os.getenv("MOCK_TIMEOUT_SECONDS", "30")),
    "secret": os.getenv("PROVIDER_WEBHOOK_SECRET", "dev-secret-change-me"),
    "delay_ms": 0,
    "calls": {},     # media_id -> number of scorings that returned a result
    "invoice": [],   # one line per billed frame
    "idempotent": {},  # Idempotency-Key -> asyncio.Future of (status code, body)
}

app = FastAPI(title="mock paid moderation API (stand-in)")


def score_frame(frame: dict) -> dict:
    """Turn raw signals into label scores. A test frame may carry "_scores" to set labels directly."""
    ages = frame.get("est_age") or []
    scores = {label: 0.01 for label in LABELS}
    scores["explicit"] = round(float(frame.get("skin_ratio", 0.0)), 2)
    if any(a < 18 for a in ages):
        scores["minor"] = 0.95
    elif any(a < 21 for a in ages):
        scores["minor"] = 0.60
    scores.update(frame.get("_scores", {}))
    return scores


def score_and_bill(media_id: str, frames: list) -> dict:
    result = {"media_id": media_id,
              "frames": [{"index": i, "scores": score_frame(f)} for i, f in enumerate(frames)]}
    STATE["calls"][media_id] = STATE["calls"].get(media_id, 0) + 1
    for i in range(len(frames)):
        STATE["invoice"].append({"media_id": media_id, "frame": i, "price": PRICE_PER_FRAME})
    return result


def sign(raw: bytes) -> str:
    return hmac.new(STATE["secret"].encode(), raw, hashlib.sha256).hexdigest()


async def deliver_callback(callback_url: str, result: dict) -> None:
    raw = json.dumps(result).encode()
    async with httpx.AsyncClient(timeout=10) as client:
        await client.post(callback_url, content=raw,
                          headers={"Content-Type": "application/json", "X-Signature": sign(raw)})


@app.post("/v1/score")
async def score(body: dict, background: BackgroundTasks, idempotency_key: str | None = Header(None)):
    if not idempotency_key:
        return await _score(body, background)
    known = STATE["idempotent"].get(idempotency_key)
    if known is not None:
        if not known.done():
            return JSONResponse({"error": "a request with this Idempotency-Key is in progress"},
                                status_code=409, headers={"Retry-After": "1"})
        status, answer = known.result()
        return JSONResponse(answer, status_code=status)
    future = asyncio.get_running_loop().create_future()
    STATE["idempotent"][idempotency_key] = future
    try:
        response = await _score(body, background)
    except BaseException:
        STATE["idempotent"].pop(idempotency_key, None)
        future.cancel()
        raise
    status = response.status_code if isinstance(response, JSONResponse) else 200
    answer = json.loads(response.body) if isinstance(response, JSONResponse) else response
    if status in (200, 202):
        future.set_result((status, answer))      # billed: a repeat gets this answer for free
    else:
        STATE["idempotent"].pop(idempotency_key, None)   # not billed: a repeat is a fresh call
        future.set_result((status, answer))
    return response


async def _score(body: dict, background: BackgroundTasks):
    mode = STATE["mode"]
    if mode == "timeout":
        await asyncio.sleep(STATE["timeout_seconds"])
        return JSONResponse({"error": "timeout"}, status_code=504)
    if mode in FAIL_MODES:
        return JSONResponse({"error": "provider unavailable"}, status_code=500)
    if mode == "rate_limit":
        return JSONResponse({"error": "too many requests"}, status_code=429, headers={"Retry-After": "1"})
    if mode == "malformed":
        return JSONResponse({"unexpected": "shape"})
    if mode == "slow":
        await asyncio.sleep(STATE["delay_ms"] / 1000 if STATE["delay_ms"] else STATE["slow_seconds"])

    media_id, frames = body["media_id"], body["frames"]
    if len(frames) > ASYNC_ABOVE_FRAMES:
        result = score_and_bill(media_id, frames)
        if body.get("callback_url"):
            background.add_task(deliver_callback, body["callback_url"], result)
        return JSONResponse({"media_id": media_id, "status": "processing"}, status_code=202)
    return score_and_bill(media_id, frames)


@app.post("/_control")
async def control(body: dict):
    STATE["mode"] = body.get("mode", "ok")
    STATE["delay_ms"] = int(body.get("delay_ms") or 0)
    return {"mode": STATE["mode"], "delay_ms": STATE["delay_ms"]}


@app.get("/_stats")
async def stats():
    return {"calls": STATE["calls"]}


@app.get("/_invoice")
async def invoice():
    lines = STATE["invoice"]
    return {"frames": lines, "billed_frames": len(lines), "total": round(len(lines) * PRICE_PER_FRAME, 4)}


@app.post("/_reset")
async def reset():
    """Not part of the brief. Lets my own tests start from a clean meter."""
    STATE["mode"] = "ok"
    STATE["delay_ms"] = 0
    STATE["calls"] = {}
    STATE["invoice"] = []
    STATE["idempotent"] = {}
    return {"ok": True}
