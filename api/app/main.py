import hashlib
import hmac
import json

from fastapi import Body, Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse

from .config import Settings
from .log import event
from .prompts import check_prompt


def create_app(store, provider, queue, settings: Settings) -> FastAPI:
    app = FastAPI(title="content moderation")
    app.state.store, app.state.provider, app.state.queue, app.state.settings = store, provider, queue, settings
    fixed = settings.handler == "fixed"

    def caller(x_user_id: str = Header(...), x_workspace_id: str = Header(...)) -> dict:
        user = store.get_user(x_user_id)
        if not user or user["workspace_id"] != x_workspace_id:
            raise HTTPException(403, "unknown user or workspace")
        return user

    def admin(user: dict = Depends(caller)) -> dict:
        if user["role"] != "admin":
            raise HTTPException(403, "admins only")
        return user

    def own_media(media_id: str, user: dict) -> dict:
        media = store.get_media(media_id)
        if not media or media["workspace_id"] != user["workspace_id"]:
            raise HTTPException(404, "not found")   # same answer for "missing" and "someone else's"
        return media

    def public(media: dict) -> dict:
        return {"id": media["id"], "status": media["status"], "reasons": media["reasons"]}

    @app.post("/media")
    def create_media(doc: dict = Body(...), user: dict = Depends(caller)):
        if doc.get("type") not in ("image", "video") or not doc.get("frames"):
            return JSONResponse({"reasons": ["invalid_document"]}, status_code=422)
        if fixed:
            # Rule 4: refuse before anything is stored, queued, generated or scored
            prompt = doc.get("prompt")
            if doc.get("source") == "generation" and not (isinstance(prompt, str) and prompt.strip()):
                event("prompt_refused", workspace=user["workspace_id"], user=user["id"], reasons=["prompt_missing"])
                return JSONResponse({"reasons": ["prompt_missing"]}, status_code=422)
            if isinstance(prompt, str):
                reasons = check_prompt(prompt)
                if reasons:
                    event("prompt_refused", workspace=user["workspace_id"], user=user["id"], reasons=reasons)
                    return JSONResponse({"reasons": reasons}, status_code=422)
        # BUG 3 (broken handler): without the check above, a prompt is stored and queued unchecked
        media = store.create_media(user["workspace_id"], doc)
        job_id = store.create_job(media["id"])
        queue.enqueue(job_id, user["workspace_id"])
        event("media_accepted", workspace=user["workspace_id"], media=media["id"], job=job_id)
        return JSONResponse({"id": media["id"], "status": "pending"}, status_code=202)

    @app.get("/media/{media_id}")
    def get_media(media_id: str, user: dict = Depends(caller)):
        return public(own_media(media_id, user))

    @app.get("/review")
    def review_queue(user: dict = Depends(admin)):
        try:
            return [public(m) for m in store.list_held(user["workspace_id"])]
        except Exception as exc:
            event("review_queue_failed", workspace=user["workspace_id"], error=str(exc))
            if fixed:
                # a failure must never look like "nothing to review"
                return JSONResponse({"error": "review queue unavailable, try again"}, status_code=503)
            return []   # BUG 5 (broken handler): a failure looks exactly like an empty queue

    def review_decision(media_id: str, user: dict, status: str, note: str):
        media = own_media(media_id, user)
        if media["status"] != "held":
            raise HTTPException(409, "media is not held")
        store.set_media_status(media_id, status, media["reasons"] + [f"{note}:{user['id']}"])
        event("review_decision", workspace=user["workspace_id"], media=media_id, status=status, by=user["id"])
        return {"id": media_id, "status": status}

    @app.post("/review/{media_id}/approve")
    def approve(media_id: str, user: dict = Depends(admin)):
        return review_decision(media_id, user, "published", "approved_by")

    @app.post("/review/{media_id}/reject")
    def reject(media_id: str, user: dict = Depends(admin)):
        return review_decision(media_id, user, "blocked", "rejected_by")

    @app.post("/provider/callback")
    async def provider_callback(request: Request, x_signature: str = Header(default="")):
        raw = await request.body()
        expected = hmac.new(settings.webhook_secret.encode(), raw, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected, x_signature):
            event("callback_rejected", why="invalid signature")
            raise HTTPException(401, "invalid signature")
        if not fixed:
            return {"ok": True}   # the broken handler never sends more than 8 frames, so never gets one
        from .handler_fixed import apply_callback
        from .provider import parse_scored_frames
        try:
            payload = json.loads(raw)
        except ValueError:
            return JSONResponse({"error": "invalid JSON"}, status_code=422)
        status_code, body = apply_callback(payload, store, parse_scored_frames)
        return JSONResponse(body, status_code=status_code)

    return app


def create_app_from_env() -> FastAPI:
    from .provider import build_provider
    from .store import PgStore
    from .taskqueue import RedisQueue

    settings = Settings.from_env()
    store = PgStore(settings.database_url)
    store.init_schema()
    return create_app(store, build_provider(settings), RedisQueue(settings.redis_url), settings)
