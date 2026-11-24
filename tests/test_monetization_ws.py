"""Plan enforcement and stream delivery on the WebSocket path."""

import asyncio
import json

import numpy as np
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

import open_llm_vtuber.websocket_handler as wsh
from open_llm_vtuber.config_manager.modes import ModesConfig
from open_llm_vtuber.modes import Mode, ModeManager
from open_llm_vtuber.monetization import (
    Monetization,
    MonetizationSettings,
    MonetizationStore,
    StreamEvent,
    Tier,
)
from open_llm_vtuber.routes import WS_CLOSE_UNAUTHORIZED, init_client_ws_route

FRAME = "data:image/jpeg;base64,AAAA"


class FakeSocket:
    def __init__(self):
        self.sent = []

    async def send_text(self, text):
        self.sent.append(json.loads(text))

    def errors(self):
        return [m["message"] for m in self.sent if m.get("type") == "error"]


class FakeContext:
    def __init__(self, mode_manager):
        self.mode_manager = mode_manager


def _mon(**kw):
    base = dict(
        enabled=True, jwt_secret="s" * 40, stream_owner_email="owner@example.com"
    )
    base.update(kw)
    return Monetization(
        MonetizationSettings(**base), store=MonetizationStore(":memory:")
    )


@pytest.fixture
def env(monkeypatch):
    runs = []

    async def fake_conversation(**kwargs):
        runs.append(kwargs)

    monkeypatch.setattr(wsh, "process_single_conversation", fake_conversation)
    mon = _mon(ws_messages_per_min=1000)
    handler = wsh.WebSocketHandler(default_context_cache=None, monetization=mon)
    yield handler, mon, runs
    mon.store.close()


def connect(handler, mon, uid, email, tier=Tier.FREE):
    user = mon.store.create_user(email, "x")
    if tier != Tier.FREE:
        mon.store.set_subscription(user.id, "sub", "active", tier)
    sock = FakeSocket()
    handler.client_users[uid] = mon.store.get_user(user.id)
    handler.client_rate_buckets[uid] = wsh.TokenBucket(mon.settings.ws_messages_per_min)

    async def on_event(text, images):
        handler._schedule_system_event(uid, text, images)

    mm = ModeManager(
        ModesConfig(enabled=True), on_event, None, *handler._plan_guards(uid)
    )
    handler.client_contexts[uid] = FakeContext(mm)
    handler.client_connections[uid] = sock
    handler.received_data_buffers[uid] = np.array([])
    return sock, mm, user


async def settle():
    for _ in range(20):
        await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_free_user_cannot_switch_to_paid_modes(env):
    handler, mon, _ = env
    sock, mm, _ = connect(handler, mon, "u1", "free@example.com")
    await handler._route_message(sock, "u1", {"type": "set-mode", "mode": "cook"})
    assert mm.mode == Mode.CHAT and "needs a Pro or VIP plan" in sock.errors()[-1]

    # The AI's own switch_mode tool is blocked the same way.
    res = await mm.tools.call("switch_mode", {"mode": "game"})
    assert res.is_error and "upgrade" in res.text and mm.mode == Mode.CHAT


@pytest.mark.asyncio
async def test_upgrade_applies_mid_session_and_vision_is_metered(env):
    handler, mon, _ = env
    sock, mm, user = connect(handler, mon, "u1", "pro@example.com")
    mon.store.set_subscription(user.id, "sub", "active", Tier.PRO)  # webhook lands
    await handler._route_message(sock, "u1", {"type": "set-mode", "mode": "cook"})
    assert mm.mode == Mode.COOK

    await handler._route_message(
        sock, "u1", {"type": "vision-frame", "image": FRAME, "thumb": [0] * 64}
    )
    assert mm.images_for_turn(None)  # frame attached, one vision call spent
    usage = mon.store.get_usage(user.id, mon.meter._today())
    assert usage.vision_calls == 1

    mon.store.add_usage(user.id, mon.meter._today(), vision_calls=10_000)
    assert mm.images_for_turn(None) is None  # allowance used up: no frame sent
    res = await mm.tools.call("look_at_screen", {})
    assert res.is_error and "allowance" in res.text


@pytest.mark.asyncio
async def test_daily_voice_minutes(env):
    handler, mon, _ = env
    sock, _, user = connect(handler, mon, "u1", "free@example.com")
    handler.received_data_buffers["u1"] = np.zeros(16000 * 700, dtype=np.float32)
    assert await handler._allow_conversation(sock, "u1", {"type": "mic-audio-end"})
    assert mon.store.get_usage(
        user.id, mon.meter._today()
    ).voice_seconds == pytest.approx(700)

    handler.received_data_buffers["u1"] = np.zeros(16000, dtype=np.float32)
    assert not await handler._allow_conversation(sock, "u1", {"type": "mic-audio-end"})
    assert "voice minutes" in sock.errors()[-1]
    assert len(handler.received_data_buffers["u1"]) == 0
    assert await handler._allow_conversation(
        sock, "u1", {"type": "text-input", "text": "hi"}
    )


@pytest.mark.asyncio
async def test_message_rate_limit(env):
    handler, mon, _ = env
    sock, _, _ = connect(handler, mon, "u1", "free@example.com")
    handler.client_rate_buckets["u1"] = wsh.TokenBucket(2)
    results = [
        await handler._allow_conversation(sock, "u1", {"type": "text-input"})
        for _ in range(3)
    ]
    assert results == [True, True, False] and "Slow down" in sock.errors()[-1]


@pytest.mark.asyncio
async def test_stream_event_goes_to_owner_session_only(env):
    handler, mon, runs = env
    connect(handler, mon, "viewer", "fan@example.com")
    owner_sock, owner_mm, _ = connect(
        handler, mon, "owner", "owner@example.com", Tier.PRO
    )
    connect(handler, mon, "late-viewer", "fan2@example.com")
    await owner_mm.set_mode("game")

    await handler.deliver_stream_event(
        StreamEvent("twitch", "bits", "Ann", 5.0, "jump!")
    )
    assert len(runs) == 1
    assert runs[0]["client_uid"] == "owner"
    assert "Ann cheered 500 bits" in runs[0]["user_input"]
    assert "chaos challenge" in runs[0]["user_input"]


@pytest.mark.asyncio
async def test_stream_event_without_owner_is_dropped(env):
    handler, mon, runs = env
    connect(handler, mon, "viewer", "fan@example.com")
    await handler.deliver_stream_event(StreamEvent("twitch", "follow", "Bo"))
    assert runs == []


def test_ws_rejects_missing_or_bad_token():
    mon = _mon()
    app = FastAPI()
    app.include_router(
        init_client_ws_route(default_context_cache=None, monetization=mon)
    )
    with TestClient(app) as client:
        assert mon.stream._consumer is not None  # started by the route's startup hook
        for url in ("/client-ws", "/client-ws?token=forged.token.value"):
            with client.websocket_connect(url) as ws:
                with pytest.raises(WebSocketDisconnect) as exc:
                    ws.receive_text()
                assert exc.value.code == WS_CLOSE_UNAUTHORIZED
