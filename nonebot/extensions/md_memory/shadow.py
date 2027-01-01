"""记忆影子评估、短期提及冷却与极简主题索引。"""
from __future__ import annotations

import asyncio
import json
import os
import time
from collections import Counter
from pathlib import Path
from typing import Any
from uuid import uuid4

from extensions.md_memory.idle_stager import IdleStager, _atomic_write_json
from extensions.md_memory.policy import Decision, choose, choose_with_llm, terms

__all__ = [
    "CooldownTracker", "IdleStager", "collect_candidates", "collect_recent",
    "evaluate_shadow", "parse_recall_mode", "redact_shadow", "render_decision",
    "render_topic_index", "run_recall_hook", "summarize_shadow",
]

_SHADOW_NAME = "recall_shadow.jsonl"
_COOLDOWN_NAME = "mention_cooldown.json"


def parse_recall_mode(raw: Any) -> str:
    if raw is True:
        return "live"
    if raw is False or raw is None:
        return "off"
    mode = str(raw).strip().lower()
    return mode if mode in ("off", "shadow", "live") else "off"


def _active_inbound_id() -> int:
    try:
        from app_core.runtime import ACTIVE_INBOUND_ID
        return int(ACTIVE_INBOUND_ID.get() or 0)
    except Exception:  # noqa: BLE001
        return 0


def _note_is_suppressed(store: Any, ref: str) -> bool:
    if store is None or not ref:
        return False
    p = store._note_path(ref)
    if p is None or not p.exists():
        return False
    try:
        from extensions.md_memory import _is_suppressed
        meta, body = store._load(p)
        if not meta:
            return False
        return bool(_is_suppressed(meta, str(meta.get("id") or p.stem), body))
    except Exception:  # noqa: BLE001
        return False


class CooldownTracker:
    """记录近期已显式提及的记忆编号，避免短时间内反复翻旧账。"""

    def __init__(self, data_dir: Path, ttl_hours: float = 48.0) -> None:
        self.path = Path(data_dir) / _COOLDOWN_NAME
        self.ttl_seconds = max(0.0, float(ttl_hours) * 3600.0)

    def _load(self) -> dict[str, float]:
        if not self.path.exists():
            return {}
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            return {}
        out: dict[str, float] = {}
        for k, v in (raw.items() if isinstance(raw, dict) else ()):
            try:
                out[str(k)] = float(v)
            except (TypeError, ValueError):
                continue
        return out

    def active_refs(self, now_ts: float | None = None) -> set[str]:
        if self.ttl_seconds <= 0:
            return set()
        now = time.time() if now_ts is None else float(now_ts)
        return {r for r, ts in self._load().items() if r and ts <= now + 60 and (now - ts) < self.ttl_seconds}

    def touch(self, ref: str, now_ts: float | None = None) -> None:
        rid = str(ref or "").strip()
        if not rid or self.ttl_seconds <= 0:
            return
        now = time.time() if now_ts is None else float(now_ts)
        data = {k: v for k, v in self._load().items() if k and v <= now + 60 and (now - v) < self.ttl_seconds}
        data[rid] = now
        _atomic_write_json(self.path, data)

    def prune_suppressed(self, store: Any = None) -> None:
        from app_core.storage import forget_policy

        data = self._load()
        if not data:
            return
        kept = {
            k: v for k, v in data.items()
            if not forget_policy.is_suppressed(doc_id=k) and not _note_is_suppressed(store, k)
        }
        if len(kept) != len(data):
            if kept:
                _atomic_write_json(self.path, kept)
            else:
                self.path.unlink(missing_ok=True)


async def collect_recent(ctx: Any, session: str, user_text: str) -> list[str]:
    if not session or not hasattr(ctx.core, "history"):
        return []
    cur_mid = _active_inbound_id()
    try:
        rows = await ctx.core.history(session, max_items=10, max_chars=1200)
        recent: list[str] = []
        for r in rows:
            if r.get("role") != "user":
                continue
            if cur_mid > 0 and int(r.get("id") or 0) >= cur_mid:
                continue
            text = str(r.get("content") or "").strip()
            if text:
                recent.append(text)
        if cur_mid == 0 and recent and recent[-1] == user_text:
            recent.pop()
        return recent[-6:]
    except Exception:  # noqa: BLE001
        return []


async def collect_candidates(
    store: Any, user_text: str, recent: list[str], *, window_anchor: int = 0,
) -> list[Any]:
    from app_core.storage.memory_port import MemoryItem

    found_ids: set[str] = set()
    for part in [user_text, *recent]:
        words = sorted(terms(part))
        for offset in range(0, len(words), 6):
            q = " ".join(words[offset:offset + 6])
            if not q:
                continue
            for hit in await asyncio.to_thread(store.search, q, limit=5):
                found_ids.add(str(hit["id"]))
    if not found_ids:
        return []
    matched_items = await asyncio.to_thread(store.get_items, sorted(found_ids))
    out: list[Any] = []
    for it in matched_items:
        src_ids = [int(x) for x in (it.get("source_msg_ids") or ()) if str(x).isdigit()]
        if window_anchor > 0 and src_ids and min(src_ids) >= window_anchor:
            continue
        out.append(MemoryItem(
            type="profile" if it.get("kind") == "habit" else "fact",
            text=f"{it['title']}：{it['body']}" if it["title"] and it["title"] not in it["body"] else it["body"],
            ref=it["id"],
            confidence=it["confidence"],
            payload={
                "source_role": "user",
                "invalid": False,
                "kind": it.get("kind", ""),
                "status": it.get("status", "active"),
                "sensitive": bool(it.get("sensitive", False)),
                "source_msg_ids": tuple(src_ids),
            },
        ))
    return out


