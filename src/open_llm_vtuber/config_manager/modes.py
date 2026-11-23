# config_manager/modes.py
from typing import ClassVar, Dict, Literal

from pydantic import BaseModel, Field

from .i18n import Description, I18nMixin


class VisionSettings(BaseModel):
    max_fps: float = Field(2.0, gt=0, le=10)
    diff_threshold: float = Field(0.08, ge=0, le=1)
    commentary_cooldown_s: float = Field(12.0, ge=0)
    max_commentary_per_min: int = Field(3, ge=0, le=30)
    auto_commentary: bool = True


class TimerSettings(BaseModel):
    max_timers: int = Field(10, ge=1, le=50)
    max_seconds: int = Field(24 * 3600, ge=1)


class ModesConfig(I18nMixin):
    """Three-mode skill system: chat, game companion and cooking assistant."""

    enabled: bool = Field(False, alias="enabled")
    default_mode: Literal["chat", "game", "cook"] = Field("chat", alias="default_mode")
    vision: VisionSettings = Field(default_factory=VisionSettings, alias="vision")
    timers: TimerSettings = Field(default_factory=TimerSettings, alias="timers")

    DESCRIPTIONS: ClassVar[Dict[str, Description]] = {
        "enabled": Description(
            en="Enable chat/game/cook modes (needs an LLM with native tool calling)",
            zh="启用聊天/游戏/烹饪模式（需要支持原生工具调用的 LLM）",
        ),
        "default_mode": Description(
            en="Mode a new session starts in", zh="新会话的初始模式"
        ),
        "vision": Description(
            en="Screen/camera frame throttling", zh="屏幕/摄像头帧节流"
        ),
        "timers": Description(en="Cooking timer limits", zh="烹饪计时器限制"),
    }
