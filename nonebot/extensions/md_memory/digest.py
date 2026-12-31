"""人审记忆轻沉淀与花园修剪（/digest）：新增 + 过时/矛盾修剪 + 共同线头更新。"""
from __future__ import annotations

import asyncio
import json
import re
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from app_core.channel.delivery import is_delivered
from extensions.md_memory.drafts import _clear_pending, _load_pending, _save_pending, sources, visible

_MAX_ADD = 3
_MAX_PRUNE = 2
_MAX_THREAD = 1
_MAX_TOTAL = 5
_MAX_DIALOG_CHARS = 24000
_MAX_ITEM_CHARS = 260
_SPLIT_SEL_RE = re.compile(r"[\s,，、;；]+")


def _grams(s: str) -> set[str]:
    t = "".join(str(s or "").split())
    return {t[i:i + 2] for i in range(len(t) - 1)} if len(t) >= 2 else ({t} if t else set())


def _is_similar(a: str, b: str, threshold: float = 0.65) -> bool:
    g_a = _grams(a)
    g_b = _grams(b)
    if not g_a or not g_b:
        return False
    return len(g_a & g_b) / len(g_a | g_b) >= threshold


def _is_dup(title: str, content: str, existing: list[dict]) -> bool:
    text = f"{title} {content}".strip()
    if not _grams(text):
        return True
    for it in existing:
        other = f"{it.get('title', '')} {it.get('body', '')}".strip()
        if _is_similar(text, other, 0.65):
            return True
    return False


def _is_dup_thread(line: str, cur_threads: str) -> bool:
    clean = " ".join(str(line or "").strip().lstrip("-·• ").split())
    if not clean:
        return True
    for ln in (cur_threads or "").splitlines():
        bare = ln.strip().lstrip("-·• ").strip()
        if not bare:
            continue
        if clean in bare or bare in clean or _is_similar(clean, bare, 0.65):
            return True
    return False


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
    lines = [f"待确认记忆修剪草稿（近 {days} 天，共 {len(candidates)} 条）："]
    for idx, item in enumerate(candidates, 1):
        if not visible(item):
            lines.append(f"{idx}. 已按遗忘规则隐藏，不能写入。")
            continue
        kind = str(item.get("kind") or "add")
        if kind == "prune":
            tid = str(item.get("target_id") or "")
            ttitle = str(item.get("title") or tid)
            reason = str(item.get("reason") or "已过时或与近期事实冲突")
            lines.append(f"{idx}. [修剪] [{tid}] {ttitle}\n   原因：{reason}")
        elif kind == "thread":
            lines.append(f"{idx}. [线头] 写入 threads：{item['content']}")
        else:
            tags = " / ".join(str(t) for t in (item.get("tags") or []))
            tag_part = f" [{tags}]" if tags else ""
            sup = str(item.get("supersedes") or "").strip()
            sup_part = f"（拟取代 {sup}）" if sup else ""
            rel = [str(r) for r in (item.get("related") or []) if str(r).strip()]
            rel_part = f"（关联 {', '.join(rel)}）" if rel else ""
            lines.append(f"{idx}. [新增] {item['title']}{tag_part}{sup_part}{rel_part}\n   {item['content']}")
    lines.append("回复 /digest keep <编号...>（如 /digest keep 1 3 或 /digest keep all）落盘，或 /digest drop 丢弃。")
    return "\n".join(lines)


def show(data_dir: Path, session="") -> str:
    pending = _load_pending(data_dir)
    if not pending or (session and pending.get("session") not in (None, "", session)):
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
        return str(await fn(messages, max_tokens=900, json_mode=True) or "")
    except TypeError:
        return str(await fn(messages, max_tokens=900) or "")


