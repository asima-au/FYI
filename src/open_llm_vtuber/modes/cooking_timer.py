"""Concurrent named kitchen timers that make the avatar announce when they finish."""

from __future__ import annotations

import asyncio
import re
import time
from dataclasses import dataclass
from typing import Awaitable, Callable, Dict, List, Optional

from loguru import logger

from .local_tools import LocalTool, LocalToolResult

TimerAlert = Callable[[str], Awaitable[None]]

_LABEL_RE = re.compile(r"[^\w\s\-'&]+", re.UNICODE)


def _clean_label(raw: str) -> str:
    label = _LABEL_RE.sub("", str(raw)).strip()
    if not label:
        raise ValueError("label must contain letters or numbers")
    return label[:40]


def _format_duration(seconds: float) -> str:
    seconds = max(0, int(round(seconds)))
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    parts = []
    if h:
        parts.append(f"{h}h")
    if m:
        parts.append(f"{m}m")
    if s or not parts:
        parts.append(f"{s}s")
    return " ".join(parts)


@dataclass
class _Timer:
    label: str
    seconds: float
    ends_at: float
    task: asyncio.Task


class CookingTimerTool:
    """Runs several background countdowns per session.

    When one finishes, `on_alert` receives an instruction for the avatar to
    announce it. Timers keyed by lower-cased label: setting an existing label
    restarts it.
    """

    def __init__(
        self,
        on_alert: TimerAlert,
        max_timers: int = 10,
        max_seconds: int = 24 * 3600,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._on_alert = on_alert
        self._sleep = sleep
        self._max_timers = max_timers
        self._max_seconds = max_seconds
        self._clock = clock
        self._timers: Dict[str, _Timer] = {}

    # ---- core API

    def set_timer(self, label: str, seconds: float) -> _Timer:
        label = _clean_label(label)
        seconds = float(seconds)
        if not 1 <= seconds <= self._max_seconds:
            raise ValueError(
                f"seconds must be between 1 and {self._max_seconds}, got {seconds:g}"
            )
        key = label.lower()
        if key in self._timers:
            self._timers[key].task.cancel()
        elif len(self._timers) >= self._max_timers:
            raise ValueError(f"at most {self._max_timers} timers can run at once")

        task = asyncio.create_task(self._run(key, label, seconds))
        timer = _Timer(label, seconds, self._clock() + seconds, task)
        self._timers[key] = timer
        return timer

    def cancel_timer(self, label: str) -> bool:
        timer = self._timers.pop(_clean_label(label).lower(), None)
        if timer is None:
            return False
        timer.task.cancel()
        return True

    def remaining(self) -> List[tuple[str, float]]:
        now = self._clock()
        return sorted(
            ((t.label, max(0.0, t.ends_at - now)) for t in self._timers.values()),
            key=lambda item: item[1],
        )

    def cancel_all(self) -> None:
        for timer in self._timers.values():
            timer.task.cancel()
        self._timers.clear()

    async def _run(self, key: str, label: str, seconds: float) -> None:
        try:
            await self._sleep(seconds)
        except asyncio.CancelledError:
            return
        current = self._timers.get(key)
        if current is not None and current.task is asyncio.current_task():
            self._timers.pop(key, None)
        try:
            await self._on_alert(
                f"[Kitchen timer finished: '{label}' ({_format_duration(seconds)})]. "
                "Tell the user right away, in one short sentence, and say what to do next."
            )
        except Exception as e:
            logger.error(f"Timer alert for '{label}' failed: {e}")

    # ---- LLM tools

    def tools(self) -> List[LocalTool]:
        return [
            LocalTool(
                name="set_named_timer",
                description=(
                    "Start a kitchen countdown timer that runs in the background. "
                    "Several timers can run at once; reusing a label restarts that timer. "
                    "You will be told when it finishes."
                ),
                input_schema={
                    "properties": {
                        "label": {
                            "type": "string",
                            "description": "Short name such as 'pasta' or 'oven chicken'.",
                        },
                        "seconds": {
                            "type": "integer",
                            "description": "Duration in seconds (e.g. 600 for 10 minutes).",
                        },
                    },
                    "required": ["label", "seconds"],
                },
                handler=self._tool_set,
            ),
            LocalTool(
                name="list_timers",
                description="List running kitchen timers and the time left on each.",
                input_schema={"properties": {}, "required": []},
                handler=self._tool_list,
            ),
            LocalTool(
                name="cancel_timer",
                description="Cancel a running kitchen timer by its label.",
                input_schema={
                    "properties": {
                        "label": {"type": "string", "description": "The timer's label."}
                    },
                    "required": ["label"],
                },
                handler=self._tool_cancel,
            ),
        ]

    async def _tool_set(self, args: dict) -> LocalToolResult:
        timer = self.set_timer(args.get("label", ""), args.get("seconds", 0))
        return LocalToolResult(
            f"Timer '{timer.label}' started for {_format_duration(timer.seconds)}."
        )

    async def _tool_list(self, args: dict) -> LocalToolResult:
        running = self.remaining()
        if not running:
            return LocalToolResult("No timers are running.")
        lines = [f"- {label}: {_format_duration(left)} left" for label, left in running]
        return LocalToolResult("Running timers:\n" + "\n".join(lines))

    async def _tool_cancel(self, args: dict) -> LocalToolResult:
        label: Optional[str] = args.get("label")
        if self.cancel_timer(label or ""):
            return LocalToolResult(f"Timer '{label}' cancelled.")
        return LocalToolResult(f"No timer called '{label}' is running.", is_error=True)