def render_decision(decision: Decision) -> str:
    if decision.action == "mention":
        return f"[相关记忆，自然承接即可，勿生硬背诵]\n{decision.context}"
    if decision.action == "verify":
        return f"[记忆核实提示]\n{decision.context}"
    if decision.action == "implicit":
        return f"[表达风格提示，仅顺从勿复述]\n{decision.context}"
    return ""


def _record_is_suppressed(rec: dict[str, Any], *, store: Any = None) -> bool:
    from app_core.storage import forget_policy

    preview = str(rec.get("query_preview") or "")
    msg_id = int(rec.get("msg_id") or 0)
    msg_ids = (msg_id,) if msg_id > 0 else ()
    if (preview or msg_ids) and forget_policy.is_suppressed(msg_ids=msg_ids, text=preview):
        return True
    refs = [
        str(v).strip()
        for v in (rec.get("rule_ref"), rec.get("llm_ref"), *(rec.get("candidate_refs") or ()))
        if str(v or "").strip()
    ]
    return any(
        forget_policy.is_suppressed(doc_id=ref) or _note_is_suppressed(store, ref)
        for ref in refs
    )


def _append_shadow(data_dir: Path, rec: dict[str, Any]) -> None:
    p = Path(data_dir) / _SHADOW_NAME
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(rec, ensure_ascii=False) + "\n")


def redact_shadow(data_dir: Path, *, store: Any = None) -> None:
    p = Path(data_dir) / _SHADOW_NAME
    if not p.exists():
        return
    try:
        lines = p.read_text(encoding="utf-8").splitlines()
    except OSError:
        return
    kept: list[str] = []
    changed = False
    for line in lines:
        if not line.strip():
            changed = True
            continue
        try:
            rec = json.loads(line)
        except Exception:  # noqa: BLE001
            changed = True
            continue
        if not isinstance(rec, dict) or _record_is_suppressed(rec, store=store):
            changed = True
            continue
        kept.append(json.dumps(rec, ensure_ascii=False))
    if not changed:
        return
    if not kept:
        p.unlink(missing_ok=True)
        return
    tmp = p.with_suffix(f".{uuid4().hex}.tmp")
    tmp.write_text("\n".join(kept) + "\n", encoding="utf-8")
    os.replace(tmp, p)


async def evaluate_shadow(
    ctx: Any,
    user_text: str,
    recent: list[str],
    candidates: list[Any],
    *,
    rule_decision: Decision,
    shadow_llm: bool = False,
    cooldown_refs: set[str] | tuple[str, ...] = (),
    store: Any = None,
    msg_id: int = 0,
) -> dict[str, Any]:
    from app_core.storage import forget_policy

    mid = int(msg_id or _active_inbound_id() or 0)
    rec: dict[str, Any] = {
        "ts": time.time(),
        "format": 2,
        "candidate_count": len(candidates),
        "candidate_refs": [str(it.ref) for it in candidates[:8] if it.ref],
        "rule_action": rule_decision.action,
        "rule_ref": rule_decision.ref,
    }
    if mid > 0:
        rec["msg_id"] = mid
    if shadow_llm and candidates and hasattr(ctx.core, "complete_summary"):
        llm_dec = await choose_with_llm(
            user_text, recent, candidates,
            complete=lambda msgs: ctx.core.complete_summary(msgs, max_tokens=160),
            owner=True, suppressed=forget_policy.is_suppressed,
            recently_mentioned=cooldown_refs,
        )
        rec["judge_status"] = llm_dec.source
        if llm_dec.source == "llm":
            rec["llm_action"] = llm_dec.action
            rec["llm_ref"] = llm_dec.ref
            rec["disagree"] = (llm_dec.action != rule_decision.action or llm_dec.ref != rule_decision.ref)
    elif shadow_llm:
        rec["judge_status"] = "unavailable"
    if not forget_policy.is_suppressed(text=user_text) and not _record_is_suppressed(rec, store=store):
        await asyncio.to_thread(_append_shadow, ctx.data_dir, rec)
    return rec


