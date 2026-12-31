"""[orchestration] 保存私聊回合和独立投递尝试，沿用旧版聊天历史并支持重启续传与状态恢复。"""
from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
import sqlite3
import time
from types import SimpleNamespace
from typing import Awaitable, Callable

import aiosqlite

from app_core.infra import files
from app_core.host import grounding
from app_core import paths
from app_core.channel.delivery import Receipt, is_buffered, is_delivered
from app_core.host.tool_policy import READ_ONLY_TOOLS

log = logging.getLogger("qqbot.turn_journal")

MediaFetcher = Callable[[dict], Awaitable[dict | None]]
_MEDIA_FETCHERS: dict[str, MediaFetcher] = {}
_ACTIVE_EXTENSIONS = None


def bind_extensions(manager) -> None:
    """绑定当前 Runtime 的扩展管理器，供重试判定读取真实工具策略。"""
    global _ACTIVE_EXTENSIONS
    _ACTIVE_EXTENSIONS = manager


def unbind_extensions(manager) -> None:
    global _ACTIVE_EXTENSIONS
    if _ACTIVE_EXTENSIONS is manager:
        _ACTIVE_EXTENSIONS = None


def register_media_fetcher(platform: str, fetcher: MediaFetcher) -> None:
    """注册通道级媒体续传器（如飞书 OpenAPI / OneBot 资源拉取）。"""
    if platform and fetcher is not None:
        _MEDIA_FETCHERS[str(platform).strip().lower()] = fetcher


def can_retry_effect(kind: str, status: str, *, extension_manager=None) -> bool:
    """根据实际回执状态判断外部动作能否自动重试。

    - 已确认（delivered / buffered / done / returned）：绝不重跑。
    - 结果未知（unknown / pending）：发送与写类工具绝不自动重试；仅显式只读工具允许重试（fail-closed）。
    - 明确未生效（rejected / failed）：平台明确拒收或工具在提交前失败，允许按策略重试一次。
    """
    st = str(status or "").strip().lower()
    kd = str(kind or "").strip()
    if st in ("delivered", "buffered", "done", "returned"):
        return False
    if st in ("unknown", "pending"):
        if kd.startswith("tool:"):
            tool_name = kd.partition(":")[2]
            if tool_name in READ_ONLY_TOOLS:
                return True
            try:
                from app_core.host import extensions as ext_mod
                mgr = extension_manager or _ACTIVE_EXTENSIONS or ext_mod.manager
                tool = mgr.get_tool(tool_name)
                return bool(tool is not None and tool.policy.read_only)
            except Exception:  # noqa: BLE001
                return False
        return False
    if st in ("rejected", "failed"):
        return True
    return False


async def _ensure_col(db, table: str, col: str, ddl_tail: str) -> None:
    cur = await db.execute(f"PRAGMA table_info({table})")
    have = {r[1] for r in await cur.fetchall()}
    if col not in have:
        await db.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl_tail}")


