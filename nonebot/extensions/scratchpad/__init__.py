"""示例扩展：scratchpad（极简随手记）。

演示把任意外部功能改造成插件所需的全部 4 个钩子：
- add_tool：给模型提供读/写随手记工具（写工具自动受 /approve 与 audit.jsonl 约束）
- add_hook：before_prompt 按需把置顶备忘注入上下文；after_turn 记录使用计数
- add_command：/scratch 查看、添加或清空随手记（QQ / 飞书 / 终端自动生效）
- add_job：每日自动清理过期条目

启用方式：在 config.yaml 的 extensions.enabled 里加入 "scratchpad"。
"""
from __future__ import annotations

import json
import time
from pathlib import Path


def _load(path: Path) -> list[dict]:
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except Exception:  # noqa: BLE001
        return []


def _save(path: Path, items: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(items, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def setup(ctx) -> None:
    store = ctx.data_dir / "items.json"
    max_items = int(ctx.config.get("max_items", 20) or 20)
    ttl_days = int(ctx.config.get("ttl_days", 14) or 14)

    def _add_item(text: str, pinned: bool = False) -> str:
        body = str(text or "").strip()
        if not body:
            return "内容为空，未保存。"
        items = _load(store)
        items.append({"text": body[:300], "pinned": bool(pinned), "ts": time.time()})
        items = items[-max_items:]
        _save(store, items)
        return f"已记下（共 {len(items)} 条）：{body[:80]}"

    def _list_items() -> str:
        items = _load(store)
        if not items:
            return "随手记目前是空的。"
        return "\n".join(
            f"{i + 1}. {'[置顶] ' if it.get('pinned') else ''}{it.get('text', '')}"
            for i, it in enumerate(items)
        )

    # 1. LLM 工具（读 + 写）
    ctx.add_tool(
        "scratch_read",
        "读取当前随手记里的临时备忘列表。",
        {"type": "object", "properties": {}},
        lambda core, args: _list_items(),
        read_only=True,
    )
    ctx.add_tool(
        "scratch_add",
        "把一条短期备忘写入随手记（可置顶）。",
        {
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": "要记下的内容"},
                "pinned": {"type": "boolean", "description": "是否置顶注入后续对话"},
            },
            "required": ["text"],
        },
        lambda core, args: _add_item(args.get("text", ""), bool(args.get("pinned", False))),
        read_only=False,
    )

    # 2. 对话生命周期钩子
    def _before_prompt(turn_view: dict) -> str:
        if not turn_view.get("owner"):
            return ""
        pinned = [it["text"] for it in _load(store) if it.get("pinned") and it.get("text")]
        if not pinned:
            return ""
        return "置顶随手记：\n" + "\n".join(f"- {t}" for t in pinned[-5:])

    ctx.add_hook("before_prompt", _before_prompt)

    # 3. 斜杠命令（/scratch）
    async def _cmd(cctx) -> str:
        arg = (cctx.args or "").strip()
        if not arg:
            return _list_items()
        if arg == "clear":
            _save(store, [])
            return "已清空随手记。"
        if arg.startswith("pin "):
            return _add_item(arg[4:], pinned=True)
        return _add_item(arg, pinned=False)

    ctx.add_command("scratch", "随手记：/scratch [内容 | pin 内容 | clear]", _cmd)

    # 4. 定时任务（每天 04:40 清理过期非置顶条目）
    def _prune(core, send=None) -> None:
        cutoff = time.time() - ttl_days * 86400
        items = _load(store)
        kept = [it for it in items if it.get("pinned") or float(it.get("ts") or 0) >= cutoff]
        if len(kept) != len(items):
            _save(store, kept)
            ctx.logger.info("清理过期随手记 %d 条", len(items) - len(kept))

    ctx.add_job("prune", 4, 40, _prune)
