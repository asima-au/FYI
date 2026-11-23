"""Throttled screen/camera perception for GAME (and COOK) mode.

The browser captures frames and sends them as `vision-frame` messages, each with
a JPEG data URL plus a tiny grayscale thumbnail (row-major 0-255 values, e.g.
32x18). The server never decodes the JPEG: it diffs thumbnails to decide
whether the scene changed, so idle screens cost nothing and only meaningful
changes reach the (paid) vision model.
"""

from __future__ import annotations

import time
from collections import deque
from dataclasses import dataclass
from typing import Callable, Deque, List, Optional, Sequence

import numpy as np

from .local_tools import LocalTool, LocalToolResult

MAX_FRAME_BYTES = 1_500_000  # data URL length cap (~1.1 MB JPEG)


@dataclass
class VisionFrame:
    data_url: str
    thumb: Optional[np.ndarray]
    received_at: float
    source: str


class GameVisionController:
    def __init__(
        self,
        max_fps: float = 2.0,
        diff_threshold: float = 0.08,
        commentary_cooldown_s: float = 12.0,
        max_commentary_per_min: int = 3,
        stale_after_s: float = 10.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._min_interval = 1.0 / max_fps if max_fps > 0 else 0.0
        self._diff_threshold = diff_threshold
        self._cooldown = commentary_cooldown_s
        self._max_per_min = max_commentary_per_min
        self._stale_after = stale_after_s
        self._clock = clock

        self._latest: Optional[VisionFrame] = None
        self._last_accepted_at = float("-inf")
        self._last_commented_thumb: Optional[np.ndarray] = None
        self._last_comment_at = float("-inf")
        self._comment_times: Deque[float] = deque()
        self.accumulated_change = 0.0

    # ---- ingestion

    def ingest(
        self,
        data_url: str,
        thumb: Optional[Sequence[int]] = None,
        source: str = "screen",
    ) -> bool:
        """Store a frame. Returns False when it was dropped (throttled or invalid)."""
        if not isinstance(data_url, str) or not data_url.startswith("data:image/"):
            return False
        if len(data_url) > MAX_FRAME_BYTES:
            return False

        now = self._clock()
        if now - self._last_accepted_at < self._min_interval:
            return False

        source = source if source in ("screen", "camera") else "screen"
        thumb_arr = _to_thumb(thumb)
        if self._latest is not None:
            self.accumulated_change += self._diff(self._latest.thumb, thumb_arr)

        self._latest = VisionFrame(data_url, thumb_arr, now, source)
        self._last_accepted_at = now
        return True

    @staticmethod
    def _diff(a: Optional[np.ndarray], b: Optional[np.ndarray]) -> float:
        """Mean absolute luminance change in [0, 1]. Unknown shapes count as a full change."""
        if a is None or b is None or a.shape != b.shape:
            return 1.0
        return float(np.mean(np.abs(a - b)) / 255.0)

    # ---- consumption

    def latest_frame(self) -> Optional[VisionFrame]:
        if self._latest is None:
            return None
        if self._clock() - self._latest.received_at > self._stale_after:
            return None
        return self._latest

    def images_for_turn(self) -> List[dict]:
        """Image payload to attach to a user turn, in the format the agent expects."""
        frame = self.latest_frame()
        if frame is None:
            return []
        return [
            {"source": frame.source, "data": frame.data_url, "mime_type": "image/jpeg"}
        ]

    def should_comment(self) -> bool:
        """True when the scene changed enough and the commentary budget allows it."""
        frame = self.latest_frame()
        if frame is None:
            return False
        now = self._clock()
        if now - self._last_comment_at < self._cooldown:
            return False
        while self._comment_times and now - self._comment_times[0] > 60:
            self._comment_times.popleft()
        if len(self._comment_times) >= self._max_per_min:
            return False
        change = self._diff(self._last_commented_thumb, frame.thumb)
        return change >= self._diff_threshold

    def mark_commented(self) -> None:
        now = self._clock()
        self._last_comment_at = now
        self._comment_times.append(now)
        frame = self._latest
        self._last_commented_thumb = frame.thumb if frame is not None else None
        self.accumulated_change = 0.0

    def reset(self) -> None:
        self._latest = None
        self._last_commented_thumb = None
        self.accumulated_change = 0.0

    # ---- LLM tool

    def tools(self) -> List[LocalTool]:
        return [
            LocalTool(
                name="look_at_screen",
                description=(
                    "Get the most recent frame of the user's shared game screen or camera. "
                    "Use it when you need to see the current state before answering."
                ),
                input_schema={"properties": {}, "required": []},
                handler=self._tool_look,
            )
        ]

    async def _tool_look(self, args: dict) -> LocalToolResult:
        frame = self.latest_frame()
        if frame is None:
            return LocalToolResult(
                "No recent frame. Ask the user to start screen or camera sharing.",
                is_error=True,
            )
        header, _, b64 = frame.data_url.partition(",")
        mime = header[5:].split(";")[0] or "image/jpeg"
        return LocalToolResult(
            f"Latest {frame.source} frame.",
            images=[{"type": "image", "data": b64, "mimeType": mime}],
        )


def _to_thumb(thumb: Optional[Sequence[int]]) -> Optional[np.ndarray]:
    if thumb is None:
        return None
    try:
        arr = np.asarray(thumb, dtype=np.float32)
    except (TypeError, ValueError):
        return None
    if arr.ndim != 1 or not 16 <= arr.size <= 4096:
        return None
    return np.clip(arr, 0, 255)
