"""Stripe subscriptions: Checkout, Customer Portal and the webhook that sets tiers.

Uses Stripe's REST API through httpx (already a dependency) instead of the
Stripe SDK. Tiers only ever change from verified webhooks, never from the
browser's return from Checkout.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import time
from typing import Any, Dict, Optional

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, status
from loguru import logger
from pydantic import BaseModel

from .auth import AuthService
from .settings import MonetizationSettings
from .store import MonetizationStore, User
from .tiers import ACTIVE_STATUSES, Tier

STRIPE_API = "https://api.stripe.com/v1"
SIGNATURE_TOLERANCE_S = 300
SUBSCRIPTION_EVENTS = {
    "customer.subscription.created",
    "customer.subscription.updated",
    "customer.subscription.deleted",
    "customer.subscription.paused",
    "customer.subscription.resumed",
}


class SignatureError(Exception):
    pass


def verify_stripe_signature(
    payload: bytes, header: Optional[str], secret: str, now: Optional[float] = None
) -> None:
    """Check a Stripe-Signature header (t=...,v1=...). Raises SignatureError."""
    if not header:
        raise SignatureError("missing Stripe-Signature header")
    timestamp = None
    signatures = []
    for part in header.split(","):
        key, _, value = part.strip().partition("=")
        if key == "t":
            timestamp = value
        elif key == "v1":
            signatures.append(value)
    if not timestamp or not signatures:
        raise SignatureError("malformed Stripe-Signature header")
    try:
        ts = int(timestamp)
    except ValueError as e:
        raise SignatureError("bad timestamp") from e
    if abs((now if now is not None else time.time()) - ts) > SIGNATURE_TOLERANCE_S:
        raise SignatureError("timestamp outside tolerance")
    expected = hmac.new(
        secret.encode(), f"{timestamp}.".encode() + payload, hashlib.sha256
    ).hexdigest()
    if not any(hmac.compare_digest(expected, sig) for sig in signatures):
        raise SignatureError("signature mismatch")


class StripeClient:
    def __init__(
        self, secret_key: str, http: Optional[httpx.AsyncClient] = None
    ) -> None:
        self._http = http or httpx.AsyncClient(base_url=STRIPE_API, timeout=20)
        self._headers = {"Authorization": f"Bearer {secret_key}"}

    async def _post(self, path: str, data: Dict[str, str]) -> Dict[str, Any]:
        resp = await self._http.post(path, data=data, headers=self._headers)
        return self._check(resp)

    async def _get(self, path: str) -> Dict[str, Any]:
        resp = await self._http.get(path, headers=self._headers)
        return self._check(resp)

    @staticmethod
    def _check(resp: httpx.Response) -> Dict[str, Any]:
        body = resp.json()
        if resp.status_code >= 400:
            message = body.get("error", {}).get("message", "Stripe request failed")
            raise RuntimeError(f"Stripe {resp.status_code}: {message}")
        return body

    async def create_checkout_session(
        self,
        user: User,
        price_id: str,
        success_url: str,
        cancel_url: str,
    ) -> str:
        data = {
            "mode": "subscription",
            "line_items[0][price]": price_id,
            "line_items[0][quantity]": "1",
            "success_url": success_url,
            "cancel_url": cancel_url,
            "client_reference_id": user.id,
            "metadata[user_id]": user.id,
            "subscription_data[metadata][user_id]": user.id,
            "allow_promotion_codes": "true",
        }
        if user.stripe_customer_id:
            data["customer"] = user.stripe_customer_id
        else:
            data["customer_email"] = user.email
        session = await self._post("/checkout/sessions", data)
        return session["url"]

    async def create_portal_session(self, customer_id: str, return_url: str) -> str:
        session = await self._post(
            "/billing_portal/sessions",
            {"customer": customer_id, "return_url": return_url},
        )
        return session["url"]

    async def get_subscription(self, subscription_id: str) -> Dict[str, Any]:
        return await self._get(f"/subscriptions/{subscription_id}")


class CheckoutRequest(BaseModel):
    tier: Tier


class StripeBillingRouter:
    """Builds the /billing routes and applies subscription changes."""

    def __init__(
        self,
        auth: AuthService,
        store: MonetizationStore,
        settings: MonetizationSettings,
        stripe: Optional[StripeClient] = None,
    ) -> None:
        self.auth = auth
        self.store = store
        self.settings = settings
        self.stripe = stripe or StripeClient(settings.stripe_secret_key)
        self._price_to_tier = {
            settings.stripe_price_pro: Tier.PRO,
            settings.stripe_price_vip: Tier.VIP,
        }

    def tier_for_price(self, price_id: Optional[str]) -> Tier:
        return self._price_to_tier.get(price_id or "", Tier.FREE)

    # ---- webhook handling

    async def handle_event(self, event: Dict[str, Any]) -> None:
        event_type = event.get("type", "")
        obj = event.get("data", {}).get("object", {})

        if event_type == "checkout.session.completed":
            user_id = obj.get("client_reference_id")
            customer = obj.get("customer")
            if user_id and customer and self.store.get_user(user_id):
                self.store.set_stripe_customer(user_id, customer)
            if obj.get("subscription"):
                await self._sync_subscription(obj["subscription"], user_id)
        elif event_type in SUBSCRIPTION_EVENTS:
            await self._sync_subscription(
                obj.get("id"), obj.get("metadata", {}).get("user_id")
            )
        else:
            logger.debug(f"Ignoring Stripe event {event_type}")

    async def _sync_subscription(
        self, subscription_id: Optional[str], hinted_user_id: Optional[str]
    ) -> None:
        if not subscription_id:
            return
        # Re-read the subscription: Stripe events can arrive out of order.
        sub = await self.stripe.get_subscription(subscription_id)
        user = None
        user_id = sub.get("metadata", {}).get("user_id") or hinted_user_id
        if user_id:
            user = self.store.get_user(user_id)
        if user is None and sub.get("customer"):
            user = self.store.get_user_by_customer(sub["customer"])
        if user is None:
            logger.warning(
                f"Stripe subscription {subscription_id} has no matching user"
            )
            return

        if sub.get("customer") and not user.stripe_customer_id:
            self.store.set_stripe_customer(user.id, sub["customer"])

        status_ = sub.get("status")
        items = sub.get("items", {}).get("data", [])
        price_id = items[0].get("price", {}).get("id") if items else None
        tier = (
            self.tier_for_price(price_id) if status_ in ACTIVE_STATUSES else Tier.FREE
        )

        if (
            tier == Tier.FREE
            and user.subscription_id
            and user.subscription_id != subscription_id
            and user.subscription_status in ACTIVE_STATUSES
        ):
            # An old subscription ending must not downgrade a newer active one.
            logger.info(f"Ignoring end of superseded subscription {subscription_id}")
            return

        self.store.set_subscription(user.id, subscription_id, status_, tier)
        logger.info(f"User {user.id} is now {tier.value} ({status_})")

    # ---- routes

    def router(self) -> APIRouter:
        router = APIRouter(prefix="/billing", tags=["billing"])
        base = self.settings.public_base_url

        @router.post("/checkout")
        async def checkout(
            body: CheckoutRequest, user: User = Depends(self.auth.current_user)
        ) -> dict:
            if body.tier == Tier.FREE:
                raise HTTPException(status.HTTP_400_BAD_REQUEST, "Choose pro or vip")
            if user.tier != Tier.FREE and user.subscription_status in ACTIVE_STATUSES:
                raise HTTPException(
                    status.HTTP_409_CONFLICT,
                    "Already subscribed; use /billing/portal to change plan",
                )
            price = (
                self.settings.stripe_price_pro
                if body.tier == Tier.PRO
                else self.settings.stripe_price_vip
            )
            try:
                url = await self.stripe.create_checkout_session(
                    user,
                    price,
                    success_url=f"{base}/?checkout=success",
                    cancel_url=f"{base}/?checkout=cancelled",
                )
            except (RuntimeError, httpx.HTTPError) as e:
                logger.error(f"Checkout creation failed: {e}")
                raise HTTPException(
                    status.HTTP_502_BAD_GATEWAY, "Payment provider error"
                )
            return {"url": url}

        @router.post("/portal")
        async def portal(user: User = Depends(self.auth.current_user)) -> dict:
            if not user.stripe_customer_id:
                raise HTTPException(status.HTTP_404_NOT_FOUND, "No billing account yet")
            try:
                url = await self.stripe.create_portal_session(
                    user.stripe_customer_id, return_url=f"{base}/"
                )
            except (RuntimeError, httpx.HTTPError) as e:
                logger.error(f"Portal creation failed: {e}")
                raise HTTPException(
                    status.HTTP_502_BAD_GATEWAY, "Payment provider error"
                )
            return {"url": url}

        @router.post("/webhook", include_in_schema=False)
        async def webhook(request: Request) -> dict:
            payload = await request.body()
            try:
                verify_stripe_signature(
                    payload,
                    request.headers.get("stripe-signature"),
                    self.settings.stripe_webhook_secret,
                )
                event = json.loads(payload)
            except (SignatureError, ValueError) as e:
                logger.warning(f"Rejected Stripe webhook: {e}")
                raise HTTPException(status.HTTP_400_BAD_REQUEST, "Invalid signature")

            event_id = event.get("id", "")
            if not event_id or not self.store.claim_event(event_id, "stripe"):
                return {"received": True, "duplicate": True}
            try:
                await self.handle_event(event)
            except Exception as e:
                self.store.release_event(event_id, "stripe")
                logger.exception(f"Stripe event {event_id} failed: {e}")
                raise HTTPException(
                    status.HTTP_500_INTERNAL_SERVER_ERROR, "retry later"
                )
            return {"received": True}

        return router
