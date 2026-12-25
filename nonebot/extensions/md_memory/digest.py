"""人审记忆轻沉淀（/digest）：平时零自动写入，仅在手动触发并经确认后落盘 md_memory。"""
from __future__ import annotations

import asyncio
import json
import os
import re
import time
from datetime import datetime
from pathlib import Path
from typing import Any

_PENDING_NAME = "digest_pending.json"
_MAX_CANDIDATES = 3
_MAX_DIALOG_CHARS = 6000
_MAX_ITEM_CHARS = 260
_SPLIT_SEL_RE = re.compile(r"[\s,，、;；]+")


def _pending_path(data_dir: Path) -> Path:
    return Path(data_dir) / _PENDING_NAME


def _grams(s: str) -> set[str]:
    t = "".join(str(s or "").split())
    return {t[i:i + 2] for i in range(len(t) - 1)} if len(t) >= 2 else ({t} if t else set())


def _is_dup(title: str, content: str, existing: list[dict]) -> bool:
    g_new = _grams(f"{title} {content}")
    if not g_new:
        return True
    for it in existing:
        g_old = _grams(f"{it.get('title', '')} {it.get('body', '')}")
        if g_old and len(g_new & g_old) / len(g_new | g_old) >= 0.65:
            return True
    return False


def _save_pending(data_dir: Path, payload: dict[str, Any]) -> None:
    p = _pending_path(data_dir)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, p)


def _load_pending(data_dir: Path) -> dict[str, Any] | None:
    p = _pending_path(data_dir)
    if not p.exists():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("candidates"), list) and data["candidates"]:
            return data
    except Exception:  # noqa: BLE001
        return None
    return None


def _clear_pending(data_dir: Path) -> None:
    p = _pending_path(data_dir)
    try:
        p.unlink(missing_ok=True)
    except OSError:
        pass


def _parse_candidates(raw: str) -> list[dict[str, Any]]:
    text = str(raw or "").strip()
    if not text:
        return []
    parsed: Any = None
    try:
        parsed = json.loads(text)
    except Exception:  # noqa: BLE001
        m_obj = re.search(r"\{[\s\S]*\}", text)
        m_arr = re.search(r"\[[\s\S]*\]", text)
        for cand in (m_obj.group(0) if m_obj else "", m_arr.group(0) if m_arr else ""):
            if not cand:
                continue
            try:
                parsed = json.loads(cand)
                break
            except Exception:  # noqa: BLE001
                continue
    if isinstance(parsed, dict):
        items = parsed.get("candidates")
        return list(items) if isinstance(items, list) else []
    if isinstance(parsed, list):
        return parsed
    return []


def _format_candidates(candidates: list[dict[str, Any]], days: int) -> str:
    lines = [f"待确认记忆候选（近 {days} 天，共 {len(candidates)} 条）："]
    for idx, item in enumerate(candidates, 1):
        tags = " / ".join(str(t) for t in (item.get("tags") or []))
        tag_part = f" [{tags}]" if tags else ""
        sup = str(item.get("supersedes") or "").strip()
        sup_part = f"（拟取代 {sup}）" if sup else ""
        lines.append(f"{idx}. {item['title']}{tag_part}{sup_part}\n   {item['content']}")
    lines.append("回复 /digest keep <编号...>（如 /digest keep 1 3 或 /digest keep all）落盘，或 /digest drop 丢弃。")
    return "\n".join(lines)


def show(data_dir: Path) -> str:
    pending = _load_pending(data_dir)
    if not pending:
        return "当前没有待确认的记忆草稿。用法：/digest [天数] | show | keep <编号|all> | drop"
    days = int(pending.get("days") or 7)
    return _format_candidates(pending["candidates"], days)


def drop(data_dir: Path) -> str:
    had = _load_pending(data_dir) is not None
    _clear_pending(data_dir)
    return "已丢弃待确认的记忆草稿。" if had else "当前没有待确认的记忆草稿。"


async def _call_summary(core: Any, messages: list[dict[str, str]]) -> str:
    fn = getattr(core, "complete_summary", None)
    if not callable(fn):
        raise RuntimeError("当前运行时未提供总结模型接口")
    try:
        return str(await fn(messages, max_tokens=700, json_mode=True) or "")
    except TypeError:
        return str(await fn(messages, max_tokens=700) or "")