async def run_recall_hook(
    ctx: Any, store: Any, view: dict[str, Any], *,
    mode: str, arbiter: str = "rule", shadow_llm: bool = False,
    cooldown: CooldownTracker | None = None,
    pending_mentions: dict[str, tuple[str, str]] | None = None,
    rid: str = "",
) -> str:
    if mode == "off" or not view.get("owner"):
        return ""
    user_text = str(view.get("user_text") or "").strip()
    if not user_text or user_text.startswith("/"):
        return ""
    from app_core.storage import forget_policy

    if mode == "shadow" and forget_policy.is_suppressed(text=user_text):
        return ""
    session = str(view.get("session") or "")
    window_anchor = int((getattr(ctx.core, "_history_anchors", None) or {}).get(session, 0) or 0)

    async def collect():
        recent = await collect_recent(ctx, session, user_text)
        candidates = await collect_candidates(store, user_text, recent, window_anchor=window_anchor)
        refs = cooldown.active_refs() if cooldown is not None else ()
        return recent, candidates, refs

    if mode == "shadow":
        async def observe():
            recent, candidates, refs = await collect()
            mid = _active_inbound_id()
            if not candidates or forget_policy.is_suppressed(text=user_text, msg_ids=(mid,) if mid else ()):
                return
            decision = choose(user_text, recent, candidates, owner=True,
                              suppressed=forget_policy.is_suppressed, recently_mentioned=refs)
            await evaluate_shadow(ctx, user_text, recent, candidates, rule_decision=decision,
                                  shadow_llm=shadow_llm, cooldown_refs=refs, store=store, msg_id=mid)

        if hasattr(ctx.core, "spawn_background"):
            ctx.core.spawn_background(observe())
        else:
            await observe()
        return ""

    recent, candidates, cooldown_refs = await collect()
    if not candidates:
        return ""
    if arbiter == "llm":
        if not hasattr(ctx.core, "complete_summary"):
            return ""
        decision = await choose_with_llm(
            user_text, recent, candidates,
            complete=lambda msgs: ctx.core.complete_summary(msgs, max_tokens=160),
            owner=True, suppressed=forget_policy.is_suppressed, recently_mentioned=cooldown_refs,
        )
    else:
        decision = choose(user_text, recent, candidates, owner=True,
                          suppressed=forget_policy.is_suppressed, recently_mentioned=cooldown_refs)
    if decision.action == "mention" and decision.ref:
        if pending_mentions is not None and rid:
            while len(pending_mentions) >= 64:
                pending_mentions.pop(next(iter(pending_mentions)), None)
            pending_mentions[rid] = (session, decision.ref)
    return render_decision(decision)


def summarize_shadow(data_dir: Path, limit: int = 200, *, store: Any = None) -> str:
    p = Path(data_dir) / _SHADOW_NAME
    if not p.exists():
        return "暂无记忆影子评估记录。"
    try:
        raw_lines = p.read_text(encoding="utf-8").splitlines()[-max(1, limit):]
    except OSError:
        return "无法读取记忆影子评估记录。"
    records: list[dict[str, Any]] = []
    for line in raw_lines:
        try:
            rec = json.loads(line)
        except Exception:  # noqa: BLE001
            continue
        if isinstance(rec, dict) and not _record_is_suppressed(rec, store=store):
            records.append(rec)
    if not records:
        return "暂无记忆影子评估记录。"
    rule_cnt = Counter(str(r.get("rule_action") or "silent") for r in records)
    llm_recs = [r for r in records if r.get("judge_status") == "llm"]
    lines = [
        f"记忆影子评估（命中候选的近 {len(records)} 轮，零注入聊天）：",
        "规则判断：" + "，".join(f"{k}={rule_cnt.get(k, 0)}" for k in ("silent", "mention", "implicit", "verify")),
    ]
    if llm_recs:
        llm_cnt = Counter(str(r.get("llm_action") or "silent") for r in llm_recs)
        disagree = sum(1 for r in llm_recs if r.get("disagree"))
        lines.append(
            "语用裁判：" + "，".join(f"{k}={llm_cnt.get(k, 0)}" for k in ("silent", "mention", "implicit", "verify"))
            + f"（分歧 {disagree}/{len(llm_recs)}）"
        )
    excluded = Counter(r.get("judge_status", "legacy") for r in records
                       if r.get("judge_status") not in (None, "llm") or "format" not in r)
    if excluded:
        lines.append("不计入分歧率：" + "，".join(f"{k}={v}" for k, v in excluded.items()))
    return "\n".join(lines)


def render_topic_index(store: Any, limit: int = 12) -> str:
    items = store.list_items(max(1, limit) * 3)
    items.sort(key=lambda it: it.get("status") == "resolved")
    header = "以下仅是你记住过的主题索引，日常闲聊不必提起；确实需要细节时再按需调用 recall 查阅。"
    lines: list[str] = []
    used = len(header)
    for it in items:
        if it.get("sensitive") or it.get("kind") == "sensitive":
            continue
        title = " ".join(str(it.get("title") or "").split())[:24]
        if not title:
            continue
        suffix = "（进行中）" if it.get("kind") == "ongoing" and it.get("status") != "resolved" else (
            "（已完结）" if it.get("status") == "resolved" else ""
        )
        entry = f"- {title}{suffix}"
        if used + len(entry) + 1 > 280:
            break
        lines.append(entry)
        used += len(entry) + 1
        if len(lines) >= limit:
            break
    if not lines:
        return ""
    return header + "\n" + "\n".join(lines)
