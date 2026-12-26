"""[orchestration] Initialize the SQLite conversation ledger shared by both application profiles."""
from contextlib import closing
import logging
import sqlite3
import time

import aiosqlite

from app_core.kernel import db as _db

log = logging.getLogger(__name__)


async def initialize(DB, extra_schema=None):
    DATA = DB.parent
    DATA.mkdir(parents=True, exist_ok=True)
    async with aiosqlite.connect(DB, timeout=15) as db:
        # chat.db 是写入最频繁的库（消息、用量、情绪、台账都在这里），而且
        # 同一进程里至少有十几个短连接在写。默认的 rollback journal 下一次写
        # 会挡住所有读，忙等 5 秒就抛 database is locked。
        # WAL 是**持久属性**，设一次就对之后所有连接生效；busy_timeout 是每连接的，
        # 所以关键写入点（remember / 调度 / agent 插件）另行设置。
        try:
            await db.execute("PRAGMA journal_mode=WAL")
            await db.execute("PRAGMA synchronous=NORMAL")
            await db.execute("PRAGMA busy_timeout=15000")
        except Exception as e:  # noqa: BLE001
            log.warning("chat.db 设置 WAL 失败（不影响启动）：%s", e)
        await db.execute(
            "CREATE TABLE IF NOT EXISTS messages ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT,"
            "session TEXT NOT NULL, role TEXT NOT NULL,"
            "content TEXT NOT NULL, ts REAL NOT NULL)")
        await db.execute("CREATE INDEX IF NOT EXISTS idx_session ON messages(session, id)")
        await db.execute("CREATE INDEX IF NOT EXISTS idx_messages_session_ts ON messages(session, ts)")
        await db.execute(
            "CREATE TABLE IF NOT EXISTS inbound_image_refs (session TEXT NOT NULL, "
            "platform_ref TEXT NOT NULL, message_id INTEGER NOT NULL, paths TEXT NOT NULL, "
            "PRIMARY KEY(session, platform_ref))")
        await db.execute("CREATE INDEX IF NOT EXISTS idx_inbound_image_message ON inbound_image_refs(message_id)")
        await db.execute(
            "CREATE TABLE IF NOT EXISTS inbound_image_windows ("
            "message_id INTEGER PRIMARY KEY, window TEXT NOT NULL)")
        await db.execute(
            "CREATE TABLE IF NOT EXISTS inbound_event_refs ("
            "window TEXT NOT NULL, event_id TEXT NOT NULL, message_id INTEGER NOT NULL,"
            "turn_id TEXT NOT NULL, PRIMARY KEY(window, event_id))")
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_inbound_event_message ON inbound_event_refs(message_id)")
        await db.execute(
            "CREATE TRIGGER IF NOT EXISTS delete_inbound_event_refs AFTER DELETE ON messages "
            "BEGIN DELETE FROM inbound_event_refs WHERE message_id=OLD.id; END")
        from app_core.storage import forget_policy, history_fts, turn_journal
        await forget_policy.init_schema(db)
        await turn_journal.init_schema(db)
        await history_fts.init_schema(db)
        await turn_journal.recover(db)
        recovered = await turn_journal.recover_inbound(db)
        await history_fts.sync_if_empty_async(db)
        await db.execute(
            "CREATE TRIGGER IF NOT EXISTS delete_inbound_image_window AFTER DELETE ON messages "
            "BEGIN DELETE FROM inbound_image_windows WHERE message_id=OLD.id; END")
        await db.execute(
            "CREATE TRIGGER IF NOT EXISTS delete_inbound_image_refs AFTER DELETE ON messages "
            "BEGIN DELETE FROM inbound_image_refs WHERE message_id=OLD.id; END")
        # 按角色扫时间的查询（主动消息的「他上次说话是什么时候」）现在走全表扫。
        # 行数还小，但这是纯增量成本为零的一行。
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_msg_role_ts ON messages(role, ts)")
        if extra_schema:
            await extra_schema(db)
        await db.execute("CREATE TABLE IF NOT EXISTS delivery_refs (session TEXT NOT NULL, "
                         "platform_ref TEXT NOT NULL, assistant_msg_id INTEGER NOT NULL, "
                         "text TEXT NOT NULL, PRIMARY KEY(session, platform_ref))")
        await db.execute("CREATE INDEX IF NOT EXISTS idx_delivery_refs_message ON delivery_refs(assistant_msg_id)")
        await db.execute("CREATE TRIGGER IF NOT EXISTS delete_delivery_refs AFTER DELETE ON messages "
                         "BEGIN DELETE FROM delivery_refs WHERE assistant_msg_id=OLD.id; END")
        # usage 表必须先建出来，下面补列的 ALTER 才有对象可改
        # （之前 CREATE 在 ALTER 之后：全新库上四条 ALTER 全被 except 吞掉，
        #  表里永远缺 latency_ms/cache_hit/cache_miss/purpose，/usage 直接崩）
        await db.execute(
            "CREATE TABLE IF NOT EXISTS usage ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, model TEXT, "
            "prompt_tokens INTEGER, completion_tokens INTEGER, "
            "retry_429 INTEGER DEFAULT 0)")
        for ddl in ("ALTER TABLE usage ADD COLUMN latency_ms INTEGER DEFAULT 0",
                    "ALTER TABLE usage ADD COLUMN cache_hit INTEGER DEFAULT 0",
                    "ALTER TABLE usage ADD COLUMN cache_miss INTEGER DEFAULT 0",
                    "ALTER TABLE usage ADD COLUMN retry_429 INTEGER DEFAULT 0",
                    "ALTER TABLE usage ADD COLUMN purpose TEXT DEFAULT ''"):
            try:
                await db.execute(ddl)
            except sqlite3.OperationalError as e:
                # 「列已存在」是正常迁移；其它（库锁/磁盘/语法）必须留痕，
                # 否则 usage 表会永远缺列，直到 /usage 崩了才发现。
                if "duplicate column" not in str(e).lower():
                    log.warning("chat.db 迁移失败：%s（%s）", ddl, e)
        # /usage 按时间窗口聚合，之前没有索引是整表扫（EXPLAIN 里是 SCAN usage）
        await db.execute("CREATE INDEX IF NOT EXISTS idx_usage_ts ON usage(ts)")
        # 跨进程/跨重启的任务锁：抢到才执行，避免重启重跑、多实例重复
        await db.execute(
            "CREATE TABLE IF NOT EXISTS locks (name TEXT PRIMARY KEY, ts REAL NOT NULL)")
        try:
            # 持有者：过期锁被别的进程抢走后，原持有者 release 不能删别人的锁
            await db.execute("ALTER TABLE locks ADD COLUMN owner TEXT")
        except Exception:  # noqa: BLE001
            pass
        # prompt 快照：出问题时能对上「当时到底发了什么」。
        # 正文存最近 100 条（约 600KB 封顶）——只留哈希的话，事后根本查不了。
        await db.execute(
            "CREATE TABLE IF NOT EXISTS prompt_log ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, session TEXT, "
            "sha TEXT, chars INTEGER, flags TEXT, body TEXT, blocks TEXT)")
        try:
            await db.execute("ALTER TABLE prompt_log ADD COLUMN body TEXT")
        except Exception:  # noqa: BLE001
            pass          # 已经有了
        try:
            # 分块记账：每块各占多少字符。不记这个，就没人答得上
            # 「现在一轮 prompt 里各块各占多少」——膨胀只能靠感觉。
            await db.execute("ALTER TABLE prompt_log ADD COLUMN blocks TEXT")
        except Exception:  # noqa: BLE001
            pass          # 已经有了
        await db.commit()
    return recovered


