"""[orchestration] Extension API v1. Load trusted Python modules at startup.

Handlers receive a scoped data directory, explicit capabilities and turn events.
Worker timeouts stop waiting but cannot terminate an already running Python thread.
"""
from __future__ import annotations

import asyncio
import re
from typing import Protocol
import importlib.util
import inspect
import logging
import os
import sys
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable

from app_core import paths as _paths
from app_core.command_types import CommandContext, CommandSpec
from app_core.tool_policy import ToolPolicy

log = logging.getLogger("qqbot.extensions")

VALID_HOOKS = frozenset({"before_prompt_stable", "before_prompt", "after_turn",
                         "startup", "shutdown", "collect_context", "delivered", "forgotten"})
EVENT_API = 1
approved_call = ContextVar("approved_call", default=False)


@dataclass(frozen=True)
class ContextBlock:
    content: str
    priority: int = 50
    position: str = "dynamic"
    visibility: str = "owner"
    evidence: tuple[int, ...] = ()


class PersistentState(Protocol):
    """Handlers must be idempotent. Restore must respect current tombstones."""
    def export(self) -> dict: ...
    def restore(self, snapshot: dict) -> None: ...
    def forget(self, record: dict) -> None: ...
    def reconcile(self) -> None: ...


async def _invoke(fn, *args, timeout):
    async def run():
        result = fn(*args) if inspect.iscoroutinefunction(fn) else await asyncio.to_thread(fn, *args)
        return await result if inspect.isawaitable(result) else result
    return await asyncio.wait_for(run(), timeout)

DEFAULT_HOOK_TIMEOUT = 3.0


@dataclass(frozen=True)
class ExtensionTool:
    extension: str
    name: str
    spec: dict
    handler: Callable[..., Awaitable[Any] | Any]
    policy: ToolPolicy
    require_approval: bool | None = None
    timeout: float | None = None
    per_turn_cap: int | None = None


@dataclass(frozen=True)
class ExtensionJob:
    extension: str
    name: str
    hour: int
    minute: int
    window_minutes: int
    handler: Callable[..., Awaitable[Any] | Any]


@dataclass
class ExtensionRecord:
    name: str
    path: str
    tools: list[str] = field(default_factory=list)
    hooks: list[str] = field(default_factory=list)
    commands: list[str] = field(default_factory=list)
    jobs: list[str] = field(default_factory=list)


