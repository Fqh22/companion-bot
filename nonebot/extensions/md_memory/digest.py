"""人审记忆轻沉淀与花园修剪（/digest）：新增 + 完结降权 + 过时/矛盾修剪 + 共同线头更新。"""
from __future__ import annotations

import asyncio
import re
import time
from datetime import datetime
from pathlib import Path
from typing import Any, NamedTuple

from app_core.channel.delivery import is_delivered
from extensions.md_memory.digest_rules import (
    _format_candidates,
    _parse_candidates,
    build_digest_prompt,
    normalize_candidates,
)
from extensions.md_memory.drafts import _clear_pending, _load_pending, _save_pending, visible
from extensions.md_memory.idle_stager import advance_idle_watermark
from extensions.md_memory.policy import normalize_bool, normalize_confidence

_MAX_DIALOG_CHARS = 24000
_MAX_ITEM_CHARS = 260
_SPLIT_SEL_RE = re.compile(r"[\s,，、;；]+")


def show(data_dir: Path, session="") -> str:
    pending = _load_pending(data_dir)
    if not pending or (session and pending.get("session") not in (None, "", session)):
        return "当前没有待确认的记忆草稿。用法：/digest [天数] | show | keep <编号|all> | drop"
    days = int(pending.get("days") or 7)
    return _format_candidates(pending["candidates"], days)


def drop(data_dir: Path) -> str:
    pending = _load_pending(data_dir)
    had = pending is not None
    if pending and int(pending.get("max_msg_id") or 0) > 0:
        advance_idle_watermark(data_dir, int(pending["max_msg_id"]))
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


def _summarize_active_item(it: dict[str, Any]) -> str:
    tags: list[str] = []
    if it.get("kind"):
        tags.append(str(it["kind"]))
    if it.get("status") == "resolved":
        tags.append("resolved")
    if it.get("sensitive"):
        tags.append("sensitive")
    tag_part = f" [{'/'.join(tags)}]" if tags else ""
    snippet = " ".join(str(it.get("body") or "").split())[:80]
    return f"- [{it['id']}]{tag_part} {it['title']}：{snippet}"


class DigestResult(NamedTuple):
    status: str
    text: str
    max_id: int = 0


async def generate(core, store, data_dir, session, **options) -> str:
    return (await generate_result(core, store, data_dir, session, **options)).text