def record_delivery(db, session: str, text: str, *, track_followup: bool = False,
                    references: tuple[tuple[str, str], ...] = (),
                    topic_key: str = "", topic: str = "", turn_id: str = "") -> int:
    """将已发送的正文、引用写进同一个 SQLite 事务。"""
    references = tuple(dict(references).items())
    with closing(_db.connect(db, timeout=15.0)) as c, c:
        # 先拿写锁，让重复平台回执的检查和插入串行。
        c.execute("BEGIN IMMEDIATE")
        for reference, _ in references:
            existing = c.execute(
                "SELECT assistant_msg_id FROM delivery_refs WHERE session=? AND platform_ref=?",
                (session, reference)).fetchone()
            if existing:
                if turn_id:
                    c.execute("DELETE FROM unprojected_delivery WHERE turn_id=?", (turn_id,))
                return int(existing[0])
        now = time.time()
        msg_id = c.execute(
            "INSERT INTO messages(session, role, content, ts) VALUES (?,'assistant',?,?)",
            (session, text, now)).lastrowid
        from app_core.storage import history_fts
        history_fts.upsert_sync(c, int(msg_id or 0), session, "assistant", text)
        c.executemany(
            "INSERT INTO delivery_refs(session, platform_ref, assistant_msg_id, text) VALUES (?,?,?,?)",
            [(session, reference, msg_id, segment) for reference, segment in references])
        if turn_id:
            c.execute("INSERT INTO turn_deliveries(message_id,turn_id) VALUES (?,?)", (msg_id, turn_id))
            c.execute("DELETE FROM unprojected_delivery WHERE turn_id=?", (turn_id,))
        return int(msg_id)