class ExtensionContext:
    """内核注入给单个插件的最小服务上下文。"""

    def __init__(self, manager: ExtensionManager, name: str, core: Any,
                 ext_cfg: dict, data_dir: Path) -> None:
        self._manager = manager
        self.name = name
        self.core = core
        self.config = dict(ext_cfg or {})
        self.data_dir = data_dir
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.logger = logging.getLogger(f"qqbot.ext.{name}")

    def provide(self, capability: str, provider, *, version: int = 1):
        if not capability or version < 1 or provider is None:
            raise ValueError("invalid capability")
        choices = self._manager.providers.setdefault((capability, version), {})
        if self.name in choices:
            raise ValueError(f"duplicate capability {capability}")
        choices[self.name] = provider

    def require(self, capability: str, *, version: int = 1):
        self._manager.dependencies.setdefault(self.name, set()).add((capability, version))

    def resolve(self, capability: str, *, version: int = 1):
        return self._manager.resolve(capability, version)

    def persistent(self, state: PersistentState):
        if not all(callable(getattr(state, key, None)) for key in ("export", "restore", "forget", "reconcile")):
            raise TypeError("incomplete persistent state adapter")
        self._manager.states[self.name] = state

    async def recent(self, session: str, limit: int = 6):
        if not self.core.is_owner(session):
            return []
        from app_core import forget_policy
        rows = await self.core.history(session, max_items=min(20, max(1, limit)))
        return [row for row in rows if not forget_policy.is_suppressed(text=row["content"])]

    async def complete(self, messages):
        return await asyncio.wait_for(self.core.complete(messages), timeout=30)

    def add_tool(
        self,
        name: str,
        description: str,
        parameters: dict | None,
        handler: Callable[..., Awaitable[Any] | Any],
        *,
        read_only: bool = True,
        public: bool = False,
        irreversible: bool = False,
        require_approval: bool | None = None,
        timeout: float | None = None,
        per_turn_cap: int | None = None,
    ) -> None:
        """注册一个 LLM 工具。写操作（read_only=False）自动纳入 /approve 与 audit.jsonl。

        require_approval:
        - None：跟随全局 tools.require_approval 配置；
        - False：允许自动写入（仍写入 audit.jsonl）；
        - True：无论全局配置如何都强制走 /approve。
        """
        tname = str(name or "").strip()
        if not tname:
            raise ValueError("扩展工具名不能为空")
        schema = {
            "type": "function",
            "function": {
                "name": tname,
                "description": str(description or tname),
                "parameters": parameters or {"type": "object", "properties": {}},
            },
        }
        policy = ToolPolicy(
            read_only=bool(read_only),
            public=bool(public),
            irreversible=bool(irreversible),
        )
        self._manager._register_tool(
            ExtensionTool(self.name, tname, schema, handler, policy,
                          require_approval=require_approval,
                          timeout=float(timeout) if timeout is not None else None,
                          per_turn_cap=int(per_turn_cap) if per_turn_cap is not None else None)
        )

    def add_hook(self, event: str, fn: Callable[..., Any]) -> None:
        """注册对话生命周期钩子：before_prompt_stable / before_prompt / after_turn。"""
        ev = str(event or "").strip()
        if ev not in VALID_HOOKS:
            raise ValueError(f"不支持的钩子事件：{ev}（可选：{', '.join(sorted(VALID_HOOKS))}）")
        self._manager._register_hook(self.name, ev, fn)

    def add_command(
        self,
        name: str,
        description: str,
        handler: Callable[[CommandContext], Awaitable[str] | str],
        *,
        owner_only: bool = True,
    ) -> None:
        """注册斜杠命令（QQ / 飞书 / 终端共用）。"""
        cname = str(name or "").strip().lstrip("/").lower()
        if not cname:
            raise ValueError("扩展命令名不能为空")

        async def _wrapped(ctx: CommandContext) -> str:
            res = await self._manager._call(self.name, handler, ctx, timeout=30)
            if inspect.isawaitable(res):
                res = await res
            return "" if res is None else str(res)

        self._manager._register_command(
            self.name,
            CommandSpec(cname, str(description or cname), _wrapped, owner_only=bool(owner_only)),
        )

    def add_job(
        self,
        name: str,
        hour: int,
        minute: int,
        handler: Callable[..., Any],
        *,
        window_minutes: int = 180,
    ) -> None:
        """注册每日定时任务（复用 chat.db job_runs 幂等抢占）。"""
        jname = str(name or "").strip()
        if not jname:
            raise ValueError("扩展定时任务名不能为空")
        full_name = f"ext:{self.name}:{jname}"
        self._manager._register_job(
            ExtensionJob(
                extension=self.name,
                name=full_name,
                hour=int(hour) % 24,
                minute=int(minute) % 60,
                window_minutes=max(1, int(window_minutes)),
                handler=handler,
            )
        )


