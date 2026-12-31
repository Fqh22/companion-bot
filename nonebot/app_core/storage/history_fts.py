"""[infra] L0 原话库（chat.db messages）的 SQLite FTS5 中文全文索引。

设计原则：
1. messages 表仍是唯一真相源，messages_fts 只是可随时重建的派生索引；
2. 无外部依赖（不引入 jieba）：连续汉字做 2-gram，英文/数字小写保留；
3. 删除走 SQLite AFTER DELETE 触发器，/forget raw:<id> 删除原话时自动清理索引；
4. 若当前 SQLite 编译未启用 FTS5，所有函数静默降级，不阻断主链路。
"""
from __future__ import annotations

import logging
from contextlib import closing
import re
import sqlite3
from pathlib import Path

log = logging.getLogger("qqbot.chat")

_TOKEN_RE = re.compile(r"[A-Za-z0-9_]+|[\u4e00-\u9fff]+")
_CJK_RE = re.compile(r"[\u4e00-\u9fff]")

_CREATE_FTS_SQL = (
    "CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5("
    "session UNINDEXED, role UNINDEXED, tokens, tokenize='unicode61')"
)
_CREATE_DEL_TRIGGER_SQL = (
    "CREATE TRIGGER IF NOT EXISTS delete_messages_fts AFTER DELETE ON messages "
    "BEGIN DELETE FROM messages_fts WHERE rowid=OLD.id; END"
)


def tokenize_cjk(text: str) -> str:
    """将文本转为适合 FTS5 unicode61 的中文 2-gram + 英文词元串。"""
    tokens: list[str] = []
    for part in _TOKEN_RE.findall(text or ""):
        if _CJK_RE.match(part):
            if len(part) == 1:
                tokens.append(part)
            else:
                tokens.extend(part[i:i + 2] for i in range(len(part) - 1))
                if len(part) <= 8:
                    tokens.append(part)
        else:
            tokens.append(part.lower())
    return " ".join(tokens)


def build_match_query(query: str) -> str:
    """把用户查询转为 FTS5 MATCH 表达式。

    - 单个词内用 AND（保证中文词的所有 2-gram 同时命中，避免单字噪声）；
    - 空格分隔的多个词之间用 OR，交给 bm25() 把同时命中多词的行排到前面；
    - 仅含单汉字时返回空串，让调用方回落到精确子串扫描。
    """
    raw = (query or "").strip()
    if not raw:
        return ""
    groups: list[str] = []
    for chunk in raw.split():
        parts = _TOKEN_RE.findall(chunk)
        toks: list[str] = []
        for part in parts:
            if _CJK_RE.match(part):
                if len(part) < 2:
                    continue
                toks.extend(part[i:i + 2] for i in range(len(part) - 1))
            elif len(part) >= 2:
                toks.append(part.lower())
        seen: list[str] = []
        for t in toks:
            if t not in seen:
                seen.append(t)
        if seen:
            expr = " AND ".join('"' + t.replace('"', '""') + '"' for t in seen[:12])
            groups.append(f"({expr})" if len(seen) > 1 else expr)
    return " OR ".join(groups[:6])


async def init_schema(db) -> bool:
    """在 chat.db 中建好 messages_fts 虚表与删除同步触发器；不支持 FTS5 时返回 False。"""
    try:
        await db.execute(_CREATE_FTS_SQL)
        await db.execute(_CREATE_DEL_TRIGGER_SQL)
        return True
    except sqlite3.OperationalError as exc:
        log.warning("messages_fts 初始化失败（降级为 LIKE 扫描）：%s", exc)
        return False


def init_schema_sync(conn: sqlite3.Connection) -> bool:
    """同步版 schema 初始化（供迁移脚本与离线工具使用）。"""
    try:
        conn.execute(_CREATE_FTS_SQL)
        conn.execute(_CREATE_DEL_TRIGGER_SQL)
        return True
    except sqlite3.OperationalError as exc:
        log.warning("messages_fts 初始化失败（降级为 LIKE 扫描）：%s", exc)
        return False


