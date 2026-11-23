"""WebSocket-level checks for set-mode, vision-frame and server-initiated turns."""

import asyncio
import json

import pytest

import open_llm_vtuber.websocket_handler as wsh
from open_llm_vtuber.config_manager.modes import ModesConfig
from open_llm_vtuber.modes import Mode, ModeManager

FRAME = "data:image/jpeg;base64,AAAA"
UID = "client-1"


class FakeSocket:
    def __init__(self):
        self.sent = []

    async def send_text(self, text):
        self.sent.append(json.loads(text))


class FakeContext:
    def __init__(self, mode_manager):
        self.mode_manager = mode_manager


@pytest.fixture
def handler(monkeypatch):
    runs = []

    async def fake_conversation(**kwargs):
        runs.append(kwargs)

    monkeypatch.setattr(wsh, "process_single_conversation", fake_conversation)
    h = wsh.WebSocketHandler(default_context_cache=None)
    sock = FakeSocket()

    async def on_event(text, images):
        h._schedule_system_event(UID, text, images)

    async def on_change(mode):
        await sock.send_text(json.dumps({"type": "mode-changed", "mode": mode.value}))

    mm = ModeManager(ModesConfig(enabled=True), on_event, on_change)
    h.client_contexts[UID] = FakeContext(mm)
    h.client_connections[UID] = sock
    yield h, sock, runs, mm
    mm.close()


async def _settle(n=20):
    for _ in range(n):
        await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_set_mode_message(handler):
    h, sock, _, mm = handler
    await h._route_message(sock, UID, {"type": "set-mode", "mode": "game"})
    assert mm.mode == Mode.GAME and sock.sent[-1] == {
        "type": "mode-changed",
        "mode": "game",
    }

    await h._route_message(sock, UID, {"type": "set-mode", "mode": "game"})
    assert sock.sent[-1] == {"type": "mode-changed", "mode": "game"}

    await h._route_message(sock, UID, {"type": "set-mode", "mode": "dance"})
    assert sock.sent[-1]["type"] == "error"


@pytest.mark.asyncio
async def test_set_mode_when_disabled(handler):
    h, sock, _, _ = handler
    h.client_contexts[UID] = FakeContext(None)
    await h._route_message(sock, UID, {"type": "set-mode", "mode": "cook"})
    assert sock.sent[-1] == {"type": "error", "message": "Modes are not enabled."}
    await h._route_message(sock, UID, {"type": "vision-frame", "image": FRAME})


@pytest.mark.asyncio
async def test_game_frame_starts_reaction_turn(handler):
    h, sock, runs, mm = handler
    await mm.set_mode("game")
    await h._route_message(
        sock, UID, {"type": "vision-frame", "image": FRAME, "thumb": [0] * 64}
    )
    await _settle()
    await asyncio.gather(*[t for t in h.current_conversation_tasks.values() if t])
    assert len(runs) == 1
    run = runs[0]
    assert run["user_input"].startswith("[Screen update]")
    assert run["images"][0]["data"] == FRAME
    assert run["metadata"] == {"proactive_speak": True, "skip_history": True}


@pytest.mark.asyncio
async def test_timer_alert_waits_for_current_reply(handler):
    h, sock, runs, _ = handler
    release = asyncio.Event()

    async def user_reply():
        await release.wait()

    h.current_conversation_tasks[UID] = asyncio.create_task(user_reply())
    h._schedule_system_event(UID, "[Kitchen timer finished: 'rice']", None)
    await _settle()
    assert runs == []  # still waiting, did not cut the reply off

    release.set()
    await _settle()
    await asyncio.gather(*[t for t in h.current_conversation_tasks.values() if t])
    assert len(runs) == 1 and "rice" in runs[0]["user_input"]


@pytest.mark.asyncio
async def test_timer_alert_survives_interrupted_reply(handler):
    h, sock, runs, _ = handler

    async def user_reply():
        await asyncio.sleep(10)

    reply = asyncio.create_task(user_reply())
    h.current_conversation_tasks[UID] = reply
    h._schedule_system_event(UID, "[Kitchen timer finished: 'tea']", None)
    await _settle()
    reply.cancel()  # user interrupted the avatar
    await _settle()
    await asyncio.gather(
        *[t for t in h.current_conversation_tasks.values() if t and t is not reply]
    )
    assert len(runs) == 1 and "tea" in runs[0]["user_input"]


@pytest.mark.asyncio
async def test_screen_reaction_dropped_while_replying(handler):
    h, sock, runs, _ = handler
    release = asyncio.Event()

    async def user_reply():
        await release.wait()

    h.current_conversation_tasks[UID] = asyncio.create_task(user_reply())
    h._schedule_system_event(UID, "[Screen update] ...", [{"data": FRAME}])
    await _settle()
    release.set()
    await _settle()
    assert runs == []


@pytest.mark.asyncio
async def test_event_after_disconnect_is_ignored(handler):
    h, sock, runs, _ = handler
    h.client_contexts.pop(UID)
    h.client_connections.pop(UID)
    h._schedule_system_event(UID, "[Kitchen timer finished: 'x']", None)
    await _settle()
    assert runs == []


@pytest.mark.asyncio
async def test_disconnect_closes_session_and_timers(handler, monkeypatch):
    h, sock, _, mm = handler
    closed = []

    class ClosingContext(FakeContext):
        async def close(self):
            closed.append(True)
            self.mode_manager.close()

    async def noop(**kwargs):
        return None

    monkeypatch.setattr(wsh, "handle_client_disconnect", noop)
    h.client_contexts[UID] = ClosingContext(mm)
    h.chat_group_manager.client_group_map[UID] = ""
    await mm.set_mode("cook")
    mm.timers.set_timer("pasta", 600)
    await h.handle_disconnect(UID)
    assert closed == [True] and mm.timers.remaining() == []
