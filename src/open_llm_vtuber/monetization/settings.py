"""Monetization settings, read from environment variables.

Secrets (JWT, Stripe, webhook secrets) live in the environment / `.env`, never in
conf.yaml, so the config file can be shared without leaking keys.
"""

from __future__ import annotations

import os
from typing import Optional

from pydantic import BaseModel, Field, model_validator


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


class MonetizationSettings(BaseModel):
    enabled: bool = False
    db_path: str = "data/monetization.sqlite3"
    public_base_url: str = "http://localhost:12393"

    jwt_secret: str = ""
    jwt_ttl_hours: int = Field(24 * 7, ge=1)
    require_ws_auth: bool = True

    stripe_secret_key: str = ""
    stripe_webhook_secret: str = ""
    stripe_price_pro: str = ""
    stripe_price_vip: str = ""

    twitch_eventsub_secret: str = ""
    stream_webhook_secret: str = ""
    stream_owner_email: str = ""
    stream_queue_size: int = Field(200, ge=1)

    http_rate_per_min: int = Field(60, ge=1)
    ws_messages_per_min: int = Field(30, ge=1)
    trust_proxy_headers: bool = False

    @model_validator(mode="after")
    def _check_required(self) -> "MonetizationSettings":
        if self.enabled and len(self.jwt_secret) < 32:
            raise ValueError("JWT_SECRET must be set to at least 32 characters")
        return self

    @property
    def stripe_enabled(self) -> bool:
        return bool(
            self.stripe_secret_key
            and self.stripe_webhook_secret
            and self.stripe_price_pro
            and self.stripe_price_vip
        )

    @classmethod
    def from_env(cls) -> "MonetizationSettings":
        return cls(
            enabled=_env_bool("MONETIZATION_ENABLED"),
            db_path=_env("MONETIZATION_DB_PATH", "data/monetization.sqlite3"),
            public_base_url=_env("PUBLIC_BASE_URL", "http://localhost:12393").rstrip(
                "/"
            ),
            jwt_secret=_env("JWT_SECRET"),
            jwt_ttl_hours=int(_env("JWT_TTL_HOURS", "168")),
            require_ws_auth=_env_bool("REQUIRE_WS_AUTH", True),
            stripe_secret_key=_env("STRIPE_SECRET_KEY"),
            stripe_webhook_secret=_env("STRIPE_WEBHOOK_SECRET"),
            stripe_price_pro=_env("STRIPE_PRICE_PRO"),
            stripe_price_vip=_env("STRIPE_PRICE_VIP"),
            twitch_eventsub_secret=_env("TWITCH_EVENTSUB_SECRET"),
            stream_webhook_secret=_env("STREAM_WEBHOOK_SECRET"),
            stream_owner_email=_env("STREAM_OWNER_EMAIL").lower(),
            stream_queue_size=int(_env("STREAM_QUEUE_SIZE", "200")),
            http_rate_per_min=int(_env("HTTP_RATE_PER_MIN", "60")),
            ws_messages_per_min=int(_env("WS_MESSAGES_PER_MIN", "30")),
            trust_proxy_headers=_env_bool("TRUST_PROXY_HEADERS"),
        )


_settings: Optional[MonetizationSettings] = None


def get_settings() -> MonetizationSettings:
    global _settings
    if _settings is None:
        _settings = MonetizationSettings.from_env()
    return _settings
