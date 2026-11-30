"""[orchestration] 保存私聊回合和独立投递尝试，沿用旧版聊天历史。"""
from __future__ import annotations

import asyncio
import json
import logging
import time

import aiosqlite

from app_core import paths
from app_core.delivery import Receipt, is_buffered, is_delivered

log = logging.getLogger("qqbot.turn_journal")


async def init_schema(db) -> None:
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
        "CREATE TABLE IF NOT EXISTS turn_deliveries (message_id INTEGER PRIMARY KEY, turn_id TEXT NOT NULL)")
    await db.execute(
        "CREATE TRIGGER IF NOT EXISTS delete_turn_delivery AFTER DELETE ON messages "
        "BEGIN DELETE FROM turn_deliveries WHERE message_id=OLD.id; END")
    await db.execute(
        "CREATE TABLE IF NOT EXISTS turn_evidence (turn_id TEXT PRIMARY KEY, kind TEXT NOT NULL,"
        "candidates TEXT NOT NULL, selected TEXT NOT NULL, state_id INTEGER NOT NULL, ambiguous INTEGER NOT NULL)")


async def recover(db) -> None:
    """单进程接管数据库时，未记下结果的外部动作只标为未知。"""
    now = time.time()
    await db.execute("UPDATE turn_effects SET status='unknown', ended_at=? WHERE status='pending'", (now,))
    await db.execute("UPDATE turn_records SET status='interrupted', ended_at=? WHERE status='running'", (now,))


async def start(turn_id: str, session: str, window: str, replaces: str = "") -> None:
    async with aiosqlite.connect(paths.CHAT_DB, timeout=2) as db:
        await db.execute("INSERT INTO turn_records VALUES (?,?,?,?,NULL,'running',?)",
                         (turn_id, session, window, time.time(), replaces))
        await db.commit()


async def finish(turn_id: str, status: str) -> None:
    async with aiosqlite.connect(paths.CHAT_DB, timeout=2) as db:
        await db.execute("UPDATE turn_records SET status=?, ended_at=? WHERE id=?",
                         (status, time.time(), turn_id))
        await db.commit()


async def record_evidence(turn_id: str, kind: str, candidates: tuple[int, ...],
                          selected: tuple[int, ...], state_id: int, ambiguous: bool) -> None:
    async with aiosqlite.connect(paths.CHAT_DB, timeout=0.1) as db:
        await db.execute(
            "INSERT OR REPLACE INTO turn_evidence VALUES (?,?,?,?,?,?)",
            (turn_id, kind, json.dumps(candidates), json.dumps(selected), state_id, int(ambiguous)))
        await db.commit()


async def begin_effect(turn_id: str, kind: str) -> int:
    async with aiosqlite.connect(paths.CHAT_DB, timeout=2) as db:
        row = await db.execute(
            "INSERT INTO turn_effects(turn_id,kind,started_at,status) VALUES (?,?,?,'pending')",
            (turn_id, kind, time.time()))
        await db.commit()
        return int(row.lastrowid)


async def finish_effect(effect_id: int, status: str, reference: str = "") -> None:
    async with aiosqlite.connect(paths.CHAT_DB, timeout=2) as db:
        await db.execute("UPDATE turn_effects SET status=?, ended_at=?, reference=? WHERE id=?",
                         (status, time.time(), reference, effect_id))
        await db.commit()


async def deliver(turn_id: str, kind: str, send):
    effect = await begin_effect(turn_id, kind)
    try:
        result = await send()
    except (Exception, asyncio.CancelledError):
        await observe_effect(effect, "unknown")
        raise
    if is_delivered(result):
        status = "delivered"
    elif is_buffered(result):
        status = "buffered"
    else:
        status = "rejected" if result is False else "unknown"
    reference = result.reference if isinstance(result, Receipt) else ""
    await observe_effect(effect, status, reference)
    return result


async def observe_effect(effect: int, status: str, reference: str = "") -> None:
    try:
        await asyncio.shield(finish_effect(effect, status, reference))
    except aiosqlite.Error:
        log.exception("外部动作结果写入失败，保留待核对记录 effect=%s", effect)


async def run_tool(turn_id: str, name: str, execute):
    effect = await begin_effect(turn_id, "tool:" + name)
    try:
        result = await execute()
    except (Exception, asyncio.CancelledError):
        await observe_effect(effect, "unknown")
        raise
    # 工具目前返回文字。记录处理器正常返回，具体执行结果仍由工具审计解释。
    await observe_effect(effect, "returned")
    return result
