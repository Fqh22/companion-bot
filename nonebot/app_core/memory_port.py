"""[orchestration] Storage-independent memory types and protocol."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol

# 契约只声明**已实现**的类型。
# 声明了却返回空列表，调用方会以为「没有相关记忆」——这和 2026-11-05 的
# meme.find() 吞异常是同一类毛病：缺口无声。未实现的类型必须显式报错。
MEMORY_TYPES = ("fact", "profile", "knowledge", "task")
UNIMPLEMENTED_TYPES = ("mood",)


@dataclass(frozen=True)
class MemoryItem:
    """一条记忆的统一形状；存储可以各异，语义必须一致。"""

    type: str
    text: str
    ref: str = ""
    source: str = ""
    confidence: float = 1.0
    created: float = 0.0
    last_used: float = 0.0
    age_days: float | None = None
    expires: float | None = None
    supersedes: str | None = None
    # 存储相关的附加参数（session / topics / vec / range_key …）。
    # 契约只规定语义字段；具体后端需要的东西放这里，避免契约被某个存储绑架。
    payload: dict = field(default_factory=dict)


class MemoryPort(Protocol):
    async def recall(self, query: str, types: tuple[str, ...] = MEMORY_TYPES,
                     limit: int = 5, qv: list[float] | None = None,
                     touch: bool = True,
                     trace: list[dict] | None = None) -> list[MemoryItem]: ...

    async def remember(self, item: MemoryItem) -> str: ...

    async def forget(self, ref: str, type: str = "fact") -> bool: ...