async def init_schema(db) -> None:
    await db.execute(
        "CREATE TABLE IF NOT EXISTS staged_inbound ("
        "window TEXT NOT NULL, event_id TEXT NOT NULL, session TEXT NOT NULL,"
        "text TEXT NOT NULL, media TEXT NOT NULL, received_at REAL NOT NULL,"
        "attachment_spec TEXT NOT NULL DEFAULT '',"
        "PRIMARY KEY(window,event_id))")
    await _ensure_col(db, "staged_inbound", "attachment_spec", "TEXT NOT NULL DEFAULT ''")
    await db.execute(
        "CREATE TABLE IF NOT EXISTS turn_records (id TEXT PRIMARY KEY, session TEXT NOT NULL,"
        "window TEXT NOT NULL, started_at REAL NOT NULL, ended_at REAL, status TEXT NOT NULL,"
        "replaces TEXT NOT NULL DEFAULT '')")
    await db.execute(
        "CREATE TABLE IF NOT EXISTS turn_effects (id INTEGER PRIMARY KEY, turn_id TEXT NOT NULL,"
        "kind TEXT NOT NULL, started_at REAL NOT NULL, ended_at REAL, status TEXT NOT NULL,"
        "reference TEXT NOT NULL DEFAULT '')")
    await db.execute("CREATE INDEX IF NOT EXISTS idx_effects_turn ON turn_effects(turn_id, id)")
    await db.execute(
        "CREATE TABLE IF NOT EXISTS unprojected_delivery ("
        "effect_id INTEGER PRIMARY KEY, turn_id TEXT NOT NULL, text TEXT NOT NULL,"
        "reference TEXT NOT NULL, topic_key TEXT NOT NULL DEFAULT '', topic TEXT NOT NULL DEFAULT '')")
    await _ensure_col(db, "unprojected_delivery", "topic_key", "TEXT NOT NULL DEFAULT ''")
    await _ensure_col(db, "unprojected_delivery", "topic", "TEXT NOT NULL DEFAULT ''")
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_unprojected_turn ON unprojected_delivery(turn_id,effect_id)")
    await db.execute(
        "CREATE TABLE IF NOT EXISTS turn_deliveries (message_id INTEGER PRIMARY KEY, turn_id TEXT NOT NULL)")
    await db.execute(
        "CREATE TRIGGER IF NOT EXISTS delete_turn_delivery AFTER DELETE ON messages "
        "BEGIN DELETE FROM turn_deliveries WHERE message_id=OLD.id; END")
    await db.execute(
        "CREATE TABLE IF NOT EXISTS turn_evidence (turn_id TEXT PRIMARY KEY, kind TEXT NOT NULL,"
        "candidates TEXT NOT NULL, selected TEXT NOT NULL, state_id INTEGER NOT NULL, ambiguous INTEGER NOT NULL,"
        "items TEXT NOT NULL DEFAULT '[]')")
    await _ensure_col(db, "turn_evidence", "items", "TEXT NOT NULL DEFAULT '[]'")


async def recover(db) -> None:
    """单进程接管数据库时，未记下结果的外部动作只标为未知，并冷却中断的主动追问。"""
    now = time.time()
    cur = await db.execute("SELECT kind FROM turn_effects WHERE status='pending'")
    pending_kinds = [str(r[0] or "") for r in await cur.fetchall()]
    await db.execute("UPDATE turn_effects SET status='unknown', ended_at=? WHERE status='pending'", (now,))
    await db.execute("UPDATE turn_records SET status='interrupted', ended_at=? WHERE status='running'", (now,))
    has_fu = await (await db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='followups'"
    )).fetchone()
    if has_fu:
        for kd in pending_kinds:
            if kd.startswith("proactive:fu:"):
                fid_str = kd.split(":", 2)[2]
                if fid_str.isdigit():
                    await db.execute(
                        "UPDATE followups SET quiet_until=MAX(quiet_until, ?) "
                        "WHERE id=? AND done=0 AND quiet_until>=0",
                        (now + 14400.0, int(fid_str)),
                    )


async def _default_media_fetch(spec: dict) -> dict | None:
    """无平台长连接时的通用 HTTP/本地附件续传兜底（支持图片 URL / 本地缓存路径）。"""
    imgs = spec.get("images") or []
    saved: list[str] = []
    for item in imgs[:files.MAX_IMAGES]:
        if not isinstance(item, dict):
            continue
        local = str(item.get("path") or "")
        if local and Path(local).is_file():
            saved.append(str(Path(local).resolve()))
            continue
        p = await files.save_image(None, SimpleNamespace(data=item))
        if p is not None and p.is_file():
            saved.append(str(p.resolve()))
    if saved:
        ref = str(spec.get("platform_ref") or "")
        return {"images": {ref: saved} if ref else {"recovered": saved}}
    return None


