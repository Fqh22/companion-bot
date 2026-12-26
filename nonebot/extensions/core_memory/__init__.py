"""开源借鉴插件：core_memory（常驻上下文的自编辑工作内存块）。

借鉴自 Letta（原 MemGPT）的 Core Memory 设计：
- 用 3 个极简、人类可直接编辑的 Markdown 块（user / focus / style）替代零散的画像、关系小抄与启发式状态机；
- 每块严格控字数上限，通过 before_prompt 钩子稳定注入上下文；
- 模型可通过 core_mem_update 显式更新（写操作受 /approve 与 audit.jsonl 约束，并自动留存快照）。

启用方式：在 config.yaml 的 extensions.enabled 中加入 "core_memory"。
"""
from __future__ import annotations

import json
import os
import re
import time
from datetime import datetime
from pathlib import Path

_CORRECTION_RE = re.compile(
    r"以后(?:别|不要|不用|少|记得|直接)|下次(?:别|不要|不用|直接)"
    r"|别(?:再|老|总是|太)(?:啰嗦|反问|追问|客套|长篇大论|说教|废话)"
    r"|不要(?:每次都|总|老|再)"
)
_EPHEMERAL_RE = re.compile(
    r"开玩笑|逗你|闹着玩|说着玩|这轮先|这次先|今天就先|刚才那题|这道题"
)

_NOW_MAX = 5
_TTL_RE = re.compile(r"^(\d{1,3})h[:：]\s*(.+)$", re.S)

BLOCKS = {
    "user": "关于他（长期偏好与背景）",
    "focus": "近期在忙的事（活跃项目与目标）",
    "style": "平时相处的默契（表达节奏与习惯）",
    "threads": "共同线头与它的视角（聊到一半的话题、共同梗、未完的好奇心）",
}


