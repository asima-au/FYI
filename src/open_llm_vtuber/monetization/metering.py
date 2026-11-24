"""Daily usage metering against tier entitlements (UTC days)."""

from __future__ import annotations

import datetime as dt
from typing import Callable, Optional

from .store import MonetizationStore, User
from .tiers import entitlements_for


def _utc_day() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d")


class UsageMeter:
    def __init__(
        self, store: MonetizationStore, today: Callable[[], str] = _utc_day
    ) -> None:
        self._store = store
        self._today = today

    def mode_allowed(self, user: User, mode: str) -> bool:
        return mode in entitlements_for(user.tier).modes

    def voice_seconds_left(self, user: User) -> Optional[float]:
        """Seconds of voice input left today, or None when unlimited."""
        limit = entitlements_for(user.tier).voice_seconds_per_day
        if limit is None:
            return None
        used = self._store.get_usage(user.id, self._today()).voice_seconds
        return max(0.0, limit - used)

    def record_voice(self, user: User, seconds: float) -> None:
        if seconds > 0:
            self._store.add_usage(user.id, self._today(), voice_seconds=seconds)

    def try_vision_call(self, user: User) -> bool:
        """Count one vision request if the daily allowance has room."""
        limit = entitlements_for(user.tier).vision_calls_per_day
        day = self._today()
        if (
            limit is not None
            and self._store.get_usage(user.id, day).vision_calls >= limit
        ):
            return False
        self._store.add_usage(user.id, day, vision_calls=1)
        return True