async def generate(core: Any, store: Any, data_dir: Path, session: str,
                   *, days: int = 7, core_port: Any = None) -> str:
    from app_core.storage import forget_policy

    eff_days = max(1, min(30, int(days or 7)))
    if not session or not hasattr(core, "recent_messages_since"):
        return "当前会话不支持生成记忆候选。"
    since_ts = time.time() - eff_days * 86400
    rows = await core.recent_messages_since(session, since_ts, limit=300)
    if len(rows) < 2:
        _clear_pending(data_dir)
        return f"近 {eff_days} 天没有足够的新对话可整理。"

    lines: list[str] = []
    source_ids = set()
    used = 0
    for r in reversed(rows):
        ts = float(r.get("ts") or 0)
        day = datetime.fromtimestamp(ts).strftime("%Y-%m-%d") if ts > 0 else "未知日期"
        who = "他" if r.get("role") == "user" else "我"
        body = " ".join(str(r.get("content") or "").split())[:_MAX_ITEM_CHARS]
        if not body:
            continue
        mid = int(r.get("id") or 0)
        entry = f"[{day} #{mid}] {who}：{body}"
        if lines and used + len(entry) + 1 > _MAX_DIALOG_CHARS:
            break
        lines.append(entry)
        if mid and r.get("role") == "user":
            source_ids.add(mid)
        used += len(entry) + 1
    lines.reverse()
    if len(lines) < 2:
        _clear_pending(data_dir)
        return f"近 {eff_days} 天没有足够的新对话可整理。"

    existing_items = await asyncio.to_thread(store.list_items, None)
    active_by_id = {str(it["id"]): it for it in existing_items}
    active_summary = (
        "\n".join(
            f"- [{it['id']}] {it['title']}：{' '.join(str(it.get('body') or '').split())[:80]}"
            for it in existing_items[:25]
        )
        or "（目前为空）"
    )

    cur_focus = ""
    cur_threads = ""
    if core_port is not None:
        try:
            def clean_block(key):
                return "\n".join(line for line in str(core_port.read(key) or "").splitlines()
                                 if not forget_policy.is_suppressed(text=line))
            cur_focus, cur_threads = clean_block("focus"), clean_block("threads")
        except Exception:  # noqa: BLE001
            cur_focus = ""
            cur_threads = ""

    core_section = ""
    if core_port is not None:
        core_section = (
            f"\n当前 focus（近期在忙的事）：\n{cur_focus or '（空）'}\n\n"
            f"当前 threads（共同线头与它的视角）：\n{cur_threads or '（空）'}\n"
        )

    thread_rule = (
        '- {"kind":"thread","content":"一句值得延续的共同线头/梗/未完好奇心，<=48字"}\n'
        if core_port is not None
        else ""
    )
    system = (
        "你是私人记忆花园的整理助手。请结合近期对话与现有记忆，输出最多 5 条待确认建议（宁缺毋滥）：\n"
        '- {"kind":"add","title":"<=20字","content":"1-2句清晰陈述","tags":["标签"],"supersedes":"","related":[]}\n'
        "  最多 3 条；更新或推翻旧记忆时填 supersedes=旧编号，相关旧记忆填 related=[编号]。\n"
        '- {"kind":"prune","target_id":"已有活跃编号","reason":"过时或与近期事实矛盾的原因"}\n'
        "  最多 2 条；仅在明确已失效或矛盾时提出修剪归档。\n"
        f"{thread_rule}"
        "每条建议在 source_msg_ids 中列出直接依据的用户消息编号（# 后的整数），没有依据就不记。\n"
        "没有值得动的就返回 {\"candidates\":[]}。只输出 JSON 对象。"
    )
    user = (
        f"已有活跃记忆（最多 25 条）：\n{active_summary}\n"
        f"{core_section}\n"
        f"近 {eff_days} 天对话：\n" + "\n".join(lines)
    )
    try:
        raw = await _call_summary(core, [{"role": "system", "content": system}, {"role": "user", "content": user}])
    except Exception as exc:  # noqa: BLE001
        return f"生成记忆候选失败（{type(exc).__name__}）。"

    candidates: list[dict[str, Any]] = []
    counts = {"add": 0, "prune": 0, "thread": 0}
    seen_prune: set[str] = set()
    for item in _parse_candidates(raw):
        if not isinstance(item, dict):
            continue
        kind = str(item.get("kind") or "add").strip().lower()
        if kind not in ("add", "prune", "thread"):
            kind = "add"

        if kind == "prune":
            if counts["prune"] >= _MAX_PRUNE:
                continue
            tid = str(item.get("target_id") or item.get("id") or "").strip()
            target = active_by_id.get(tid)
            if not tid or target is None or tid in seen_prune:
                continue
            reason = " ".join(str(item.get("reason") or "已过时或与近期对话矛盾").split())[:120]
            seen_prune.add(tid)
            candidates.append({"kind": "prune", "target_id": tid, "title": target["title"], "reason": reason})
            counts["prune"] += 1
        elif kind == "thread":
            if core_port is None or counts["thread"] >= _MAX_THREAD:
                continue
            content = " ".join(str(item.get("content") or "").strip().lstrip("-·• ").split())[:48]
            if len(content) < 2 or forget_policy.is_suppressed(text=content):
                continue
            if _is_dup_thread(content, cur_threads):
                continue
            candidates.append({"kind": "thread", "content": content})
            counts["thread"] += 1
        else:
            if counts["add"] >= _MAX_ADD:
                continue
            title = str(item.get("title") or "").strip()[:40]
            content = str(item.get("content") or "").strip()[:400]
            if not title or not content:
                continue
            if forget_policy.is_suppressed(text=f"{title}\n{content}"):
                continue
            sup = str(item.get("supersedes") or "").strip()
            if sup and sup not in active_by_id:
                sup_path = store._note_path(sup)
                if sup_path is None or not sup_path.exists():
                    sup = ""
            raw_rel = item.get("related")
            related: list[str] = []
            if isinstance(raw_rel, list):
                for r in raw_rel:
                    rid = str(r or "").strip()
                    if rid and rid != sup and rid in active_by_id and rid not in related:
                        related.append(rid)
                    if len(related) >= 4:
                        break
            if not sup and _is_dup(title, content, existing_items):
                continue
            raw_tags = item.get("tags")
            tags = [str(t).strip()[:20] for t in raw_tags if str(t).strip()][:5] if isinstance(raw_tags, list) else []
            candidates.append({
                "kind": "add",
                "title": title,
                "content": content,
                "tags": tags,
                "supersedes": sup,
                "related": related,
            })
            counts["add"] += 1

        candidates[-1]["source_msg_ids"] = sources(item, source_ids)
        if len(candidates) >= _MAX_TOTAL:
            break

    candidates = [candidate for candidate in candidates if visible(candidate)]
    if not candidates:
        _clear_pending(data_dir)
        return f"近 {eff_days} 天没有整理出需要新增、修剪或延续线头的建议。"

    _save_pending(data_dir, {"created_at": time.time(), "session": session, "days": eff_days, "candidates": candidates})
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