async def generate(core: Any, store: Any, data_dir: Path, session: str, *, days: int = 7) -> str:
    from app_core import forget_policy

    eff_days = max(1, min(30, int(days or 7)))
    if not session or not hasattr(core, "recent_messages_since"):
        return "当前会话不支持生成记忆候选。"
    since_ts = time.time() - eff_days * 86400
    rows = await core.recent_messages_since(session, since_ts, limit=120)
    if len(rows) < 2:
        _clear_pending(data_dir)
        return f"近 {eff_days} 天没有足够的新对话可整理。"

    lines: list[str] = []
    used = 0
    for r in reversed(rows):
        ts = float(r.get("ts") or 0)
        day = datetime.fromtimestamp(ts).strftime("%Y-%m-%d") if ts > 0 else "未知日期"
        who = "他" if r.get("role") == "user" else "我"
        body = " ".join(str(r.get("content") or "").split())[:_MAX_ITEM_CHARS]
        if not body:
            continue
        entry = f"[{day}] {who}：{body}"
        if lines and used + len(entry) + 1 > _MAX_DIALOG_CHARS:
            break
        lines.append(entry)
        used += len(entry) + 1
    lines.reverse()
    if len(lines) < 2:
        _clear_pending(data_dir)
        return f"近 {eff_days} 天没有足够的新对话可整理。"

    active = await asyncio.to_thread(store.list_active, 30)
    existing_items = await asyncio.to_thread(store.list_items, None)
    active_ids = {str(it["id"]) for it in active}
    active_text = "\n".join(f"- [{it['id']}] {it['title']}" for it in active) or "（目前为空）"

    system = (
        "你是私人记忆整理助手。请从最近对话里挑选 0～3 条真正值得长期记住的新事实、重要决定、稳定偏好或可复用知识笔记。\n"
        "原则：宁缺毋滥，跳过寒暄、情绪吐槽、未定论的猜测和已知重复项；"
        "若某条更新或推翻了已有记忆，在 supersedes 字段填旧记忆编号。\n"
        '只输出 JSON 对象：{"candidates":[{"title":"<=20字","content":"1-2句清晰陈述","tags":["标签"],"supersedes":""}]}，没有值得记的就输出 {"candidates":[]}。'
    )
    user = (
        f"已有活跃记忆（避免重复，更新时填 supersedes）：\n{active_text}\n\n"
        f"近 {eff_days} 天对话：\n" + "\n".join(lines)
    )
    try:
        raw = await _call_summary(core, [{"role": "system", "content": system}, {"role": "user", "content": user}])
    except Exception as exc:  # noqa: BLE001
        return f"生成记忆候选失败（{type(exc).__name__}）。"

    candidates: list[dict[str, Any]] = []
    for item in _parse_candidates(raw):
        if not isinstance(item, dict):
            continue
        title = str(item.get("title") or "").strip()[:40]
        content = str(item.get("content") or "").strip()[:400]
        if not title or not content:
            continue
        if forget_policy.is_suppressed(text=f"{title}\n{content}"):
            continue
        sup = str(item.get("supersedes") or "").strip()
        if sup and sup not in active_ids:
            sup_path = store._note_path(sup)
            if sup_path is None or not sup_path.exists():
                sup = ""
        if not sup and _is_dup(title, content, existing_items):
            continue
        raw_tags = item.get("tags")
        tags = [str(t).strip()[:20] for t in raw_tags if str(t).strip()][:5] if isinstance(raw_tags, list) else []
        candidates.append({"title": title, "content": content, "tags": tags, "supersedes": sup})
        if len(candidates) >= _MAX_CANDIDATES:
            break

    if not candidates:
        _clear_pending(data_dir)
        return f"近 {eff_days} 天没有整理出需要新增的长期记忆。"

    _save_pending(data_dir, {"created_at": time.time(), "days": eff_days, "candidates": candidates})
    return _format_candidates(candidates, eff_days)


def _parse_indices(raw_selector: str, total: int) -> list[int] | None:
    sel = str(raw_selector or "").strip().lower()
    if not sel:
        return None
    if sel == "all":
        return list(range(total))
    parts = [p for p in _SPLIT_SEL_RE.split(sel) if p]
    if not parts:
        return None
    out: list[int] = []
    for p in parts:
        if not p.isdigit():
            return None
        idx = int(p) - 1
        if idx < 0 or idx >= total:
            return None
        if idx not in out:
            out.append(idx)
    return out


def keep(store: Any, data_dir: Path, raw_selector: str, *, session: str = "") -> str:
    from app_core import audit, forget_policy

    pending = _load_pending(data_dir)
    if not pending:
        return "当前没有待确认的记忆草稿。先运行 /digest [天数] 生成候选。"
    candidates = pending["candidates"]
    indices = _parse_indices(raw_selector, len(candidates))
    if indices is None:
        return f"无效编号：{raw_selector!r}（请输入 1～{len(candidates)} 的编号或 all）"

    saved_lines: list[str] = []
    blocked_lines: list[str] = []
    for idx in indices:
        item = candidates[idx]
        title = str(item.get("title") or "").strip()
        content = str(item.get("content") or "").strip()
        tags = list(item.get("tags") or [])
        sup = str(item.get("supersedes") or "").strip()
        if not title or not content:
            continue
        if forget_policy.is_suppressed(text=f"{title}\n{content}"):
            blocked_lines.append(title)
            continue
        meta = store.save(title, content, tags=tags, supersedes=sup, source_msg_ids=())
        audit.record(
            "digest_keep",
            target=title,
            actor="owner",
            status="done",
            session=session,
            note=f"id={meta['id']}" + (f" supersedes={sup}" if sup else ""),
        )
        sup_note = f"（已取代 {sup}）" if sup else ""
        saved_lines.append(f"- [{meta['id']}] {title}{sup_note}")

    _clear_pending(data_dir)
    parts: list[str] = []
    if saved_lines:
        parts.append("已写入 Markdown 记忆：\n" + "\n".join(saved_lines))
    if blocked_lines:
        parts.append("已按当前遗忘规则拦截，未写入：" + "、".join(blocked_lines))
    if not parts:
        return "没有可写入的条目，待确认草稿已清空。"
    return "\n".join(parts)
