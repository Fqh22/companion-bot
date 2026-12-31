"""开源借鉴插件：core_memory（常驻上下文的自编辑工作内存块）。

借鉴自 Letta（原 MemGPT）的 Core Memory 设计：
- 用 4 个极简、人类可直接编辑的 Markdown 块（user / focus / style / threads）替代零散的画像、关系小抄与启发式状态机；
- 每块严格控字数上限，通过 before_prompt 钩子稳定注入上下文；
- 模型可通过 core_mem_update 显式更新（写操作受 /approve 与 audit.jsonl 约束，并自动留存快照）。

启用方式：在 config.yaml 的 extensions.enabled 中加入 "core_memory"。
"""
from __future__ import annotations

import json
import math
import os
import re
import time
import uuid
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


def _is_suppressed(text: str) -> bool:
    try:
        from app_core.storage import forget_policy
        return bool(forget_policy.is_suppressed(text=text))
    except Exception:  # noqa: BLE001
        return True


def _grams(s: str) -> set[str]:
    t = "".join(str(s or "").split())
    return {t[i:i + 2] for i in range(len(t) - 1)} if len(t) >= 2 else ({t} if t else set())


class _CoreMemoryStore:
    def __init__(self, data_dir: Path, max_chars: int, default_now_ttl: int) -> None:
        self.data_dir = Path(data_dir)
        self.max_chars = max_chars
        self.history_dir = self.data_dir / "snapshots"
        self.now_path = self.data_dir / "now.json"
        self.default_now_ttl = default_now_ttl

    def read(self, block: str) -> str:
        key = str(block or "").strip().lower()
        if key not in BLOCKS:
            return ""
        p = self.data_dir / f"{key}.md"
        return p.read_text(encoding="utf-8").strip() if p.exists() else ""

    def write(self, block: str, content: str) -> str:
        key = str(block or "").strip().lower()
        if key not in BLOCKS:
            return f"不支持的内存块：{block}（可选：{', '.join(BLOCKS)}）"
        text = str(content or "").strip()[:self.max_chars]
        p = self.data_dir / f"{key}.md"
        if p.exists():
            old = p.read_text(encoding="utf-8").strip()
            if old and old != text:
                self.history_dir.mkdir(parents=True, exist_ok=True)
                stamp = int(time.time() * 1000)
                snap = self.history_dir / f"{key}-{stamp}.md"
                n = 1
                while snap.exists():
                    snap = self.history_dir / f"{key}-{stamp}-{n}.md"
                    n += 1
                snap.write_text(old + "\n", encoding="utf-8")
        tmp = p.with_suffix(f".{uuid.uuid4().hex}.tmp")
        tmp.write_text(text + ("\n" if text else ""), encoding="utf-8")
        os.replace(tmp, p)
        return f"已更新核心内存块 [{key}]（{len(text)}/{self.max_chars} 字）。"

    def render_all(self) -> str:
        parts: list[str] = []
        for k, label in BLOCKS.items():
            val = self.read(k)
            if not val:
                continue
            kept_lines = [ln for ln in val.splitlines() if not ln.strip() or not _is_suppressed(ln)]
            filtered = "\n".join(kept_lines).strip()
            if filtered:
                parts.append(f"## {label}\n{filtered}")
        return "\n\n".join(parts)

    def append_bullet(self, block: str, line: str, *, max_line: int = 48) -> str:
        clean = " ".join(str(line or "").strip().lstrip("-·• ").split())[:max_line]
        if len(clean) < 2:
            return "内容太短，未添加。"
        if _is_suppressed(clean):
            return "该内容命中当前遗忘/禁提规则，未添加。"
        lines = [ln.strip() for ln in self.read(block).splitlines() if ln.strip()]
        g_new = _grams(clean)
        for ln in lines:
            if _is_suppressed(ln):
                continue
            bare = ln.lstrip("-·• ").strip()
            if clean in bare or bare in clean:
                return f"已有相近条目：{bare}"
            g_old = _grams(bare)
            if g_old and g_new and len(g_new & g_old) / len(g_new | g_old) >= 0.65:
                return f"已有相近条目：{bare}"
        lines.append(f"- {clean}")
        merged = "\n".join(lines)
        while len(merged) > self.max_chars and len(lines) > 1:
            lines.pop(0)
            merged = "\n".join(lines)
        return self.write(block, merged)

    def append_thread(self, line: str) -> str:
        return self.append_bullet("threads", line, max_line=48)

    def load_now_raw(self) -> list[dict]:
        if not self.now_path.exists():
            return []
        try:
            data = json.loads(self.now_path.read_text(encoding="utf-8"))
            return [x for x in data if isinstance(x, dict)] if isinstance(data, list) else []
        except Exception:  # noqa: BLE001
            return []

    def save_now(self, items: list[dict]) -> None:
        self.now_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.now_path.with_suffix(f".{uuid.uuid4().hex}.tmp")
        tmp.write_text(json.dumps(items[-_NOW_MAX:], ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, self.now_path)

    def active_now(self) -> list[dict]:
        now_ts = time.time()
        out: list[dict] = []
        for it in self.load_now_raw():
            text = str(it.get("text") or "").strip()
            try:
                exp = float(it.get("expires_at") or 0)
                stamp = float(it.get("ts") or now_ts)
                datetime.fromtimestamp(stamp)
            except (TypeError, OSError, OverflowError, ValueError):
                continue
            if not text or not math.isfinite(exp) or exp <= now_ts or _is_suppressed(text):
                continue
            out.append({"text": text, "ts": stamp, "expires_at": exp})
        return out[-_NOW_MAX:]

    def render_now(self) -> str:
        items = self.active_now()
        if not items:
            return ""
        lines = [f"- [{datetime.fromtimestamp(it['ts']).strftime('%H:%M')}] {it['text']}" for it in items]
        return "他近期随手分享的此刻片段（自然知晓即可，不必生硬复述）：\n" + "\n".join(lines)

    def prune_forgotten_now(self) -> None:
        raw = self.load_now_raw()
        if not raw:
            return
        kept = self.active_now()
        if len(kept) != len(raw):
            self.save_now(kept)

    def handle_cmd(self, arg: str) -> str:
        arg = arg.strip()
        if not arg or arg == "show":
            return self.render_all() or "核心内存块目前为空。用法：/coremem set <user|focus|style|threads> <内容>"
        if arg.startswith("clear "):
            return self.write(arg[6:].strip(), "")
        if arg.startswith("set "):
            blk, _, body = arg[4:].strip().partition(" ")
            if not blk or not body.strip():
                return "用法：/coremem set <user|focus|style|threads> <内容>"
            return self.write(blk, body)
        return "用法：/coremem [show | set <user|focus|style|threads> <内容> | clear <block>]"

    def handle_now_cmd(self, arg: str) -> str:
        arg = arg.strip()
        if not arg or arg == "show":
            items = self.active_now()
            if not items:
                return f"当前没有有效生活片段（默认 {self.default_now_ttl}h 自动淡出）。用法：/now [内容 | 48h:内容 | show | del <编号> | clear]"
            now_ts = time.time()
            lines = ["当前有效生活片段："]
            for idx, it in enumerate(items, 1):
                rem_h = max(0.1, (it["expires_at"] - now_ts) / 3600.0)
                hm = datetime.fromtimestamp(it["ts"]).strftime("%H:%M")
                lines.append(f"{idx}. [{hm}，剩 {rem_h:.1f}h] {it['text']}")
            return "\n".join(lines)
        if arg == "clear":
            self.save_now([])
            return "已清空此刻生活片段。"
        if arg.startswith("del "):
            raw_idx = arg[4:].strip()
            items = self.active_now()
            if not raw_idx.isdigit():
                return "用法：/now del <编号>"
            idx = int(raw_idx) - 1
            if idx < 0 or idx >= len(items):
                return f"编号超出范围（当前共 {len(items)} 条）。"
            removed = items.pop(idx)
            self.save_now(items)
            return f"已移除：{removed['text'][:60]}"
        ttl_hours = self.default_now_ttl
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
        items = self.active_now()
        items.append({"text": body, "ts": now_ts, "expires_at": now_ts + ttl_hours * 3600.0})
        self.save_now(items)
        return f"已记下此刻片段（{ttl_hours}h 后自动淡出）：{body}"

    def handle_corrections_cmd(self, arg: str) -> str:
        arg = arg.strip()
        if arg.startswith("add "):
            return self.append_bullet("style", arg[4:].strip(), max_line=48)
        if not arg or arg == "show":
            body = "\n".join(ln for ln in self.read("style").splitlines() if not _is_suppressed(ln))
            return f"相处边界与纠正规则：\n{body}" if body else "目前还没有记录纠正规则。用法：/corrections add <规则>"
        return "用法：/corrections [show | add <规则>]"


async def _judge_correction(core, store: _CoreMemoryStore, user_text: str, *, mid=0, session="") -> None:
    from app_core.host import audit
    from app_core.storage import forget_policy

    if forget_policy.is_suppressed(text=user_text, msg_ids=[mid]):
        return
    msgs = [
        {"role": "system", "content": (
            "判断用户这句话是不是在给出「以后长期生效的沟通/行为纠正规则」。"
            "一次性要求、情绪吐槽、玩笑都返回 keep=false。"
            '只输出 JSON：{"keep":true/false,"rule":"一句可执行规则，<=30字"}'
        )},
        {"role": "user", "content": user_text[:300]},
    ]
    if hasattr(core, "complete_summary"):
        res = await core.complete_summary(msgs, max_tokens=160)
    elif hasattr(core, "complete_raw"):
        res = await core.complete_raw(msgs, max_tokens=160, thinking=False, purpose="correction")
    else:
        return
    raw = res.get("content", "") if isinstance(res, dict) else str(res or "")
    m = re.search(r"\{[\s\S]*\}", raw)
    if not m:
        return
    data = json.loads(m.group(0))
    if not isinstance(data, dict) or not data.get("keep"):
        return
    rule = str(data.get("rule") or "").strip()
    if not rule or forget_policy.is_suppressed(text=rule) or forget_policy.is_suppressed(text=user_text, msg_ids=[mid]):
        return
    if store.append_bullet("style", rule, max_line=48).startswith("已更新"):
        audit.record("core_mem_update", target="style", status="done", actor="system", session=session)


def setup(ctx) -> None:
    from app_core.infra.extension_state import TextState
    from app_core.host import audit
    from app_core.host.tool_policy import ToolResult

    max_chars = int(ctx.config.get("max_block_chars", 400) or 400)
    default_now_ttl = max(1, min(168, int(ctx.config.get("now_ttl_hours", 24) or 24)))
    auto_correction = bool(ctx.config.get("auto_correction", True))
    store = _CoreMemoryStore(ctx.data_dir, max_chars, default_now_ttl)

    def sanitize(_name, raw):
        from app_core.storage import forget_policy
        return "".join(line for line in raw.splitlines(keepends=True)
                       if not forget_policy.is_suppressed(text=line, purge_only=True))

    ctx.persistent(TextState(ctx.data_dir, ("*.md", "snapshots/*.md"), sanitize))
    ctx.provide("core_memory", store)
    ctx.add_hook("before_prompt_stable", lambda tv: store.render_all() if tv.get("owner") else "")
    ctx.add_hook("before_prompt", lambda tv: store.render_now() if tv.get("owner") else "")
    ctx.add_hook("forgotten", lambda _view: store.prune_forgotten_now())

    def update_block(_core, args):
        content = (args or {}).get("content", "")
        if not content.strip() or _is_suppressed(content):
            return ToolResult("内容为空或命中遗忘规则，保留原有内存块。", status="failed")
        return store.write(args.get("block", ""), content)

    if bool(ctx.config.get("tools_enabled", True)):
        ctx.add_tool(
            "core_mem_update",
            "更新常驻核心内存块（user / focus / style / threads）。只在对方明确表达长期偏好、当前主线项目、沟通习惯变化或共同线头时调用，保持精炼。",
            {
                "type": "object",
                "properties": {
                    "block": {"type": "string", "enum": list(BLOCKS)},
                    "content": {"type": "string", "description": f"更新后的完整块内容（≤{max_chars} 字）"},
                },
                "required": ["block", "content"],
            },
            update_block,
            read_only=False,
        )

    async def _after_turn_correction(view: dict) -> None:
        if not auto_correction or not view.get("owner"):
            return
        user_text = str(view.get("user_text") or "").strip()
        if not user_text or user_text.startswith("/"):
            return
        if not _CORRECTION_RE.search(user_text) or _EPHEMERAL_RE.search(user_text):
            return
        if hasattr(ctx.core, "spawn_background"):
            if audit.write_needs_approval("core_mem_update", {"tools": ctx.tool_config}):
                return
            ctx.core.spawn_background(_judge_correction(
                ctx.core, store, user_text, mid=view.get("inbound_id", 0), session=view.get("session", "")))

    ctx.add_hook("after_turn", _after_turn_correction)
    ctx.add_command("coremem", "核心内存块：/coremem [show | set | clear]", lambda cctx: store.handle_cmd(cctx.args or ""))
    ctx.add_command("corrections", "查看或追加相处纠正规则：/corrections [show | add <规则>]", lambda cctx: store.handle_corrections_cmd(cctx.args or ""))
    ctx.add_command("now", "此刻生活片段（24h 淡出）：/now [内容 | 48h:内容 | show | del <编号> | clear]", lambda cctx: store.handle_now_cmd(cctx.args or ""), owner_only=True)