def setup(ctx) -> None:
    max_chars = int(ctx.config.get("max_block_chars", 400) or 400)
    history_dir = ctx.data_dir / "snapshots"

    from app_core.infra.extension_state import TextState

    def sanitize(name, raw):
        from app_core.storage import forget_policy
        return "".join(line for line in raw.splitlines(keepends=True)
                       if not forget_policy.is_suppressed(text=line, purge_only=True))

    ctx.persistent(TextState(ctx.data_dir, ("*.md", "snapshots/*.md"), sanitize))

    def _is_suppressed(text: str) -> bool:
        try:
            from app_core.storage import forget_policy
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

    # 2. LLM 工具（默认启用，可设 tools_enabled: false 实现零工具纯聊天）
    if bool(ctx.config.get("tools_enabled", True)):
        ctx.add_tool(
            "core_mem_update",
            "更新常驻核心内存块（user / focus / style）。只在对方明确表达长期偏好、当前主线项目或沟通习惯变化时调用，保持精炼。",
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

    def _append_bullet(block: str, line: str, *, max_line: int = 48) -> str:
        clean = " ".join(str(line or "").strip().lstrip("-·• ").split())[:max_line]
        if len(clean) < 2:
            return "内容太短，未添加。"
        cur = _read(block)
        lines = [ln.strip() for ln in cur.splitlines() if ln.strip()]
        g_new = _grams(clean)
        for ln in lines:
            bare = ln.lstrip("-·• ").strip()
            if clean in bare or bare in clean:
                return f"已有相近条目：{bare}"
            g_old = _grams(bare)
            if g_old and g_new and len(g_new & g_old) / len(g_new | g_old) >= 0.65:
                return f"已有相近条目：{bare}"
        lines.append(f"- {clean}")
        merged = "\n".join(lines)
        if len(merged) > max_chars:
            while len(merged) > max_chars and len(lines) > 1:
                lines.pop(0)
                merged = "\n".join(lines)
        return _write(block, merged)

    def _append_style_rule(rule: str) -> str:
        return _append_bullet("style", rule, max_line=48)

    class _CoreMemoryPort:
        def read(self, block: str) -> str:
            key = str(block or "").strip().lower()
            return _read(key) if key in BLOCKS else ""

        def write(self, block: str, content: str) -> str:
            return _write(block, content)

        def append_thread(self, line: str) -> str:
            return _append_bullet("threads", line, max_line=48)

    ctx.provide("core_memory", _CoreMemoryPort())

    # 4. 轻量同在感 /now（24h 默认自动淡出，零新增 LLM 工具，不进 TextState 但受遗忘约束）
    now_path = ctx.data_dir / "now.json"
    default_now_ttl = max(1, min(168, int(ctx.config.get("now_ttl_hours", 24) or 24)))

    def _load_now_raw() -> list[dict]:
        if not now_path.exists():
            return []
        try:
            data = json.loads(now_path.read_text(encoding="utf-8"))
            return [x for x in data if isinstance(x, dict)] if isinstance(data, list) else []
        except Exception:  # noqa: BLE001
            return []

    def _save_now(items: list[dict]) -> None:
        now_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = now_path.with_name(now_path.name + ".tmp")
        tmp.write_text(json.dumps(items[-_NOW_MAX:], ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, now_path)

    def _active_now() -> list[dict]:
        now_ts = time.time()
        out: list[dict] = []
        for it in _load_now_raw():
            text = str(it.get("text") or "").strip()
            exp = float(it.get("expires_at") or 0)
            if not text or exp <= now_ts:
                continue
            if _is_suppressed(text):
                continue
            out.append({"text": text, "ts": float(it.get("ts") or now_ts), "expires_at": exp})
        return out[-_NOW_MAX:]

    def _before_prompt_now(tv: dict) -> str:
        if not tv.get("owner"):
            return ""
        items = _active_now()
        if not items:
            return ""
        lines = []
        for it in items:
            hm = datetime.fromtimestamp(it["ts"]).strftime("%H:%M")
            lines.append(f"- [{hm}] {it['text']}")
        return "他近期随手分享的此刻片段（自然知晓即可，不必生硬复述）：\n" + "\n".join(lines)

    def _on_forgotten_now(_view: dict) -> None:
        raw = _load_now_raw()
        if not raw:
            return
        now_ts = time.time()
        kept = [
            it for it in raw
            if float(it.get("expires_at") or 0) > now_ts
            and str(it.get("text") or "").strip()
            and not _is_suppressed(str(it.get("text") or ""))
        ]
        if len(kept) != len(raw):
            _save_now(kept)

    async def _cmd_now(cctx) -> str:
        arg = str(cctx.args or "").strip()
        if not arg or arg == "show":
            items = _active_now()
            if not items:
                return f"当前没有有效生活片段（默认 {default_now_ttl}h 自动淡出）。用法：/now [内容 | 48h:内容 | show | del <编号> | clear]"
            now_ts = time.time()
            lines = ["当前有效生活片段："]
            for idx, it in enumerate(items, 1):
                rem_h = max(0.1, (it["expires_at"] - now_ts) / 3600.0)
                hm = datetime.fromtimestamp(it["ts"]).strftime("%H:%M")
                lines.append(f"{idx}. [{hm}，剩 {rem_h:.1f}h] {it['text']}")
            return "\n".join(lines)
        if arg == "clear":
            _save_now([])
            return "已清空此刻生活片段。"
        if arg.startswith("del "):
            raw_idx = arg[4:].strip()
            items = _active_now()
            if not raw_idx.isdigit():
                return "用法：/now del <编号>"
            idx = int(raw_idx) - 1
            if idx < 0 or idx >= len(items):
                return f"编号超出范围（当前共 {len(items)} 条）。"
            removed = items.pop(idx)
            _save_now(items)
            return f"已移除：{removed['text'][:60]}"
        ttl_hours = default_now_ttl
        body = arg
        m = _TTL_RE.match(arg)
        if m:
            ttl_hours = max(1, min(168, int(m.group(1))))
            body = m.group(2).strip()
        body = " ".join(body.split())[:160]
        if not body:
            return "内容为空，未记录。"
        if _is_suppressed(body):
            return "该内容命中当前遗忘/禁提规则，未记录。"
        now_ts = time.time()
        items = _active_now()
        items.append({"text": body, "ts": now_ts, "expires_at": now_ts + ttl_hours * 3600.0})
        _save_now(items)
        return f"已记下此刻片段（{ttl_hours}h 后自动淡出）：{body}"

    auto_correction = bool(ctx.config.get("auto_correction", True))

    async def _judge_correction(user_text: str) -> None:
        from app_core.storage import forget_policy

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

    ctx.add_hook("before_prompt", _before_prompt_now)
    ctx.add_hook("after_turn", _after_turn_correction)
    ctx.add_hook("forgotten", _on_forgotten_now)
    ctx.add_command("corrections", "查看或追加相处纠正规则：/corrections [show | add <规则>]", _cmd_corrections)
    ctx.add_command("now", "此刻生活片段（24h 淡出）：/now [内容 | 48h:内容 | show | del <编号> | clear]", _cmd_now, owner_only=True)
