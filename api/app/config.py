import os
from dataclasses import dataclass


@dataclass
class Settings:
    database_url: str = "postgresql://moderation:moderation@db:5432/moderation"
    redis_url: str = "redis://redis:6379/0"
    moderation_provider: str = "real"      # real (self-hosted models + optional OpenAI; test documents
                                           # still go to the paid-API mock) | mock (mock only)
    provider_url: str = "http://mock:8001"
    provider_score_path: str = "/v1/score"   # not given in the brief: our assumption, configurable
    provider_timeout: float = 5.0
    callback_url: str = "http://api:8000/provider/callback"
    webhook_secret: str = "dev-secret-change-me"
    media_dir: str = "/data/media"         # uploaded files and their extracted frames
    max_upload_bytes: int = 100 * 1024 * 1024
    handler: str = "fixed"                 # fixed | broken (broken reproduces the incident)

    # Fixed handler: provider retries and job leases
    max_attempts: int = 3                  # provider calls per job before the media is held
    retry_backoff: float = 0.5             # seconds, doubled after each failed call
    max_backoff: float = 5.0               # cap, also applied to a provider's Retry-After
    lease_seconds: float = 60.0            # a running job whose lease expired may be claimed again
    visibility_seconds: float = 120.0      # an unacked job is redelivered after this; keep it above the lease

    @classmethod
    def from_env(cls) -> "Settings":
        e = os.getenv
        return cls(
            database_url=e("DATABASE_URL", cls.database_url),
            redis_url=e("REDIS_URL", cls.redis_url),
            moderation_provider=e("MODERATION_PROVIDER", cls.moderation_provider),
            provider_url=e("PROVIDER_URL", cls.provider_url),
            provider_score_path=e("PROVIDER_SCORE_PATH", cls.provider_score_path),
            provider_timeout=float(e("PROVIDER_TIMEOUT_SECONDS", cls.provider_timeout)),
            callback_url=e("PROVIDER_CALLBACK_URL", cls.callback_url),
            webhook_secret=e("PROVIDER_WEBHOOK_SECRET", cls.webhook_secret),
            media_dir=e("MEDIA_DIR", cls.media_dir),
            max_upload_bytes=int(e("MAX_UPLOAD_BYTES", cls.max_upload_bytes)),
            handler=e("HANDLER", cls.handler),
            max_attempts=int(e("PROVIDER_MAX_ATTEMPTS", cls.max_attempts)),
            retry_backoff=float(e("PROVIDER_RETRY_BACKOFF_SECONDS", cls.retry_backoff)),
            max_backoff=float(e("PROVIDER_MAX_BACKOFF_SECONDS", cls.max_backoff)),
            lease_seconds=float(e("JOB_LEASE_SECONDS", cls.lease_seconds)),
            visibility_seconds=float(e("QUEUE_VISIBILITY_SECONDS", cls.visibility_seconds)),
        )