async def _attempt_media_resume(spec_raw: str, window: str, event_id: str,
                                media_fetcher: MediaFetcher | None) -> dict | None:
    if not spec_raw:
        return None
    try:
        spec = json.loads(spec_raw)
    except Exception:  # noqa: BLE001
        return None
    if not isinstance(spec, dict):
        return None
    plat = str(spec.get("platform") or window.partition(":")[0] or "").lower()
    spec.setdefault("window", window)
    spec.setdefault("event_id", event_id)
    if plat and event_id:
        spec.setdefault("platform_ref", f"{plat}:{event_id}")
    fetcher = media_fetcher or _MEDIA_FETCHERS.get(plat)
    try:
        if fetcher is not None:
            got = await asyncio.wait_for(fetcher(spec), timeout=8.0)
            if got:
                return got
        return await asyncio.wait_for(_default_media_fetch(spec), timeout=8.0)
    except Exception as exc:  # noqa: BLE001
        log.warning("重启续传附件失败 window=%s event=%s：%s", window, event_id, type(exc).__name__)
        return None


async def remember_attachments(db, session, window, message_id, sources) -> None:
    """正常入站和重启恢复共用。库中只存 files/ 下的相对路径，和消息一起提交。"""
    if not sources or not message_id or not window:
        return
    base = files.SAVE_DIR.resolve()
    rows = []
    prefix = window.partition(":")[0] + ":"
    for ref, locations in sources.items():
        if not str(ref).startswith((prefix, "file:" + prefix)):
            continue
        relative = []
        for raw in locations or ():
            try:
                path = Path(raw).resolve()
                if path.is_relative_to(base) and path.is_file():
                    relative.append(path.relative_to(base).as_posix())
            except (TypeError, ValueError, OSError, RuntimeError):
                continue
        if relative:
            rows.append((session, ref, message_id, json.dumps(relative)))
    if rows:
        await db.executemany("INSERT OR IGNORE INTO inbound_image_refs"
                             "(session,platform_ref,message_id,paths) VALUES (?,?,?,?)", rows)
        await db.execute("INSERT OR REPLACE INTO inbound_image_windows(message_id,window) VALUES (?,?)",
                         (message_id, window))


async def recover_inbound(db, *, media_fetcher: MediaFetcher | None = None) -> int:
    """恢复尚未聚合的用户输入：有附件续传描述时优先补齐图片/语音，失败时显式标注未处理。"""
    cur = await db.execute(
        "SELECT s.window,s.event_id,s.session,s.text,s.media,s.received_at,s.attachment_spec "
        "FROM staged_inbound s LEFT JOIN inbound_event_refs r "
        "ON s.window=r.window AND s.event_id=r.event_id "
        "WHERE r.event_id IS NULL ORDER BY s.received_at,s.rowid")
    rows = await cur.fetchall()
    for window, event_id, session, text, media, received_at, spec_raw in rows:
        resumed = await _attempt_media_resume(str(spec_raw or ""), window, event_id, media_fetcher) if media else None
        img_map: dict[str, list[str]] = {}
        if resumed and isinstance(resumed.get("images"), dict):
            img_map = resumed["images"]
        transcript = str((resumed or {}).get("transcript") or "").strip()
        file_note = str((resumed or {}).get("file_text") or "").strip()

        total_imgs = sum(len(v) for v in img_map.values())
        if total_imgs > 0:
            body = grounding.add_image_count(text, total_imgs)
        elif transcript:
            body = (f"{text}\n[语音] {transcript}" if text else f"[语音] {transcript}").strip()
        elif file_note:
            body = (f"{text}\n{file_note}" if text else file_note).strip()
        elif media:
            body = (text + f"\n[重启前收到{media}，内容未处理]").strip()
        else:
            body = text

        cur = await db.execute(
            "INSERT INTO messages(session,role,content,ts) VALUES (?,'user',?,?)",
            (session, body, received_at))
        msg_id = int(cur.lastrowid or 0)
        from app_core.storage import history_fts
        await history_fts.upsert_async(db, msg_id, session, "user", body)
        await db.execute(
            "INSERT INTO inbound_event_refs(window,event_id,message_id,turn_id) VALUES (?,?,?,'')",
            (window, event_id, msg_id))
        await remember_attachments(db, session, window, msg_id, img_map)
    await db.execute("DELETE FROM staged_inbound")
    return len(rows)


