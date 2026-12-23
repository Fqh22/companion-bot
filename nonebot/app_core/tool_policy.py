"""[domain] 工具权限与执行策略契约（具体工具策略由各扩展在注册时声明）。"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class ToolPolicy:
    read_only: bool
    public: bool = False
    irreversible: bool = False


BUILTIN_POLICIES: dict[str, ToolPolicy] = {}

SIDE_EFFECT_TOOLS: frozenset[str] = frozenset()
IRREVERSIBLE: frozenset[str] = frozenset()
PUBLIC_TOOLS: frozenset[str] = frozenset()
READ_ONLY_TOOLS: frozenset[str] = frozenset()
RETRY_BLOCKED: frozenset[str] = frozenset()