def keep(store: Any, data_dir: Path, raw_selector: str,
         *, session: str = "", core_port: Any = None) -> str:
    from app_core.host import audit
    from app_core.storage import forget_policy

    pending = _load_pending(data_dir)
    if not pending or (session and pending.get("session") not in (None, "", session)):
        return "当前没有待确认的记忆草稿。先运行 /digest [天数] 生成候选。"
    candidates = pending["candidates"]
    indices = _parse_indices(raw_selector, len(candidates))
    if indices is None:
        return f"无效编号：{raw_selector!r}（请输入 1～{len(candidates)} 的编号或 all）"

    saved_lines: list[str] = []
    pruned_lines: list[str] = []
    thread_lines: list[str] = []
    blocked_lines: list[str] = []
    for idx in indices:
        item = candidates[idx]
        if not visible(item):
            blocked_lines.append(f"第 {idx+1} 条已隐藏")
            continue
        kind = str(item.get("kind") or "add").strip().lower()
        if kind == "prune":
            tid = str(item.get("target_id") or "").strip()
            reason = str(item.get("reason") or "").strip()
            archived = store.archive(tid, reason=reason)
            if archived is not None:
                audit.record(
                    "digest_prune",
                    target=tid,
                    actor="owner",
                    status="done",
                    session=session,
                    note=audit.summarize_args({"reason": reason}),
                )
                pruned_lines.append(f"- [{tid}] {archived.get('title', tid)}")
        elif kind == "thread":
            content = str(item.get("content") or "").strip()
            if not content:
                continue
            if forget_policy.is_suppressed(text=content):
                blocked_lines.append(content)
                continue
            if core_port is None:
                blocked_lines.append(f"threads未启用:{content}")
                continue
            res = core_port.append_thread(content)
            audit.record(
                "digest_thread",
                target="threads",
                actor="owner",
                status="done",
                session=session,
                note=audit.summarize_args({"content": content}),
            )
            thread_lines.append(f"- {content}（{res}）")
        else:
            title = str(item.get("title") or "").strip()
            content = str(item.get("content") or "").strip()
            tags = list(item.get("tags") or [])
            sup = str(item.get("supersedes") or "").strip()
            rel = list(item.get("related") or [])
            if not title or not content:
                continue
            if forget_policy.is_suppressed(text=f"{title}\n{content}"):
                blocked_lines.append(title)
                continue
            try:
                meta = store.save(title, content, tags=tags, supersedes=sup, related=rel,
                                  source_msg_ids=item.get("source_msg_ids", ()))
            except ValueError:
                blocked_lines.append(f"第 {idx+1} 条的记忆依据已失效")
                continue
            note = f"id={meta['id']}"
            if sup:
                note += f" supersedes={sup}"
            if meta.get("related"):
                note += f" related={','.join(meta['related'])}"
            audit.record(
                "digest_keep",
                target=meta["id"],
                actor="owner",
                status="done",
                session=session,
                note=note[:120],
            )
            extra = f"（已取代 {sup}）" if sup else ""
            if meta.get("related"):
                extra += f"（关联 {len(meta['related'])} 条）"
            saved_lines.append(f"- [{meta['id']}] {title}{extra}")

    _clear_pending(data_dir)
    parts: list[str] = []
    if saved_lines:
        parts.append("已写入 Markdown 记忆：\n" + "\n".join(saved_lines))
    if pruned_lines:
        parts.append("已归档修剪旧记忆：\n" + "\n".join(pruned_lines))
    if thread_lines:
        parts.append("已更新共同线头（threads）：\n" + "\n".join(thread_lines))
    if blocked_lines:
        parts.append("已拦截/跳过：" + "、".join(blocked_lines))
    if not parts:
        return "没有可应用的变更，待确认草稿已清空。"
    return "\n".join(parts)