async def recover_reminders(db_path) -> int:
    """对重启时处于发送中（sent=2）的提醒按回执恢复：已送达置 1，未知置 -1，未发出退回 0。"""
    async with aiosqlite.connect(db_path, timeout=5) as db:
        has_rem = await (await db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='reminders'"
        )).fetchone()
        if not has_rem:
            return 0
        cur = await db.execute("SELECT id FROM reminders WHERE sent=2")
        stuck = [int(r[0]) for r in await cur.fetchall()]
        if not stuck:
            return 0
        fixed = 0
        for rid in stuck:
            ecur = await db.execute(
                "SELECT status FROM turn_effects WHERE kind=? ORDER BY id DESC LIMIT 1",
                (f"reminder:{rid}",))
            erow = await ecur.fetchone()
            st = str(erow[0]) if erow else ""
            if st == "delivered":
                new_sent = 1
            elif st in ("unknown", "pending"):
                new_sent = -1
            else:
                new_sent = 0
            await db.execute("UPDATE reminders SET sent=? WHERE id=?", (new_sent, rid))
            fixed += 1
        await db.commit()
        return fixed


async def recover_deliveries(db_path, is_owner, *, recorder=None) -> int:
    """恢复已确认但尚未入历史的正文（含普通回复、语音及主动追问），只修本地账本。"""
    if recorder is None:
        from app_core.storage.conversation_store import record_delivery as recorder

    async with aiosqlite.connect(db_path, timeout=2) as db:
        # 兼容旧版在回滚期间已记下某个回执的情形。逐段去重，避免吞掉同轮其余正文。
        await db.execute(
            "DELETE FROM unprojected_delivery WHERE reference<>'' AND EXISTS ("
            "SELECT 1 FROM turn_records t JOIN delivery_refs r ON r.session=t.session "
            "WHERE t.id=unprojected_delivery.turn_id AND r.platform_ref=unprojected_delivery.reference)")
        await db.commit()
        cur = await db.execute(
            "SELECT p.turn_id,t.session,p.text,p.reference,p.topic_key,p.topic FROM unprojected_delivery p "
            "JOIN turn_records t ON t.id=p.turn_id ORDER BY p.effect_id")
        rows = await cur.fetchall()
    grouped: dict[tuple[str, str, str, str], list[tuple[str, str]]] = {}
    for turn_id, session, text, reference, topic_key, topic in rows:
        grouped.setdefault((turn_id, session, str(topic_key or ""), str(topic or "")), []).append((text, reference))
    repaired = 0
    for (turn_id, session, topic_key, topic), parts in grouped.items():
        references = tuple((ref, text) for text, ref in parts if ref)
        await asyncio.to_thread(
            recorder, db_path, session,
            "".join(text for text, _ in parts),
            track_followup=is_owner(session), references=references,
            topic_key=topic_key, topic=topic, turn_id=turn_id)
        repaired += 1
    return repaired


async def start(turn_id: str, session: str, window: str, replaces: str = "", *, db_path=None) -> None:
    target = db_path or paths.CHAT_DB
    async with aiosqlite.connect(target, timeout=2) as db:
        await db.execute("INSERT OR REPLACE INTO turn_records VALUES (?,?,?,?,NULL,'running',?)",
                         (turn_id, session, window, time.time(), replaces))
        await db.commit()


