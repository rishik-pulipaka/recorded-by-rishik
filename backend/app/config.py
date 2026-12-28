from pydantic_settings import BaseSettings
from typing import List


class Settings(BaseSettings):
    DATABASE_URL: str
    CLERK_SECRET_KEY: str
    CLERK_JWKS_URL: str
    RESEND_API_KEY: str = ""
    # Sender address. resend.dev only delivers to the Resend account owner, so
    # clients get nothing until this is an address on a domain verified in Resend.
    EMAIL_FROM: str = "Recorded by Rishik <onboarding@resend.dev>"
    GOOGLE_CLIENT_ID: str = ""
    GOOGLE_CLIENT_SECRET: str = ""
    SENTRY_DSN: str = ""
    # Redis connection URL (ElastiCache in production). Empty = in-process
    # cache fallback; see app/services/cache.py.
    REDIS_URL: str = ""
    # S3 bucket for deliverable assets. Empty = S3 features disabled.
    # Credentials/region come from the standard AWS env chain.
    S3_BUCKET: str = ""
    ENVIRONMENT: str = "development"
    ALLOWED_ORIGINS: List[str] = ["http://localhost:3000"]
    # Base URL for this API (used for Google OAuth callback)
    API_BASE_URL: str = "http://localhost:8000"

    model_config = {"env_file": ".env", "env_file_encoding": "utf-8"}


settings = Settings()  # type: ignore[call-arg]


def frontend_origin() -> str:
    """Public frontend URL: first non-localhost ALLOWED_ORIGINS entry, else the first, else localhost."""
    origins = settings.ALLOWED_ORIGINS or []
    for o in origins:
        if not o.startswith("http://localhost"):
            return o.rstrip("/")
    return (origins[0] if origins else "http://localhost:3000").rstrip("/")
