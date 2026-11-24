"""Token-bucket rate limiting for the HTTP API and per-connection WebSocket messages.

In-memory, so limits are per server process; use a shared store (e.g. Redis)
once there is more than one process.
"""

from __future__ import annotations

import json
import math
import time
from typing import Callable, Dict, Iterable, Optional, Tuple

from .auth import decode_token


class TokenBucket:
    """`rate_per_min` tokens refill per minute, up to a burst of `capacity`."""

    def __init__(
        self,
        rate_per_min: float,
        capacity: Optional[float] = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.rate = rate_per_min / 60.0
        self.capacity = capacity if capacity is not None else rate_per_min
        self.tokens = self.capacity
        self._clock = clock
        self.updated = clock()

    def take(self, cost: float = 1.0) -> Tuple[bool, float]:
        """Spend `cost` tokens. Returns (allowed, seconds until enough tokens)."""
        now = self._clock()
        self.tokens = min(self.capacity, self.tokens + (now - self.updated) * self.rate)
        self.updated = now
        if self.tokens >= cost:
            self.tokens -= cost
            return True, 0.0
        return False, (cost - self.tokens) / self.rate


class RateLimitMiddleware:
    """Pure ASGI middleware: limits HTTP requests under `prefixes`; WebSockets pass through."""

    def __init__(
        self,
        app,
        rate_per_min: int,
        jwt_secret: str,
        prefixes: Iterable[str] = ("/auth", "/billing"),
        exempt: Iterable[str] = ("/billing/webhook",),
        costly: Optional[Dict[str, float]] = None,
        trust_proxy_headers: bool = False,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.app = app
        self.rate = rate_per_min
        self.jwt_secret = jwt_secret
        self.prefixes = tuple(prefixes)
        self.exempt = tuple(exempt)
        self.costly = costly or {"/auth/login": 6.0, "/auth/signup": 6.0}
        self.trust_proxy = trust_proxy_headers
        self.clock = clock
        self.buckets: Dict[str, TokenBucket] = {}
        self._last_sweep = clock()

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        path = scope.get("path", "")
        if not path.startswith(self.prefixes) or path.startswith(self.exempt):
            return await self.app(scope, receive, send)

        key = self._key(scope)
        bucket = self.buckets.get(key)
        if bucket is None:
            bucket = self.buckets[key] = TokenBucket(self.rate, clock=self.clock)
        allowed, wait = bucket.take(self.costly.get(path, 1.0))
        self._sweep()
        if allowed:
            return await self.app(scope, receive, send)

        retry_after = str(max(1, math.ceil(wait)))
        body = json.dumps({"detail": "Too many requests"}).encode()
        await send(
            {
                "type": "http.response.start",
                "status": 429,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"retry-after", retry_after.encode()),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body})

    def _key(self, scope) -> str:
        headers = {k.decode().lower(): v.decode() for k, v in scope.get("headers", [])}
        auth = headers.get("authorization", "")
        if auth.lower().startswith("bearer "):
            user_id = decode_token(auth[7:].strip(), self.jwt_secret)
            if user_id:
                return f"user:{user_id}"
        if self.trust_proxy and headers.get("x-forwarded-for"):
            return "ip:" + headers["x-forwarded-for"].split(",")[0].strip()
        client = scope.get("client")
        return f"ip:{client[0] if client else 'unknown'}"

    def _sweep(self) -> None:
        """Drop buckets idle long enough to be full again, so memory stays bounded."""
        now = self.clock()
        if now - self._last_sweep < 60:
            return
        self._last_sweep = now
        idle = 60.0 * max(1.0, max(self.costly.values(), default=1.0))
        for key in [k for k, b in self.buckets.items() if now - b.updated > idle]:
            del self.buckets[key]