async def finish(turn_id: str, status: str, *, db_path=None) -> None:
    target = db_path or paths.CHAT_DB
    async with aiosqlite.connect(target, timeout=2) as db:
        await db.execute("UPDATE turn_records SET status=?, ended_at=? WHERE id=?",
                         (status, time.time(), turn_id))
        await db.commit()


async def record_evidence(turn_id: str, kind: str, candidates: tuple[int, ...],
                          selected: tuple[int, ...], state_id: int, ambiguous: bool, *,
                          items: list[dict] | tuple[dict, ...] = ()) -> None:
    async with aiosqlite.connect(paths.CHAT_DB, timeout=0.5) as db:
        await db.execute(
            "INSERT OR REPLACE INTO turn_evidence(turn_id,kind,candidates,selected,state_id,ambiguous,items) "
            "VALUES (?,?,?,?,?,?,?)",
            (turn_id, kind, json.dumps(candidates), json.dumps(selected),
             state_id, int(ambiguous), json.dumps(list(items), ensure_ascii=False)))
        await db.commit()


async def begin_effect(turn_id: str, kind: str, *, db_path=None) -> int:
    target = db_path or paths.CHAT_DB
    async with aiosqlite.connect(target, timeout=2) as db:
        row = await db.execute(
            "INSERT INTO turn_effects(turn_id,kind,started_at,status) VALUES (?,?,?,'pending')",
            (turn_id, kind, time.time()))
        await db.commit()
        return int(row.lastrowid)


async def finish_effect(effect_id: int, status: str, reference: str = "", *,
                        text: str = "", topic_key: str = "", topic: str = "", db_path=None) -> None:
    target = db_path or paths.CHAT_DB
    async with aiosqlite.connect(target, timeout=2) as db:
        await db.execute("UPDATE turn_effects SET status=?, ended_at=?, reference=? WHERE id=?",
                         (status, time.time(), reference, effect_id))
        if status == "delivered" and text.strip():
            await db.execute(
                "INSERT INTO unprojected_delivery(effect_id,turn_id,text,reference,topic_key,topic) "
                "SELECT id,turn_id,?,reference,?,? FROM turn_effects WHERE id=?",
                (text, topic_key, topic, effect_id))
        await db.commit()


async def deliver(turn_id: str, kind: str, send, *, text: str = "",
                  topic_key: str = "", topic: str = "", db_path=None):
    effect = await begin_effect(turn_id, kind, db_path=db_path)
    try:
        result = await send()
    except (Exception, asyncio.CancelledError):
        await observe_effect(effect, "unknown", db_path=db_path)
        raise
    if is_delivered(result):
        status = "delivered"
    elif is_buffered(result):
        status = "buffered"
    else:
        status = "rejected" if result is False else "unknown"
    reference = result.reference if isinstance(result, Receipt) else ""
    visible = result.text if text and isinstance(result, Receipt) and result.text is not None else text
    await observe_effect(effect, status, reference, text=visible,
                         topic_key=topic_key, topic=topic, db_path=db_path)
    return result


async def observe_effect(effect: int, status: str, reference: str = "", *,
                         text: str = "", topic_key: str = "", topic: str = "", db_path=None) -> None:
    try:
        await asyncio.shield(finish_effect(effect, status, reference, text=text,
                                           topic_key=topic_key, topic=topic, db_path=db_path))
    except (aiosqlite.Error, sqlite3.Error):
        log.exception("外部动作结果写入失败，保留待核对记录 effect=%s", effect)


async def run_tool(turn_id: str, name: str, execute):
    effect = await begin_effect(turn_id, "tool:" + name)
    try:
        result = await execute()
    except (ValueError, TypeError, KeyError):
        await observe_effect(effect, "failed")
        raise
    except (Exception, asyncio.CancelledError):
        await observe_effect(effect, "unknown")
        raise
    from app_core.host.tool_policy import ToolResult
    await observe_effect(effect, result.status if isinstance(result, ToolResult) else "done")
    return result
