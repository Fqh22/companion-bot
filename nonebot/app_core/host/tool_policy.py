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


class ToolResult(str):
    """工具可返回普通文字，或另带可审计的对象编号和执行状态。"""

    def __new__(cls, message, *, target="", status="done"):
        if status not in ("done", "failed", "unknown"):
            raise ValueError("invalid tool status")
        result = super().__new__(cls, message)
        result.target = target
        result.status = status
        return result


def valid_arguments(spec: dict, args: dict) -> bool:
    """检查已声明的必需字段和基本类型，避免缺参数被写工具当成清空请求。"""
    if not isinstance(args, dict):
        return False
    schema = spec.get("function", {}).get("parameters") or {}
    if not all(key in args for key in schema.get("required", ())):
        return False
    types = {"string": (str,), "number": (int, float), "integer": (int,), "boolean": (bool,),
             "array": (list,), "object": (dict,), "null": (type(None),)}
    for key, rule in (schema.get("properties") or {}).items():
        if key not in args or not isinstance(rule, dict):
            continue
        value = args[key]
        kind = rule.get("type")
        if isinstance(kind, str) and kind in types and type(value) not in types[kind]:
            return False
        if "enum" in rule and value not in rule["enum"]:
            return False
    return schema.get("additionalProperties") is not False or args.keys() <= schema.get("properties", {}).keys()
