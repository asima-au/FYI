import asyncio

import pytest

from open_llm_vtuber.config_manager.modes import ModesConfig
from open_llm_vtuber.modes import (
    CookingTimerTool,
    GameVisionController,
    LocalToolRegistry,
    Mode,
    ModeManager,
)

FRAME = "data:image/jpeg;base64,AAAA"


class FakeClock:
    def __init__(self, t: float = 1000.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t


class ManualSleep:
    """Sleep replacement whose waits only end when the test releases them."""

    def __init__(self) -> None:
        self.pending: list[tuple[float, asyncio.Future]] = []

    async def __call__(self, seconds: float) -> None:
        fut = asyncio.get_running_loop().create_future()
        self.pending.append((seconds, fut))
        await fut

    def release_all(self) -> None:
        for _, fut in self.pending:
            if not fut.done():
                fut.set_result(None)
        self.pending.clear()


async def _settle() -> None:
    for _ in range(5):
        await asyncio.sleep(0)


# ---- CookingTimerTool


@pytest.mark.asyncio
async def test_timer_fires_alert_with_label():
    alerts, sleep = [], ManualSleep()

    async def on_alert(text):
        alerts.append(text)

    timers = CookingTimerTool(on_alert, sleep=sleep)
    timers.set_timer("Pasta", 600)
    await _settle()
    assert alerts == []
    sleep.release_all()
    await _settle()
    assert len(alerts) == 1 and "'Pasta'" in alerts[0] and "10m" in alerts[0]
    assert timers.remaining() == []


@pytest.mark.asyncio
async def test_reusing_label_restarts_and_alerts_once():
    alerts, sleep = [], ManualSleep()

    async def on_alert(text):
        alerts.append(text)

    timers = CookingTimerTool(on_alert, sleep=sleep)
    timers.set_timer("rice", 60)
    await _settle()
    timers.set_timer("RICE", 120)
    await _settle()
    sleep.release_all()
    await _settle()
    assert len(alerts) == 1 and "2m" in alerts[0]


@pytest.mark.asyncio
async def test_cancel_prevents_alert():
    alerts, sleep = [], ManualSleep()

    async def on_alert(text):
        alerts.append(text)

    timers = CookingTimerTool(on_alert, sleep=sleep)
    timers.set_timer("eggs", 300)
    await _settle()
    assert timers.cancel_timer("eggs") is True
    assert timers.cancel_timer("eggs") is False
    sleep.release_all()
    await _settle()
    assert alerts == []


@pytest.mark.asyncio
async def test_timer_limits_and_labels():
    async def on_alert(text):
        pass

    timers = CookingTimerTool(
        on_alert, max_timers=2, max_seconds=3600, sleep=ManualSleep()
    )
    timers.set_timer("a", 10)
    timers.set_timer("b", 10)
    with pytest.raises(ValueError):
        timers.set_timer("c", 10)
    with pytest.raises(ValueError):
        timers.set_timer("a", 0)
    with pytest.raises(ValueError):
        timers.set_timer("a", 7200)
    with pytest.raises(ValueError):
        timers.set_timer("!!!", 10)
    timers.cancel_timer("b")
    assert timers.set_timer("<b>steak</b>", 10).label == "bsteakb"
    timers.cancel_all()


@pytest.mark.asyncio
async def test_timer_tools_through_registry():
    async def on_alert(text):
        pass

    timers = CookingTimerTool(on_alert, sleep=ManualSleep())
    registry = LocalToolRegistry()
    for tool in timers.tools():
        registry.register(tool)

    res = await registry.call("set_named_timer", {"label": "oven", "seconds": 90})
    assert not res.is_error and "1m 30s" in res.text
    res = await registry.call("list_timers", {})
    assert "oven" in res.text
    res = await registry.call("set_named_timer", {"label": "x", "seconds": -5})
    assert res.is_error
    res = await registry.call("cancel_timer", {"label": "nope"})
    assert res.is_error
    timers.cancel_all()


# ---- GameVisionController


def _thumb(value: int) -> list[int]:
    return [value] * 64


def test_vision_throttles_and_validates():
    clock = FakeClock()
    v = GameVisionController(max_fps=2.0, clock=clock)
    assert v.ingest("not-an-image", _thumb(0)) is False
    assert v.ingest(FRAME, _thumb(0)) is True
    clock.t += 0.2
    assert v.ingest(FRAME, _thumb(0)) is False  # faster than 2 fps
    clock.t += 0.4
    assert v.ingest(FRAME, _thumb(0)) is True


def test_vision_comment_needs_change_cooldown_and_budget():
    clock = FakeClock()
    v = GameVisionController(
        max_fps=10,
        diff_threshold=0.1,
        commentary_cooldown_s=5,
        max_commentary_per_min=2,
        clock=clock,
    )
    v.ingest(FRAME, _thumb(0))
    assert v.should_comment()  # first frame always counts as new
    v.mark_commented()

    clock.t += 6
    v.ingest(FRAME, _thumb(10))  # ~4% change: below threshold
    assert not v.should_comment()

    v.ingest(FRAME, _thumb(200))
    clock.t += 1
    v.ingest(FRAME, _thumb(200))
    assert v.should_comment()
    v.mark_commented()

    clock.t += 2
    v.ingest(FRAME, _thumb(0))
    assert not v.should_comment()  # cooldown
    clock.t += 5
    assert not v.should_comment()  # 2 per minute budget used
    clock.t += 60
    v.ingest(FRAME, _thumb(0))
    assert v.should_comment()


def test_vision_stale_frames_are_ignored():
    clock = FakeClock()
    v = GameVisionController(stale_after_s=10, clock=clock)
    v.ingest(FRAME, _thumb(0), source="camera")
    assert v.images_for_turn() == [
        {"source": "camera", "data": FRAME, "mime_type": "image/jpeg"}
    ]
    clock.t += 11
    assert v.images_for_turn() == []
    assert not v.should_comment()


def test_vision_unknown_source_becomes_screen():
    v = GameVisionController(clock=FakeClock())
    v.ingest(FRAME, _thumb(0), source="webcam-hack")
    assert v.images_for_turn()[0]["source"] == "screen"


@pytest.mark.asyncio
async def test_look_at_screen_returns_image_item():
    v = GameVisionController(clock=FakeClock())
    res = await v.tools()[0].handler({})
    assert res.is_error
    v.ingest("data:image/png;base64,QUJD", _thumb(0))
    res = await v.tools()[0].handler({})
    assert res.images == [{"type": "image", "data": "QUJD", "mimeType": "image/png"}]


# ---- ModeManager


def _manager(**cfg):
    events, changes = [], []

    async def on_event(text, images):
        events.append((text, images))

    async def on_change(mode):
        changes.append(mode)

    config = ModesConfig(enabled=True, **cfg)
    return ModeManager(config, on_event, on_change), events, changes


@pytest.mark.asyncio
async def test_switch_mode_tool_and_tool_sets():
    mm, _, changes = _manager()
    assert mm.mode == Mode.CHAT
    openai, claude = mm.tool_definitions([], [])
    assert [t["name"] for t in claude] == ["switch_mode"]
    assert openai[0]["function"]["name"] == "switch_mode"

    res = await mm.tools.call("switch_mode", {"mode": "cook"})
    assert not res.is_error and mm.mode == Mode.COOK and changes == [Mode.COOK]
    _, claude = mm.tool_definitions([{"name": "ddg_search"}], [{"name": "ddg_search"}])
    names = [t["name"] for t in claude]
    assert (
        names[0] == "ddg_search"
        and "set_named_timer" in names
        and "look_at_screen" in names
    )

    res = await mm.tools.call("switch_mode", {"mode": "cook"})
    assert "Already" in res.text and changes == [Mode.COOK]
    res = await mm.tools.call("switch_mode", {"mode": "sleep"})
    assert res.is_error
    mm.close()


@pytest.mark.asyncio
async def test_mode_prompts_load():
    mm, _, _ = _manager()
    for mode in Mode:
        await mm.set_mode(mode)
        assert f"Current mode: {mode.name}" in mm.mode_prompt()
    mm.close()


@pytest.mark.asyncio
async def test_frames_only_used_in_vision_modes():
    mm, events, _ = _manager()
    await mm.on_frame(FRAME, _thumb(0), "screen")
    assert mm.images_for_turn(None) is None  # chat mode ignores frames

    await mm.set_mode("game")
    await mm.on_frame(FRAME, _thumb(0), "screen")
    assert len(events) == 1 and events[0][0].startswith("[Screen update]")
    assert mm.images_for_turn(None)[0]["data"] == FRAME
    user_img = [{"source": "upload", "data": FRAME, "mime_type": "image/png"}]
    assert mm.images_for_turn(user_img) is user_img

    await mm.set_mode("chat")
    assert mm.vision.latest_frame() is None
    mm.close()


@pytest.mark.asyncio
async def test_auto_commentary_can_be_disabled():
    mm, events, _ = _manager(default_mode="game", vision={"auto_commentary": False})
    await mm.on_frame(FRAME, _thumb(0), "screen")
    assert events == [] and mm.images_for_turn(None)
    mm.close()


@pytest.mark.asyncio
async def test_timer_alert_becomes_system_event():
    mm, events, _ = _manager(default_mode="cook")
    mm.timers._sleep = ManualSleep()
    mm.timers.set_timer("garlic bread", 240)
    await _settle()
    mm.timers._sleep.release_all()
    await _settle()
    assert len(events) == 1 and "garlic bread" in events[0][0] and events[0][1] is None
    mm.close()
