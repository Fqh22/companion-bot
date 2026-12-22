"""heartbeat_ext 公共契约：信号数据结构、信号源协议、预留空位与注册表。"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Callable, Protocol

RESERVED_SLOTS: dict[str, str] = {
    "chat_followup": "随口提过的事次日轻回访",
    "weather_alert": "异常天气突变预警（大雨/骤降/大风）",
    "feed_watch": "精选博客 RSS / UP 主更新",
    "vps_health": "云端服务器磁盘/内存/服务异常哨兵",
    "watch_once": "一次性等待追踪（触发即销毁）",
    "countdown": "订阅续费与重要倒计时",
}


@dataclass(frozen=True)
class Signal:
    id: str
    source: str
    title: str
    summary: str
    ts: str = ""
    url: str = ""
    urgency: str = "normal"

    def __post_init__(self) -> None:
        object.__setattr__(self, "title", str(self.title or "").strip()[:140])
        object.__setattr__(self, "summary", str(self.summary or "").strip()[:900])
        object.__setattr__(self, "ts", str(self.ts or "").strip()[:40])
        object.__setattr__(self, "url", str(self.url or "").strip()[:300])
        urg = str(self.urgency or "normal").strip().lower()
        object.__setattr__(self, "urgency", urg if urg in ("low", "normal", "high") else "normal")


class SignalSource(Protocol):
    name: str

    async def collect(
        self,
        state: dict,
        *,
        now: datetime,
        force: bool = False,
    ) -> tuple[list[Signal], list[str]]:
        ...


SourceFactory = Callable[[dict, dict], SignalSource]
_REGISTRY: dict[str, SourceFactory] = {}


def register_source(name: str, factory: SourceFactory) -> None:
    key = str(name or "").strip().lower()
    if not key:
        raise ValueError("信号源名称不能为空")
    _REGISTRY[key] = factory


def get_source_factory(name: str) -> SourceFactory | None:
    return _REGISTRY.get(str(name or "").strip().lower())


def registered_source_names() -> list[str]:
    return sorted(_REGISTRY)