class ExtensionManager:
    """微内核扩展注册表与运行时调度器。"""

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self._loaded: dict[str, ExtensionRecord] = {}
        self._errors: dict[str, str] = {}
        self._tools: dict[str, ExtensionTool] = {}
        self._hooks: dict[str, list[tuple[str, Callable[..., Any]]]] = {
            ev: [] for ev in VALID_HOOKS
        }
        self._commands: dict[str, tuple[str, CommandSpec]] = {}
        self._jobs: dict[str, ExtensionJob] = {}
        self._core: Any = None
        self.providers = {}
        self.selection = {}
        self.dependencies = {}
        self.states = {}
        self.failures = {}
        self.timeout = DEFAULT_HOOK_TIMEOUT

    def extensions_dir(self, ext_dir: Path | None = None) -> Path:
        if ext_dir is not None:
            return Path(ext_dir)
        env_dir = os.environ.get("QQBOT_EXTENSIONS_DIR", "").strip()
        if env_dir:
            return Path(env_dir)
        return Path(__file__).resolve().parents[1] / "extensions"

    def _register_tool(self, item: ExtensionTool) -> None:
        if item.name in self._tools:
            raise ValueError(f"duplicate registration: {item.name}")
        self._tools[item.name] = item
        rec = self._loaded.get(item.extension)
        if rec and item.name not in rec.tools:
            rec.tools.append(item.name)

    def _register_hook(self, ext_name: str, event: str, fn: Callable[..., Any]) -> None:
        self._hooks[event].append((ext_name, fn))
        rec = self._loaded.get(ext_name)
        if rec and event not in rec.hooks:
            rec.hooks.append(event)

    def _register_command(self, ext_name: str, spec: CommandSpec) -> None:
        if spec.name in self._commands:
            raise ValueError(f"duplicate registration: {spec.name}")
        self._commands[spec.name] = (ext_name, spec)
        rec = self._loaded.get(ext_name)
        if rec and spec.name not in rec.commands:
            rec.commands.append(spec.name)

    def _register_job(self, job: ExtensionJob) -> None:
        if job.name in self._jobs:
            raise ValueError(f"duplicate registration: {job.name}")
        self._jobs[job.name] = job
        rec = self._loaded.get(job.extension)
        if rec and job.name not in rec.jobs:
            rec.jobs.append(job.name)

    def _resolve_entry(self, base: Path, name: str) -> Path | None:
        pkg = base / name / "__init__.py"
        if pkg.is_file():
            return pkg
        single = base / f"{name}.py"
        if single.is_file():
            return single
        return None

    def load_all(self, core: Any, cfg: dict | None = None,
                 ext_dir: Path | None = None) -> list[str]:
        """按配置加载启用列表中的所有扩展（幂等，重复调用先清空再载入）。"""
        from app_core import config as _config

        self.reset()
        self._core = core
        full_cfg = cfg if cfg is not None else _config.load()
        ext_root = full_cfg.get("extensions") or {}
        enabled = [str(x).strip() for x in (ext_root.get("enabled") or []) if str(x).strip()]
        per_cfg = ext_root.get("config") or {}
        self.selection = dict(ext_root.get("providers") or {})
        self.timeout = max(0.01, float(ext_root.get("timeout_seconds", DEFAULT_HOOK_TIMEOUT)))
        if not enabled:
            return []

        base = self.extensions_dir(ext_dir)
        loaded_names: list[str] = []
        for name in dict.fromkeys(enabled):
            if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_-]*", name):
                self._errors[name] = "invalid extension name"
                continue
            entry = self._resolve_entry(base, name)
            if entry is None:
                msg = f"未找到入口（{base / name}）"
                self._errors[name] = msg
                log.warning("[ext] 跳过 %s：%s", name, msg)
                continue
            try:
                rec = ExtensionRecord(name=name, path=str(entry))
                self._loaded[name] = rec
                mod_name = f"companion_ext_{name}"
                spec = importlib.util.spec_from_file_location(
                    mod_name,
                    entry,
                    submodule_search_locations=[str(entry.parent)] if entry.name == "__init__.py" else None,
                )
                if spec is None or spec.loader is None:
                    raise ImportError(f"无法构造模块 spec：{entry}")
                mod = importlib.util.module_from_spec(spec)
                sys.modules[mod_name] = mod
                spec.loader.exec_module(mod)
                setup_fn = getattr(mod, "setup", None)
                if not callable(setup_fn):
                    raise AttributeError("扩展缺少可调用的 setup(ctx) 入口")
                data_dir = _paths.DATA / "extensions" / name
                ctx = ExtensionContext(self, name, core, per_cfg.get(name) or {}, data_dir)
                if getattr(mod, "API_VERSION", 1) != EVENT_API:
                    raise ValueError("unsupported extension API")
                setup_fn(ctx)
                loaded_names.append(name)
                log.info(
                    "[ext] 已加载 %s（tools=%d hooks=%d cmds=%d jobs=%d）",
                    name, len(rec.tools), len(rec.hooks), len(rec.commands), len(rec.jobs),
                )
            except Exception as e:  # noqa: BLE001
                self._loaded.pop(name, None)
                self._purge_partial(name)
                self._errors[name] = f"{type(e).__name__}: {e}"
                log.warning("[ext] 加载失败 %s：%s", name, e)
        while True:
            invalid = [name for name in loaded_names if any(
                self.resolve(*key) is None for key in self.dependencies.get(name, ()))]
            if not invalid:
                break
            for name in invalid:
                self._disable(name, "missing or ambiguous provider")
                loaded_names.remove(name)
            loaded_names = list(self._loaded)
        # Dependencies start before their consumers. Reject cycles rather than partially starting them.
        order = []
        pending = list(self._loaded)
        while pending:
            ready = []
            for consumer in pending:
                deps = self.dependencies.get(consumer, ())
                owners = {next(key for key, obj in self.providers[dep].items()
                               if obj is self.resolve(*dep)) for dep in deps}
                if owners.issubset(order):
                    ready.append(consumer)
            if not ready:
                for name in pending:
                    self._disable(name, "cyclic dependency")
                break
            for name in ready:
                pending.remove(name)
                order.append(name)
        for event in ("startup", "shutdown"):
            self._hooks[event].sort(key=lambda item: order.index(item[0]), reverse=event == "shutdown")
        return order

    def _disable(self, name, reason):
        self._errors[name] = reason
        self._loaded.pop(name, None)
        self._purge_partial(name)
        for consumer, requirements in list(self.dependencies.items()):
            if consumer in self._loaded and any(self.resolve(*key) is None for key in requirements):
                self._disable(consumer, "provider unavailable")

    def resolve(self, capability, version=1):
        choices = self.providers.get((capability, version), {})
        selected = self.selection.get(capability)
        if selected:
            return choices.get(selected)
        return next(iter(choices.values())) if len(choices) == 1 else None

    def health(self):
        return {name: self._errors.get(name) or self.failures.get(name, "ok")
                for name in self._loaded.keys() | self._errors.keys()}

    async def _call(self, name, fn, *args, timeout=None):
        try:
            return await _invoke(fn, *args, timeout=timeout or self.timeout)
        except Exception as exc:
            self.failures[name] = type(exc).__name__
            log.warning("[ext] %s: %s", name, type(exc).__name__)
            raise

    async def state_operation(self, operation, payload=None):
        if operation not in {"export", "restore", "forget", "reconcile"}:
            raise ValueError(operation)
        result = {}
        if operation == "restore" and payload.keys() - self.states.keys():
            raise ValueError("snapshot requires unavailable providers")
        for name, state in list(self.states.items()):
            if operation == "restore" and name not in payload:
                continue
            args = () if operation in ("export", "reconcile") else (
                payload[name] if operation == "restore" else payload,)
            try:
                result[name] = await self._call(name, getattr(state, operation), *args, timeout=30)
            except Exception as exc:
                if operation in ("export", "restore"):
                    raise
                self._disable(name, type(exc).__name__)
        return result

    async def emit(self, event, view, *, timeout=None):
        if event == "startup":
            await self.state_operation("reconcile")
        if event == "forgotten":
            await self.state_operation("forget", view)
        results = []
        for name, fn in list(self._hooks[event]):
            if name not in self._loaded:
                continue
            try:
                results.append((name, await self._call(name, fn, dict(view), timeout=timeout)))
            except Exception as exc:
                if event in ("startup", "forgotten"):
                    self._disable(name, type(exc).__name__)
        return results

    async def context(self, view, budget=4000):
        from app_core import forget_policy
        blocks = []
        for event in ("before_prompt_stable", "before_prompt", "collect_context"):
            for name, value in await self.emit(event, view):
                if isinstance(value, str):
                    value = ContextBlock(value, position="stable" if event.endswith("stable") else "dynamic",
                                         visibility="owner")
                for block in value if isinstance(value, (tuple, list)) else (value,):
                    if not isinstance(block, ContextBlock) or not isinstance(block.priority, int):
                        continue
                    if block.visibility != "public" and not view.get("owner"):
                        continue
                    if block.position not in ("stable", "dynamic") or not isinstance(block.content, str):
                        continue
                    try:
                        if forget_policy.is_suppressed(text=block.content, msg_ids=block.evidence):
                            continue
                    except Exception:
                        continue
                    blocks.append((name, block))
        sections = {"stable": [], "dynamic": []}
        seen = set()
        for name, block in sorted(blocks, key=lambda pair: -pair[1].priority):
            text = block.content.strip()
            line = f"[{name}] {text}"
            if text and text not in seen and len(line) + 1 <= budget:
                sections[block.position].append(line)
                budget -= len(line) + 1
                seen.add(text)
        return tuple("\n".join(section) for section in sections.values())

    def _purge_partial(self, ext_name: str) -> None:
        for choices in self.providers.values():
            choices.pop(ext_name, None)
        self.dependencies.pop(ext_name, None)
        self.states.pop(ext_name, None)
        for k in [k for k, v in self._tools.items() if v.extension == ext_name]:
            self._tools.pop(k, None)
        for ev in VALID_HOOKS:
            self._hooks[ev] = [(n, fn) for n, fn in self._hooks[ev] if n != ext_name]
        for k in [k for k, (n, _) in self._commands.items() if n == ext_name]:
            self._commands.pop(k, None)
        for k in [k for k, v in self._jobs.items() if v.extension == ext_name]:
            self._jobs.pop(k, None)

    # ---- 查询与策略视图 ----

    def tool_specs(self) -> list[dict]:
        return [item.spec for item in self._tools.values()]

    def get_tool(self, name: str) -> ExtensionTool | None:
        return self._tools.get(name)

    def side_effect_tools(self) -> frozenset[str]:
        return frozenset(k for k, v in self._tools.items() if not v.policy.read_only)

    def read_only_tools(self) -> frozenset[str]:
        return frozenset(k for k, v in self._tools.items() if v.policy.read_only)

    def public_tools(self) -> frozenset[str]:
        return frozenset(k for k, v in self._tools.items() if v.policy.public)

    def irreversible_tools(self) -> frozenset[str]:
        return frozenset(k for k, v in self._tools.items() if v.policy.irreversible)

    def command_specs(self) -> list[CommandSpec]:
        return [spec for _, spec in self._commands.values()]

    def get_command(self, name: str) -> CommandSpec | None:
        pair = self._commands.get(name.strip().lstrip("/").lower())
        return pair[1] if pair else None

    def jobs(self) -> list[ExtensionJob]:
        return list(self._jobs.values())

    def loaded(self) -> dict[str, ExtensionRecord]:
        return dict(self._loaded)

    def errors(self) -> dict[str, str]:
        return dict(self._errors)

    # ---- 运行时调用（全部带超时与异常隔离） ----

    async def call_tool(self, core: Any, name: str, args: dict, images: list[str] | None = None) -> str:
        item = self._tools.get(name)
        if item is None:
            raise KeyError(f"未注册的扩展工具：{name}")
        fn = item.handler
        sig = inspect.signature(fn)
        params = list(sig.parameters.values())
        args_in = (core, args, images if images is not None else []) if len(params) >= 3 else (
            (core, args) if len(params) == 2 else (args,))
        res = await self._call(item.extension, fn, *args_in, timeout=item.timeout or 30)
        return "" if res is None else str(res)

    async def run_before_prompt_stable(self, turn_view: dict, *, timeout: float = DEFAULT_HOOK_TIMEOUT) -> str:
        """执行所有 before_prompt_stable 钩子，返回注入历史之前稳定前缀区的上下文块。"""
        blocks: list[str] = []
        for ext_name, fn in list(self._hooks["before_prompt_stable"]):
            try:
                res = await self._call(ext_name, fn, dict(turn_view), timeout=timeout)
                text = str(res or "").strip()
                if text:
                    blocks.append(f"[常驻扩展:{ext_name}]\n{text}")
            except Exception as e:  # noqa: BLE001
                log.warning("[ext] %s.before_prompt_stable 失败：%s", ext_name, e)
        return "\n\n".join(blocks)

    async def run_before_prompt(self, turn_view: dict, *, timeout: float = DEFAULT_HOOK_TIMEOUT) -> str:
        """执行所有 before_prompt 钩子，返回拼接后的额外上下文块。"""
        blocks: list[str] = []
        for ext_name, fn in list(self._hooks["before_prompt"]):
            try:
                res = await self._call(ext_name, fn, dict(turn_view), timeout=timeout)
                text = str(res or "").strip()
                if text:
                    blocks.append(f"[扩展:{ext_name}]\n{text}")
            except Exception as e:  # noqa: BLE001
                log.warning("[ext] %s.before_prompt 失败：%s", ext_name, e)
        return "\n\n".join(blocks)

    async def run_after_turn(self, turn_view: dict, *, timeout: float = DEFAULT_HOOK_TIMEOUT) -> None:
        """执行所有 after_turn 钩子（失败只记日志，不影响回合提交）。"""
        for ext_name, fn in list(self._hooks["after_turn"]):
            try:
                await self._call(ext_name, fn, dict(turn_view), timeout=timeout)
            except Exception as e:  # noqa: BLE001
                log.warning("[ext] %s.after_turn 失败：%s", ext_name, e)

    async def run_job(self, job: ExtensionJob, core: Any, send=None) -> Any:
        fn = job.handler
        sig = inspect.signature(fn)
        params = list(sig.parameters.values())
        res = await self._call(job.extension, fn, *(core, send)[:len(params)], timeout=60)
        return res

    async def dispatch_command(self, text: str, ctx: CommandContext) -> str | None:
        from dataclasses import replace
        from app_core.command_types import CommandRegistry

        hit = CommandRegistry.parse(text)
        if hit is None:
            return None
        name, args = hit
        if name in ("approve", "deny", "forget", "ext") and getattr(self._core, "minimal", False):
            if not ctx.is_owner or not self._core.is_owner(ctx.session):
                return "这条命令只有主人能用。"
            return await self._core.control(name, args, ctx.session)
        spec = self.get_command(name)
        if spec is None:
            return None
        if spec.owner_only and not ctx.is_owner:
            return "这条命令只有主人能用。"
        try:
            return await spec.handler(replace(ctx, args=args))
        except Exception:
            return "扩展命令暂时不可用。"

    async def dispatch_text(self, text: str, *, session: str = "",
                            user_id: str = "", is_owner: bool = False) -> str | None:
        """供 QQ/飞书等通道插件按原始字符串分发扩展命令，避免插件层直接 import app_core.commands。"""
        ctx = CommandContext(session=session, user_id=user_id, is_owner=is_owner)
        return await self.dispatch_command(text, ctx)

    def status_text(self) -> str:
        lines: list[str] = []
        if not self._loaded and not self._errors:
            return "当前未启用任何扩展（在 config.yaml 的 extensions.enabled 中填入扩展名即可加载）。"
        if self._loaded:
            lines.append(f"已加载扩展（{len(self._loaded)}）：")
            for name, rec in self._loaded.items():
                parts = []
                if rec.tools:
                    parts.append("工具:" + ",".join(rec.tools))
                if rec.commands:
                    parts.append("命令:" + ",".join("/" + c for c in rec.commands))
                if rec.hooks:
                    parts.append("钩子:" + ",".join(rec.hooks))
                if rec.jobs:
                    parts.append("任务:" + str(len(rec.jobs)))
                parts.extend(f"{cap}@{version}" for (cap, version), choices in self.providers.items()
                             if name in choices)
                if name in self.failures:
                    parts.append("最近异常 " + self.failures[name])
                detail = "｜".join(parts) if parts else "无注册项"
                lines.append(f"· {name}（{detail}）")
        if self._errors:
            lines.append("加载失败：")
            for name, err in self._errors.items():
                lines.append(f"· {name}：{err}")
        return "\n".join(lines)


manager = ExtensionManager()
