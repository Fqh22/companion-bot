"""[orchestration] 各通道共享的命令解析、状态查询和帮助。"""
from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Awaitable, Callable


@dataclass(frozen=True)
class CommandContext:
    session: str
    user_id: str = ""
    is_owner: bool = False
    args: str = ""


@dataclass(frozen=True)
class CommandSpec:
    name: str
    description: str
    handler: Callable[[CommandContext], Awaitable[str]]
    owner_only: bool = True


class CommandRegistry:
    def __init__(self) -> None:
        self._specs: dict[str, CommandSpec] = {}

    def register(self, spec: CommandSpec) -> None:
        self._specs[spec.name.strip().lower()] = spec

    def names(self) -> list[str]:
        return sorted(self._specs)

    @staticmethod
    def parse(text: str) -> tuple[str, str] | None:
        """`/mood 7` → (`mood`, `7`)；不是命令返回 None。"""
        t = (text or "").strip()
        if not t.startswith("/"):
            return None
        parts = t[1:].split(maxsplit=1)
        if not parts or t[1:2].isspace():
            return None
        return parts[0].lower(), parts[1] if len(parts) > 1 else ""

    async def dispatch(self, text: str, ctx: CommandContext) -> str | None:
        """返回 None 表示「不是命令」；返回 str 表示要发回去的内容。"""
        parsed = self.parse(text)
        if parsed is None:
            return None
        name, args = parsed
        spec = self._specs.get(name)
        if spec is None:
            return None
        if spec.owner_only and not ctx.is_owner:
            return "这条命令只有主人能用。"
        return await spec.handler(replace(ctx, args=args))


_BUILTINS = {
    "ping": "检查配置和运行状态",
    "help": "查看当前可用命令",
    "forget": "查找或忘掉记忆：/forget find:关键词 | mute:关键词 | derived:编号 | raw:消息号",
    "audit": "查看最近操作和待授权请求",
    "approve": "批准待授权的写操作：/approve <id>",
    "deny": "拒绝待授权的写操作：/deny <id>",
    "ext": "查看已加载的扩展与状态",
}


def ping_text(core) -> str:
    lines = [f"pong（{core.config_status()}）"]
    lines.extend(f"⚠️ {issue}" for issue in core.config_issues())
    return "\n".join(lines)


def help_text(core) -> str:
    entries = dict(_BUILTINS)
    entries.update((spec.name, spec.description) for spec in core.extensions.command_specs())
    return "\n".join(["【可用命令】", *(f"/{name} {desc}" for name, desc in sorted(entries.items()))])


def default_registry(core):
    registry = CommandRegistry()
    for spec in core.extensions.command_specs():
        registry.register(spec)
    for key, description in _BUILTINS.items():
        async def control(ctx, name=key):
            return await core.extensions.dispatch_command("/" + name + " " + ctx.args, ctx)
        registry.register(CommandSpec(key, description, control))
    return registry
