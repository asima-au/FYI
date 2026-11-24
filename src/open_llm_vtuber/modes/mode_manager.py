"""Per-session CHAT / GAME / COOK state machine.

Each session owns one ModeManager. Before every conversation turn it pushes the
active mode's prompt and tool set onto the agent, so mode changes take effect on
the next turn without rebuilding the agent or interrupting audio.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple

from loguru import logger

from prompts import prompt_loader

from ..config_manager.modes import ModesConfig
from .cooking_timer import CookingTimerTool
from .game_vision import GameVisionController
from .local_tools import LocalTool, LocalToolRegistry, LocalToolResult


class Mode(str, Enum):
    CHAT = "chat"
    GAME = "game"
    COOK = "cook"


@dataclass(frozen=True)
class ModeProfile:
    prompt_file: str
    local_tools: Tuple[str, ...]
    attach_vision: bool


PROFILES: Dict[Mode, ModeProfile] = {
    Mode.CHAT: ModeProfile("mode_chat_prompt", ("switch_mode",), attach_vision=False),
    Mode.GAME: ModeProfile(
        "mode_game_prompt", ("switch_mode", "look_at_screen"), attach_vision=True
    ),
    Mode.COOK: ModeProfile(
        "mode_cook_prompt",
        (
            "switch_mode",
            "set_named_timer",
            "list_timers",
            "cancel_timer",
            "look_at_screen",
        ),
        attach_vision=True,
    ),
}

SystemEventSink = Callable[[str, Optional[List[dict]]], Awaitable[None]]
ModeChangeSink = Callable[[Mode], Awaitable[None]]
# Plan checks: may this session use a mode / spend one vision call right now?
ModeGuard = Callable[[Mode], bool]
VisionGuard = Callable[[], bool]


class ModeNotAllowed(Exception):
    pass


class ModeManager:
    def __init__(
        self,
        config: ModesConfig,
        on_system_event: SystemEventSink,
        on_mode_change: Optional[ModeChangeSink] = None,
        mode_guard: Optional[ModeGuard] = None,
        vision_guard: Optional[VisionGuard] = None,
    ) -> None:
        self._config = config
        self._on_system_event = on_system_event
        self._on_mode_change = on_mode_change
        self._mode_guard = mode_guard or (lambda mode: True)
        self._vision_guard = vision_guard or (lambda: True)
        self.mode = Mode(config.default_mode)
        if not self._mode_guard(self.mode):
            self.mode = Mode.CHAT

        self.timers = CookingTimerTool(
            on_alert=self._timer_alert,
            max_timers=config.timers.max_timers,
            max_seconds=config.timers.max_seconds,
        )
        v = config.vision
        self.vision = GameVisionController(
            max_fps=v.max_fps,
            diff_threshold=v.diff_threshold,
            commentary_cooldown_s=v.commentary_cooldown_s,
            max_commentary_per_min=v.max_commentary_per_min,
        )

        self.tools = LocalToolRegistry()
        self.tools.register(self._switch_mode_tool())
        for tool in self.timers.tools():
            self.tools.register(tool)
        for tool in self.vision.tools():
            self.tools.register(self._metered(tool))

        self._prompt_cache: Dict[Mode, str] = {}

    # ---- mode switching

    async def set_mode(self, mode: Mode | str) -> bool:
        """Switch mode. Returns True if it changed. Raises ModeNotAllowed."""
        mode = Mode(mode)
        if mode == self.mode:
            return False
        if not self._mode_guard(mode):
            raise ModeNotAllowed(mode.value)
        previous, self.mode = self.mode, mode
        if mode not in (Mode.GAME, Mode.COOK):
            self.vision.reset()
        logger.info(f"Mode switched {previous.value} -> {mode.value}")
        if self._on_mode_change:
            await self._on_mode_change(mode)
        return True

    def _switch_mode_tool(self) -> LocalTool:
        async def handler(args: dict) -> LocalToolResult:
            target = str(args.get("mode", "")).lower()
            if target not in Mode._value2member_map_:
                return LocalToolResult(
                    f"Unknown mode '{target}'. Use chat, game or cook.", is_error=True
                )
            try:
                changed = await self.set_mode(target)
            except ModeNotAllowed:
                return LocalToolResult(
                    f"{target.capitalize()} mode is not included in the user's current "
                    "plan. Tell them briefly that it needs an upgrade, and stay in the "
                    "current mode.",
                    is_error=True,
                )
            if not changed:
                return LocalToolResult(f"Already in {target} mode.")
            return LocalToolResult(
                f"Switched to {target} mode. Its tools are available from your next reply; "
                "acknowledge the switch briefly now."
            )

        return LocalTool(
            name="switch_mode",
            description=(
                "Switch your activity mode: 'chat' for conversation, 'game' to watch and "
                "coach the user's game, 'cook' for hands-free cooking help with timers."
            ),
            input_schema={
                "properties": {
                    "mode": {
                        "type": "string",
                        "enum": [m.value for m in Mode],
                        "description": "Mode to switch to.",
                    }
                },
                "required": ["mode"],
            },
            handler=handler,
        )

    def _metered(self, tool: LocalTool) -> LocalTool:
        """Wrap a vision tool so each successful look spends one vision call."""
        inner = tool.handler

        async def handler(args: dict) -> LocalToolResult:
            if self.vision.latest_frame() is None:
                return await inner(args)
            if not self._vision_guard():
                return LocalToolResult(
                    "The user's vision allowance for today is used up.", is_error=True
                )
            return await inner(args)

        return LocalTool(tool.name, tool.description, tool.input_schema, handler)

    # ---- per-turn preparation

    def mode_prompt(self) -> str:
        if self.mode not in self._prompt_cache:
            try:
                self._prompt_cache[self.mode] = prompt_loader.load_util(
                    PROFILES[self.mode].prompt_file
                )
            except FileNotFoundError:
                logger.error(f"Missing mode prompt for {self.mode.value}")
                self._prompt_cache[self.mode] = ""
        return self._prompt_cache[self.mode]

    def tool_definitions(
        self, mcp_openai: List[Dict[str, Any]], mcp_claude: List[Dict[str, Any]]
    ) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
        names = list(PROFILES[self.mode].local_tools)
        return (
            list(mcp_openai) + self.tools.formatted(names, "OpenAI"),
            list(mcp_claude) + self.tools.formatted(names, "Claude"),
        )

    def images_for_turn(self, images: Optional[List[dict]]) -> Optional[List[dict]]:
        """Attach the latest frame when the mode uses vision and the user sent none."""
        if images or not PROFILES[self.mode].attach_vision:
            return images
        frame_images = self.vision.images_for_turn()
        if frame_images and not self._vision_guard():
            return images
        return frame_images or images

    # ---- background events

    async def _timer_alert(self, instruction: str) -> None:
        await self._on_system_event(instruction, None)

    async def on_frame(self, data_url: str, thumb: Optional[list], source: str) -> None:
        """Store a frame; in GAME mode, maybe trigger proactive commentary."""
        if self.mode not in (Mode.GAME, Mode.COOK):
            return
        if not self.vision.ingest(data_url, thumb, source):
            return
        if (
            self.mode == Mode.GAME
            and self._config.vision.auto_commentary
            and self.vision.should_comment()
            and self._vision_guard()
        ):
            self.vision.mark_commented()
            await self._on_system_event(
                "[Screen update] The game screen changed. React briefly if something notable happened.",
                self.vision.images_for_turn(),
            )

    def close(self) -> None:
        self.timers.cancel_all()
        self.vision.reset()
