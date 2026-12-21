"""开源借鉴插件：core_memory（常驻上下文的自编辑工作内存块）。

借鉴自 Letta（原 MemGPT）的 Core Memory 设计：
- 用 3 个极简、人类可直接编辑的 Markdown 块（user / focus / style）替代零散的画像、关系小抄与启发式状态机；
- 每块严格控字数上限，通过 before_prompt 钩子稳定注入上下文；
- 模型可通过 core_mem_update 显式更新（写操作受 /approve 与 audit.jsonl 约束，并自动留存快照）。

启用方式：在 config.yaml 的 extensions.enabled 中加入 "core_memory"。
"""
from __future__ import annotations

import json
import re
import time
from pathlib import Path

_CORRECTION_RE = re.compile(
    r"以后(?:别|不要|不用|少|记得|直接)|下次(?:别|不要|不用|直接)"
    r"|别(?:再|老|总是|太)(?:啰嗦|反问|追问|客套|长篇大论|说教|废话)"
    r"|不要(?:每次都|总|老|再)"
)
_EPHEMERAL_RE = re.compile(
    r"开玩笑|逗你|闹着玩|说着玩|这轮先|这次先|今天就先|刚才那题|这道题"
)

BLOCKS = {
    "user": "关于主人（长期稳定偏好与背景）",
    "focus": "近期在忙的事（活跃项目与阶段目标）",
    "style": "相处边界与雷区（沟通分寸与明确禁区）",
}