async def run_weekly_draft(
    core: Any,
    store: Any,
    data_dir: Path,
    *,
    session: str = "",
    days: int = 7,
    channel: str = "qq",
    fallback_channel: str = "feishu",
    core_port: Any = None,
    weekday: int = 6,
    now: datetime | None = None,
    force: bool = False,
) -> dict[str, Any]:
    """每周定时生成 /digest 待确认草稿并推送（无候选静默，绝不自动落盘）。"""
    cur = now or datetime.now()
    if not force and cur.weekday() != int(weekday):
        return {"status": "skip_weekday"}

    target_session = str(session or "").strip()
    if not target_session and hasattr(core, "private_session"):
        try:
            target_session = str(core.private_session() or "").strip()
        except Exception:  # noqa: BLE001
            target_session = ""
    if not target_session:
        try:
            from app_core import config as _cfg
            target_session = str(_cfg.owner_session() or "").strip()
        except Exception:  # noqa: BLE001
            target_session = ""
    if not target_session:
        return {"status": "no_session"}

    started = time.time()
    text = await generate(core, store, data_dir, target_session, days=days, core_port=core_port)
    pending = _load_pending(data_dir)
    if not pending or pending.get("created_at", 0) < started or pending.get("session") != target_session:
        return {"status": "silent", "candidates": 0}

    pc = getattr(core, "proactive_channels", None)
    if pc is None or not hasattr(pc, "send"):
        return {"status": "send_failed", "channel": "", "candidates": len(pending["candidates"])}

    payload = "【每周记忆花园草稿】\n" + text
    primary = str(channel or "qq").strip().lower()
    fallback = str(fallback_channel or "").strip().lower()
    used_ch = primary
    sent = await pc.send(payload, primary)
    if sent is False and fallback and fallback != primary:
        used_ch = fallback
        sent = await pc.send(payload, fallback)

    return {
        "status": "sent" if is_delivered(sent) else ("send_failed" if sent is False else "unknown"),
        "channel": used_ch if is_delivered(sent) else "",
        "candidates": len(pending["candidates"]),
    }
