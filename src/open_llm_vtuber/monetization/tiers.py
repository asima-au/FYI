"""Subscription tiers and what each one unlocks."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import FrozenSet, Optional


class Tier(str, Enum):
    FREE = "free"
    PRO = "pro"
    VIP = "vip"


@dataclass(frozen=True)
class Entitlements:
    modes: FrozenSet[str]
    voice_seconds_per_day: Optional[int]  # None = unlimited
    vision_calls_per_day: Optional[int]
    game_autoplay: bool
    custom_voice: bool
    long_term_memory: bool


ENTITLEMENTS = {
    Tier.FREE: Entitlements(
        modes=frozenset({"chat"}),
        voice_seconds_per_day=10 * 60,
        vision_calls_per_day=0,
        game_autoplay=False,
        custom_voice=False,
        long_term_memory=False,
    ),
    Tier.PRO: Entitlements(
        modes=frozenset({"chat", "game", "cook"}),
        voice_seconds_per_day=None,
        vision_calls_per_day=300,
        game_autoplay=False,
        custom_voice=False,
        long_term_memory=False,
    ),
    Tier.VIP: Entitlements(
        modes=frozenset({"chat", "game", "cook"}),
        voice_seconds_per_day=None,
        vision_calls_per_day=1000,
        game_autoplay=True,
        custom_voice=True,
        long_term_memory=True,
    ),
}

# Stripe subscription statuses that keep paid access on.
ACTIVE_STATUSES = frozenset({"active", "trialing"})


def entitlements_for(tier: Tier | str) -> Entitlements:
    return ENTITLEMENTS[Tier(tier)]
