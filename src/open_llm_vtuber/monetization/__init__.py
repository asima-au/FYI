"""Accounts, Stripe subscriptions, usage limits, stream events and rate limiting.

Everything here is off unless MONETIZATION_ENABLED=true. See .env.example.
"""

from __future__ import annotations

from typing import Optional

from fastapi import FastAPI
from loguru import logger

from .auth import AuthService, build_auth_router
from .billing import StripeBillingRouter, StripeClient
from .metering import UsageMeter
from .rate_limit import RateLimitMiddleware, TokenBucket
from .settings import MonetizationSettings, get_settings
from .store import MonetizationStore, User
from .stream_events import StreamEvent, StreamEventIngestor, reaction_prompt
from .tiers import Tier, entitlements_for


class Monetization:
    def __init__(
        self,
        settings: MonetizationSettings,
        store: Optional[MonetizationStore] = None,
        stripe: Optional[StripeClient] = None,
    ) -> None:
        self.settings = settings
        self.store = store or MonetizationStore(settings.db_path)
        self.auth = AuthService(self.store, settings)
        self.meter = UsageMeter(self.store)
        self.billing = (
            StripeBillingRouter(self.auth, self.store, settings, stripe)
            if settings.stripe_enabled
            else None
        )
        self.stream = StreamEventIngestor(
            self.store,
            twitch_secret=settings.twitch_eventsub_secret,
            relay_secret=settings.stream_webhook_secret,
            queue_size=settings.stream_queue_size,
        )

    @classmethod
    def from_env(cls) -> Optional["Monetization"]:
        settings = get_settings()
        return cls(settings) if settings.enabled else None

    def install(self, app: FastAPI) -> None:
        """Add routes and rate limiting. Call before adding CORS middleware so
        429 responses still carry CORS headers."""
        app.include_router(build_auth_router(self.auth))
        if self.billing:
            app.include_router(self.billing.router())
        else:
            logger.warning(
                "Stripe is not fully configured; /billing routes are disabled."
            )
        app.include_router(self.stream.router())
        app.add_middleware(
            RateLimitMiddleware,
            rate_per_min=self.settings.http_rate_per_min,
            jwt_secret=self.settings.jwt_secret,
            trust_proxy_headers=self.settings.trust_proxy_headers,
        )

    def is_stream_owner(self, user: Optional[User]) -> bool:
        if not self.settings.require_ws_auth:
            return True  # trusted local setup: every session is the streamer's
        return bool(
            user
            and self.settings.stream_owner_email
            and user.email == self.settings.stream_owner_email
        )


__all__ = [
    "Monetization",
    "MonetizationSettings",
    "MonetizationStore",
    "StreamEvent",
    "Tier",
    "TokenBucket",
    "User",
    "entitlements_for",
    "reaction_prompt",
]