async def upsert_async(db, msg_id: int, session: str, role: str, content: str) -> None:
    """在现有异步事务内增量写入/更新一条消息的 FTS5 索引。"""
    if not msg_id or role not in ("user", "assistant"):
        return
    tokens = tokenize_cjk(content)
    try:
        await db.execute("DELETE FROM messages_fts WHERE rowid=?", (int(msg_id),))
        if tokens:
            await db.execute(
                "INSERT INTO messages_fts(rowid, session, role, tokens) VALUES (?, ?, ?, ?)",
                (int(msg_id), session, role, tokens),
            )
    except sqlite3.OperationalError:
        return


def upsert_sync(conn: sqlite3.Connection, msg_id: int, session: str, role: str, content: str) -> None:
    """在现有同步事务内增量写入/更新一条消息的 FTS5 索引。"""
    if not msg_id or role not in ("user", "assistant"):
        return
    tokens = tokenize_cjk(content)
    try:
        conn.execute("DELETE FROM messages_fts WHERE rowid=?", (int(msg_id),))
        if tokens:
            conn.execute(
                "INSERT INTO messages_fts(rowid, session, role, tokens) VALUES (?, ?, ?, ?)",
                (int(msg_id), session, role, tokens),
            )
    except sqlite3.OperationalError:
        return


async def sync_if_empty_async(db) -> int:
    """首次启用 FTS5 时，若 messages_fts 为空而 messages 非空，自动补建索引。"""
    try:
        cur = await db.execute("SELECT 1 FROM messages_fts LIMIT 1")
        if await cur.fetchone() is not None:
            return 0
        cur = await db.execute(
            "SELECT id, session, role, content FROM messages WHERE role IN ('user', 'assistant')"
        )
        rows = await cur.fetchall()
        if not rows:
            return 0
        batch = [
            (int(mid), sess, role, tok)
            for mid, sess, role, content in rows
            if (tok := tokenize_cjk(str(content or "")))
        ]
        if batch:
            await db.executemany(
                "INSERT INTO messages_fts(rowid, session, role, tokens) VALUES (?, ?, ?, ?)",
                batch,
            )
        return len(batch)
    except sqlite3.OperationalError:
        return 0


def rebuild_sync(db_path: Path) -> int:
    """全量重建 chat.db 的 messages_fts 索引，返回写入行数。"""
    if not db_path.exists():
        return 0
    with closing(sqlite3.connect(db_path, timeout=15)) as conn, conn:
        if not init_schema_sync(conn):
            return 0
        conn.execute("DELETE FROM messages_fts")
        rows = conn.execute(
            "SELECT id, session, role, content FROM messages WHERE role IN ('user', 'assistant')"
        ).fetchall()
        batch = [
            (int(mid), sess, role, tok)
            for mid, sess, role, content in rows
            if (tok := tokenize_cjk(str(content or "")))
        ]
        if batch:
            conn.executemany(
                "INSERT INTO messages_fts(rowid, session, role, tokens) VALUES (?, ?, ?, ?)",
                batch,
            )
        conn.commit()
        return len(batch)


async def search_async(db, session: str, query: str, limit: int = 20, *,
                       before_id: int = 0,
                       roles: tuple[str, ...] = ("user", "assistant")) -> list[tuple[int, str, str, float]]:
    """按 BM25 检索本会话原话；支持下推 roles 与 before_id 避免滑窗内热词挤占候选。"""
    match_expr = build_match_query(query)
    if not (session and match_expr):
        return []
    allowed = tuple(r for r in roles if r in ("user", "assistant")) or ("user", "assistant")
    role_ph = ",".join("?" for _ in allowed)
    id_sql, id_args = (" AND m.id < ?", (int(before_id),)) if int(before_id or 0) > 0 else ("", ())
    try:
        cur = await db.execute(
            f"SELECT m.id, m.role, m.content, m.ts "
            f"FROM messages_fts f JOIN messages m ON m.id = f.rowid "
            f"WHERE m.session = ? AND m.role IN ({role_ph}) AND f.session=m.session AND f.role=m.role{id_sql} "
            f"AND messages_fts MATCH ? "
            f"ORDER BY bm25(messages_fts), m.id DESC LIMIT ?",
            (session, *allowed, *id_args, match_expr, max(1, int(limit or 20))),
        )
        rows = await cur.fetchall()
        return [(int(r[0]), str(r[1]), str(r[2] or ""), float(r[3] or 0.0)) for r in rows]
    except sqlite3.OperationalError:
        return []
