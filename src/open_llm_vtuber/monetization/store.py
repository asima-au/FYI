"""SQLite persistence for accounts, subscriptions, usage and webhook dedupe.

SQLite keeps a single-server deployment dependency-free. Every method is a short
transaction behind a lock, so it is safe to call from the event loop; move to
PostgreSQL before running more than one server process.
"""

from __future__ import annotations

import os
import sqlite3
import threading
import time
import uuid
from dataclasses import dataclass
from typing import Optional

from .tiers import Tier

_SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id TEXT PRIMARY KEY,
    email TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    tier TEXT NOT NULL DEFAULT 'free',
    stripe_customer_id TEXT UNIQUE,
    subscription_id TEXT,
    subscription_status TEXT,
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS usage (
    user_id TEXT NOT NULL REFERENCES users(id),
    day TEXT NOT NULL,
    voice_seconds REAL NOT NULL DEFAULT 0,
    vision_calls INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (user_id, day)
);
CREATE TABLE IF NOT EXISTS processed_events (
    id TEXT PRIMARY KEY,
    source TEXT NOT NULL,
    received_at REAL NOT NULL
);
"""


class EmailTaken(Exception):
    pass


@dataclass(frozen=True)
class User:
    id: str
    email: str
    password_hash: str
    tier: Tier
    stripe_customer_id: Optional[str]
    subscription_id: Optional[str]
    subscription_status: Optional[str]


@dataclass(frozen=True)
class Usage:
    voice_seconds: float = 0.0
    vision_calls: int = 0


class MonetizationStore:
    def __init__(self, path: str) -> None:
        if path != ":memory:":
            os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA foreign_keys = ON")
        if path != ":memory:":
            self._conn.execute("PRAGMA journal_mode = WAL")
        self._conn.executescript(_SCHEMA)
        self._lock = threading.Lock()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # ---- users

    def create_user(self, email: str, password_hash: str) -> User:
        user_id = uuid.uuid4().hex
        with self._lock:
            try:
                with self._conn:
                    self._conn.execute(
                        "INSERT INTO users (id, email, password_hash, created_at) "
                        "VALUES (?, ?, ?, ?)",
                        (user_id, email.lower(), password_hash, time.time()),
                    )
            except sqlite3.IntegrityError as e:
                raise EmailTaken(email) from e
        user = self.get_user(user_id)
        assert user is not None
        return user

    def get_user(self, user_id: str) -> Optional[User]:
        return self._one("SELECT * FROM users WHERE id = ?", (user_id,))

    def get_user_by_email(self, email: str) -> Optional[User]:
        return self._one("SELECT * FROM users WHERE email = ?", (email.lower(),))

    def get_user_by_customer(self, customer_id: str) -> Optional[User]:
        return self._one(
            "SELECT * FROM users WHERE stripe_customer_id = ?", (customer_id,)
        )

    def set_stripe_customer(self, user_id: str, customer_id: str) -> None:
        self._exec(
            "UPDATE users SET stripe_customer_id = ? WHERE id = ?",
            (customer_id, user_id),
        )

    def set_subscription(
        self,
        user_id: str,
        subscription_id: Optional[str],
        status: Optional[str],
        tier: Tier,
    ) -> None:
        self._exec(
            "UPDATE users SET subscription_id = ?, subscription_status = ?, tier = ? "
            "WHERE id = ?",
            (subscription_id, status, Tier(tier).value, user_id),
        )

    # ---- usage

    def add_usage(
        self, user_id: str, day: str, voice_seconds: float = 0, vision_calls: int = 0
    ) -> None:
        self._exec(
            "INSERT INTO usage (user_id, day, voice_seconds, vision_calls) "
            "VALUES (?, ?, ?, ?) ON CONFLICT(user_id, day) DO UPDATE SET "
            "voice_seconds = voice_seconds + excluded.voice_seconds, "
            "vision_calls = vision_calls + excluded.vision_calls",
            (user_id, day, voice_seconds, vision_calls),
        )

    def get_usage(self, user_id: str, day: str) -> Usage:
        with self._lock:
            row = self._conn.execute(
                "SELECT voice_seconds, vision_calls FROM usage "
                "WHERE user_id = ? AND day = ?",
                (user_id, day),
            ).fetchone()
        if row is None:
            return Usage()
        return Usage(row["voice_seconds"], row["vision_calls"])

    # ---- webhook idempotency

    def claim_event(self, event_id: str, source: str) -> bool:
        """Record an incoming webhook event. False if it was already processed."""
        with self._lock:
            try:
                with self._conn:
                    self._conn.execute(
                        "INSERT INTO processed_events (id, source, received_at) "
                        "VALUES (?, ?, ?)",
                        (f"{source}:{event_id}", source, time.time()),
                    )
                return True
            except sqlite3.IntegrityError:
                return False

    def release_event(self, event_id: str, source: str) -> None:
        """Forget an event whose handling failed so the sender's retry is processed."""
        self._exec(
            "DELETE FROM processed_events WHERE id = ?", (f"{source}:{event_id}",)
        )

    # ---- helpers

    def _exec(self, sql: str, params: tuple) -> None:
        with self._lock:
            with self._conn:
                self._conn.execute(sql, params)

    def _one(self, sql: str, params: tuple) -> Optional[User]:
        with self._lock:
            row = self._conn.execute(sql, params).fetchone()
        if row is None:
            return None
        return User(
            id=row["id"],
            email=row["email"],
            password_hash=row["password_hash"],
            tier=Tier(row["tier"]),
            stripe_customer_id=row["stripe_customer_id"],
            subscription_id=row["subscription_id"],
            subscription_status=row["subscription_status"],
        )