async def generate_result(core: Any, store: Any, data_dir: Path, session: str,
                          *, days: int = 7, core_port: Any = None, min_messages: int = 2,
                          after_id: int = 0, preserve_pending: bool = False) -> DigestResult:
    from app_core.storage import forget_policy

    eff_days = max(1, min(30, int(days or 7)))
    if not session or not hasattr(core, "recent_messages_since"):
        return DigestResult("unsupported", "当前会话不支持生成记忆候选。")
    since_ts = time.time() - eff_days * 86400
    rows = await core.recent_messages_since(session, since_ts, limit=300)
    if after_id > 0:
        rows = [r for r in rows if int(r.get("id") or 0) > int(after_id)]
    if len(rows) < min_messages:
        if not preserve_pending:
            _clear_pending(data_dir)
        return DigestResult("skip_few", f"近 {eff_days} 天没有足够的新对话可整理。")
    max_msg_id = max((int(r.get("id") or 0) for r in rows), default=0)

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
        if not preserve_pending:
            _clear_pending(data_dir)
        return DigestResult("skip_few", f"近 {eff_days} 天没有足够的新对话可整理。")

    existing_items = await asyncio.to_thread(store.list_items, None)
    active_by_id = {str(it["id"]): it for it in existing_items}
    active_summary = "\n".join(_summarize_active_item(it) for it in existing_items[:25]) or "（目前为空）"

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

    system = build_digest_prompt(core_port)
    user = (
        f"已有活跃记忆（最多 25 条）：\n{active_summary}\n"
        f"{core_section}\n"
        f"近 {eff_days} 天对话：\n" + "\n".join(lines)
    )
    try:
        raw = await _call_summary(core, [{"role": "system", "content": system}, {"role": "user", "content": user}])
    except Exception as exc:  # noqa: BLE001
        return DigestResult("error", f"生成记忆候选失败（{type(exc).__name__}）。")
    try:
        items = _parse_candidates(raw)
    except ValueError:
        return DigestResult("error", "生成记忆候选失败（未收到完整有效的候选数据），已保留原进度。")

    candidates = normalize_candidates(
        items,
        active_by_id=active_by_id,
        existing_items=existing_items,
        cur_threads=cur_threads,
        store=store,
        core_port=core_port,
        source_ids=source_ids,
    )
    if not candidates:
        if not preserve_pending:
            _clear_pending(data_dir)
        return DigestResult("noop", f"近 {eff_days} 天没有整理出需要新增、完结、修剪或延续线头的建议。", max_msg_id)

    if preserve_pending and _load_pending(data_dir) is not None:
        return DigestResult("skip_pending", "已有待确认草稿，已保留原草稿。")
    _save_pending(data_dir, {
        "created_at": time.time(), "session": session, "days": eff_days,
        "max_msg_id": max_msg_id, "candidates": candidates,
    })
    return DigestResult("staged", _format_candidates(candidates, eff_days), max_msg_id)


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
    resolved_lines: list[str] = []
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
                    "digest_prune", target=tid, actor="owner", status="done",
                    session=session, note=audit.summarize_args({"reason": reason}),
                )
                pruned_lines.append(f"- [{tid}] {archived.get('title', tid)}")
        elif kind == "resolve":
            tid = str(item.get("target_id") or "").strip()
            reason = str(item.get("reason") or "").strip()
            resolved = store.mark_resolved(tid, reason=reason)
            if resolved is not None:
                audit.record(
                    "digest_resolve", target=tid, actor="owner", status="done",
                    session=session, note=audit.summarize_args({"reason": reason}),
                )
                resolved_lines.append(f"- [{tid}] {resolved.get('title', tid)}")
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
                "digest_thread", target="threads", actor="owner", status="done",
                session=session, note=audit.summarize_args({"content": content}),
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
                mem_kind = str(item.get("memory_kind") or "")
                meta = store.save(
                    title, content, tags=tags, supersedes=sup, related=rel,
                    source_msg_ids=item.get("source_msg_ids", ()),
                    kind=mem_kind,
                    sensitive=normalize_bool(item.get("sensitive")),
                    confidence=normalize_confidence(item.get("confidence"), 1.0),
                )
            except ValueError:
                blocked_lines.append(f"第 {idx+1} 条的记忆依据已失效")
                continue
            note = f"id={meta['id']}"
            if sup:
                note += f" supersedes={sup}"
            if meta.get("related"):
                note += f" related={','.join(meta['related'])}"
            audit.record(
                "digest_keep", target=meta["id"], actor="owner", status="done",
                session=session, note=note[:120],
            )
            extra = f"（已取代 {sup}）" if sup else ""
            if meta.get("related"):
                extra += f"（关联 {len(meta['related'])} 条）"
            if mem_kind == "habit" and core_port is not None and hasattr(core_port, "append_bullet"):
                style_res = core_port.append_bullet("style", content, max_line=48)
                if str(style_res).startswith("已更新"):
                    audit.record(
                        "digest_style", target="style", actor="owner", status="done",
                        session=session, note=audit.summarize_args({"content": content[:48]}),
                    )
                    extra += "（已同步至常驻 style）"
            saved_lines.append(f"- [{meta['id']}] {title}{extra}")

    max_msg_id = int(pending.get("max_msg_id") or 0)
    _clear_pending(data_dir)
    if max_msg_id > 0:
        advance_idle_watermark(data_dir, max_msg_id)
    parts: list[str] = []
    if saved_lines:
        parts.append("已写入 Markdown 记忆：\n" + "\n".join(saved_lines))
    if resolved_lines:
        parts.append("已标记完结（降权保留）：\n" + "\n".join(resolved_lines))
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
    result = await generate_result(core, store, data_dir, target_session, days=days, core_port=core_port)
    if result.status == "error":
        return {"status": "error", "candidates": 0}
    text = result.text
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
