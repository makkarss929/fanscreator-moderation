import os
from dataclasses import dataclass


@dataclass
class Settings:
    database_url: str = "postgresql://moderation:moderation@db:5432/moderation"
    redis_url: str = "redis://redis:6379/0"
    moderation_provider: str = "mock"      # mock | real (real is added in a later commit)
    provider_url: str = "http://mock:8001"
    provider_timeout: float = 5.0
    callback_url: str = "http://api:8000/provider/callback"
    webhook_secret: str = "dev-secret-change-me"
    handler: str = "broken"                # broken (reproduces the incident) | fixed

    # Fixed handler: job leases
    lease_seconds: float = 60.0            # a running job whose lease expired may be claimed again

    @classmethod
    def from_env(cls) -> "Settings":
        e = os.getenv
        return cls(
            database_url=e("DATABASE_URL", cls.database_url),
            redis_url=e("REDIS_URL", cls.redis_url),
            moderation_provider=e("MODERATION_PROVIDER", cls.moderation_provider),
            provider_url=e("PROVIDER_URL", cls.provider_url),
            provider_timeout=float(e("PROVIDER_TIMEOUT_SECONDS", cls.provider_timeout)),
            callback_url=e("PROVIDER_CALLBACK_URL", cls.callback_url),
            webhook_secret=e("PROVIDER_WEBHOOK_SECRET", cls.webhook_secret),
            handler=e("HANDLER", cls.handler),
            lease_seconds=float(e("JOB_LEASE_SECONDS", cls.lease_seconds)),
        )