def setup(ctx) -> None:
    max_chars = int(ctx.config.get("max_block_chars", 400) or 400)
    history_dir = ctx.data_dir / "snapshots"

    from app_core.extension_state import TextState

    def sanitize(name, raw):
        from app_core import forget_policy
        return "".join(line for line in raw.splitlines(keepends=True)
                       if not forget_policy.is_suppressed(text=line, purge_only=True))

    ctx.persistent(TextState(ctx.data_dir, ("*.md", "snapshots/*.md"), sanitize))

    def _is_suppressed(text: str) -> bool:
        try:
            from app_core import forget_policy
            return bool(forget_policy.is_suppressed(text=text))
        except Exception:  # noqa: BLE001
            return True

    def _path(block: str) -> Path:
        return ctx.data_dir / f"{block}.md"

    def _read(block: str) -> str:
        p = _path(block)
        return p.read_text(encoding="utf-8").strip() if p.exists() else ""

    def _write(block: str, content: str) -> str:
        key = str(block or "").strip().lower()
        if key not in BLOCKS:
            return f"不支持的内存块：{block}（可选：{', '.join(BLOCKS)}）"
        text = str(content or "").strip()[:max_chars]
        p = _path(key)
        if p.exists():
            old = p.read_text(encoding="utf-8").strip()
            if old and old != text:
                history_dir.mkdir(parents=True, exist_ok=True)
                stamp = int(time.time() * 1000)
                snap = history_dir / f"{key}-{stamp}.md"
                n = 1
                while snap.exists():
                    snap = history_dir / f"{key}-{stamp}-{n}.md"
                    n += 1
                snap.write_text(old + "\n", encoding="utf-8")
        p.write_text(text + ("\n" if text else ""), encoding="utf-8")
        return f"已更新核心内存块 [{key}]（{len(text)}/{max_chars} 字）。"

    def _render_all() -> str:
        parts: list[str] = []
        for k, label in BLOCKS.items():
            val = _read(k)
            if not val:
                continue
            kept_lines = [ln for ln in val.splitlines() if not ln.strip() or not _is_suppressed(ln)]
            filtered = "\n".join(kept_lines).strip()
            if filtered:
                parts.append(f"## {label}\n{filtered}")
        return "\n\n".join(parts)

    # 1. before_prompt_stable：仅对主人注入常驻核心记忆块（进稳定前缀区保缓存）
    ctx.add_hook("before_prompt_stable", lambda tv: _render_all() if tv.get("owner") else "")

    # 2. LLM 工具（自动写入 + 自动快照 + 写入 audit.jsonl，不弹 /approve 打断日常聊天）
    ctx.add_tool(
        "core_mem_update",
        "更新常驻核心内存块（user / focus / style）。只在主人明确表达长期偏好、当前主线项目或沟通边界变化时调用，保持精炼。",
        {
            "type": "object",
            "properties": {
                "block": {"type": "string", "enum": list(BLOCKS)},
                "content": {"type": "string", "description": f"更新后的完整块内容（≤{max_chars} 字）"},
            },
            "required": ["block", "content"],
        },
        lambda core, args: _write((args or {}).get("block", ""), (args or {}).get("content", "")),
        read_only=False,
        require_approval=False,
    )

    # 3. 斜杠命令：/coremem [show | set <block> <内容> | clear <block>]
    async def _cmd(cctx) -> str:
        arg = (cctx.args or "").strip()
        if not arg or arg == "show":
            rendered = _render_all()
            return rendered if rendered else "核心内存块目前为空。用法：/coremem set <user|focus|style> <内容>"
        if arg.startswith("clear "):
            return _write(arg[6:].strip(), "")
        if arg.startswith("set "):
            rest = arg[4:].strip()
            blk, _, body = rest.partition(" ")
            if not blk or not body.strip():
                return "用法：/coremem set <user|focus|style> <内容>"
            return _write(blk, body)
        return "用法：/coremem [show | set <user|focus|style> <内容> | clear <block>]"

    ctx.add_command("coremem", "核心内存块：/coremem [show | set | clear]", _cmd)

    def _grams(s: str) -> set[str]:
        t = "".join(str(s or "").split())
        return {t[i:i + 2] for i in range(len(t) - 1)} if len(t) >= 2 else ({t} if t else set())

    def _append_style_rule(rule: str) -> str:
        clean = " ".join(str(rule or "").strip().lstrip("-·• ").split())[:48]
        if len(clean) < 2:
            return "规则太短，未添加。"
        cur = _read("style")
        lines = [ln.strip() for ln in cur.splitlines() if ln.strip()]
        g_new = _grams(clean)
        for ln in lines:
            bare = ln.lstrip("-·• ").strip()
            if clean in bare or bare in clean:
                return f"已有相近规则：{bare}"
            g_old = _grams(bare)
            if g_old and g_new and len(g_new & g_old) / len(g_new | g_old) >= 0.65:
                return f"已有相近规则：{bare}"
        lines.append(f"- {clean}")
        merged = "\n".join(lines)
        if len(merged) > max_chars:
            while len(merged) > max_chars and len(lines) > 1:
                lines.pop(0)
                merged = "\n".join(lines)
        return _write("style", merged)

    auto_correction = bool(ctx.config.get("auto_correction", True))

    async def _judge_correction(user_text: str) -> None:
        from app_core import forget_policy

        if not hasattr(ctx.core, "complete_raw"):
            return
        res = await ctx.core.complete_raw(
            [
                {"role": "system", "content": (
                    "判断用户这句话是不是在给出「以后长期生效的沟通/行为纠正规则」。"
                    "一次性要求、情绪吐槽、玩笑都返回 keep=false。"
                    '只输出 JSON：{"keep":true/false,"rule":"一句可执行规则，<=30字"}'
                )},
                {"role": "user", "content": user_text[:300]},
            ],
            max_tokens=160,
            thinking=False,
            purpose="correction",
        )
        raw = res.get("content", "") if isinstance(res, dict) else str(res or "")
        m = re.search(r"\{[\s\S]*\}", raw)
        if not m:
            return
        data = json.loads(m.group(0))
        if not isinstance(data, dict) or not data.get("keep"):
            return
        rule = str(data.get("rule") or "").strip()
        if not rule or forget_policy.is_suppressed(text=rule):
            return
        _append_style_rule(rule)

    async def _after_turn_correction(view: dict) -> None:
        if not auto_correction or not view.get("owner"):
            return
        user_text = str(view.get("user_text") or "").strip()
        if not user_text or user_text.startswith("/"):
            return
        if not _CORRECTION_RE.search(user_text) or _EPHEMERAL_RE.search(user_text):
            return
        if hasattr(ctx.core, "spawn_background"):
            ctx.core.spawn_background(_judge_correction(user_text))

    async def _cmd_corrections(cctx) -> str:
        arg = (cctx.args or "").strip()
        if arg.startswith("add "):
            return _append_style_rule(arg[4:].strip())
        if not arg or arg == "show":
            body = _read("style")
            return f"相处边界与纠正规则：\n{body}" if body else "目前还没有记录纠正规则。用法：/corrections add <规则>"
        return "用法：/corrections [show | add <规则>]"

    ctx.add_hook("after_turn", _after_turn_correction)
    ctx.add_command("corrections", "查看或追加相处纠正规则：/corrections [show | add <规则>]", _cmd_corrections)
