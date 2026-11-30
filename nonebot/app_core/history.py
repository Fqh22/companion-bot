"""[orchestration] 会话历史：读写 chat.db 的 messages / session_digest 之外的那部分。

从 chat.py 拆出来的原因：这一组只依赖「库 + 时间 + 管理员身份」，是纯粹的存储层，
和人格、LLM、回复编排无关；Mixin 组合：ChatCore(HistoryMixin, SummaryMixin, ChatTurnMixin)。

DB 仍是模块级常量（与 chat.py 同源）：测试要隔离数据根，补本模块的 DB。
"""
from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import time
from pathlib import Path

import aiosqlite

from app_core import paths as _paths
from app_core.grounding import CAPTION_MARK
from app_core import prompt as prompt_mod, recall_context

log = logging.getLogger("qqbot.chat")

DB = _paths.DATA / "chat.db"
_clip = prompt_mod.clip


def prompt_blocks(msgs: list[dict]) -> list[dict]:
    """把一份 messages 拆成「块账」：每块是什么、占多少字符。

    从 chat.py 搬来（只被 _log_prompt 用）：块边界就是 message 边界——
    prompt.py 里每个注入块都是一条独立 system。label 取首行前 16 字。
    """
    out: list[dict] = []
    for i, m in enumerate(msgs or []):
        c = m.get("content")
        if isinstance(c, str):
            chars = len(c)
            label = " ".join(c.split())[:16]
        else:
            chars = len(json.dumps(c, ensure_ascii=False))
            label = "[多模态]"
        out.append({"i": i, "role": str(m.get("role") or ""),
                    "chars": chars, "label": label or "(空)"})
    return out


class HistoryMixin:

    async def history(self, session: str, max_chars: int | None = None,
                      max_items: int | None = None) -> list[dict]:
        """从最近往前取，按字符预算截断（至少保留最近 2 条）。"""
        budget = max_chars or self.history_max_chars
        limit = max_items or self.history_max_items
        async with aiosqlite.connect(DB, timeout=15) as db:
            cur = await db.execute(
                "SELECT role, content, ts FROM messages "
                "WHERE session=? ORDER BY id DESC LIMIT ?",
                (session, limit))
            rows = await cur.fetchall()
        picked, used = [], 0
        for role, content, ts in rows:
            # 先按单条上限压缩，再计入预算：否则一条超长消息会把整段预算吃光
            shown = _clip(content, self.history_item_max)
            c = len(shown)
            if picked and used + c > budget:
                break
            # ts 跟着走：prompt 要用**每条消息自己的时间**标日期 / 换算相对日期
            # （2026-11-22）。库里存的仍是原话，日期只在送给模型的那份副本里。
            picked.append({"role": role, "content": shown, "ts": float(ts or 0)})
            used += c
        return list(reversed(picked))

    async def history_evidence(self, session: str, text: str, kind: str, *,
                               before: int, reference: str | None, semantic: set[int],
                               now: float) -> recall_context.Selection:
        """读取同一主人会话的有限候选和原始证据，不写入派生副本。"""
        if not self._is_owner(session):
            return recall_context.Selection(kind)
        bound = before or 2**63 - 1
        bounds = recall_context.time_bounds(text, now)
        ref_id = 0
        async with aiosqlite.connect(DB, timeout=1) as db:
            if reference:
                cur = await db.execute(
                    "SELECT m.id FROM messages m JOIN ("
                    "SELECT message_id AS id FROM inbound_image_refs WHERE session=? AND platform_ref=? "
                    "UNION ALL SELECT assistant_msg_id FROM delivery_refs WHERE session=? AND platform_ref=?"
                    ") r ON r.id=m.id WHERE m.session=? AND m.id<? LIMIT 1",
                    (session, reference, session, reference, session, bound))
                row = await cur.fetchone()
                ref_id = int(row[0]) if row else 0

            select = ("SELECT m.id,m.role,substr(m.content,1,1800),m.ts,"
                      "EXISTS (SELECT 1 FROM inbound_image_refs r "
                      "WHERE r.session=m.session AND r.message_id=m.id) "
                      "FROM messages m WHERE m.session=? AND m.id<? AND m.role IN ('user','assistant')")
            args = (session, bound)
            if bounds:
                cur = await db.execute(select + " AND m.ts>=? AND m.ts<? ORDER BY m.id DESC LIMIT 1600",
                                       (*args, *bounds))
            else:
                cur = await db.execute(select + " ORDER BY m.id DESC LIMIT ?", (*args, 1600))
            found = {row[0]: row for row in await cur.fetchall()}
            # 近期窗口之外也可按明确主题找原话。连接超出回合预算时中止扫描。
            if not bounds and not reference and (query_terms := recall_context.terms(text)):
                until = time.monotonic() + 0.15
                await db.set_progress_handler(lambda: int(time.monotonic() > until), 1000)
                anchors = sorted(query_terms, key=lambda term: (-len(term), term))[:8]
                where = " OR ".join("instr(lower(m.content),?)>0" for _ in anchors)
                try:
                    cur = await db.execute(select + f" AND ({where}) ORDER BY m.id DESC LIMIT 96",
                                           (*args, *anchors))
                    found.update((row[0], row) for row in await cur.fetchall())
                except sqlite3.OperationalError as exc:
                    if getattr(exc, "sqlite_errorcode", None) != sqlite3.SQLITE_INTERRUPT:
                        raise
                finally:
                    await db.set_progress_handler(None, 0)
            # 从语义命中的长期记忆回到其原始来源；较早的命中也读取前后相邻消息。
            for mid in sorted(semantic | ({ref_id} if ref_id else set()), reverse=True)[:16]:
                for op, order in (("<=", "DESC"), (">", "ASC")):
                    cur = await db.execute(select + f" AND m.id{op}? ORDER BY m.id {order} LIMIT 3",
                                           (*args, mid))
                    found.update((row[0], row) for row in await cur.fetchall())
        from app_core import forget_policy

        rows = [
            recall_context.Message(
                int(mid), role, body, float(ts),
                bool(image) or CAPTION_MARK in body or "附了" in body and "张图" in body,
            )
            for mid, role, body, ts, image in (found[k] for k in sorted(found))
            if not forget_policy.is_suppressed(msg_ids=(int(mid),), text=body, db_path=DB)
        ]
        return recall_context.select(rows, text, kind, reference=ref_id, semantic=semantic,
                                     now=now, bounds=bounds)

    async def history_evidence_images(self, session: str, message_id: int, *, window: str = "") -> list[str]:
        """重新校验同一会话的图片指针与本地文件。"""
        if not self._is_owner(session):
            return []
        async with aiosqlite.connect(DB, timeout=1) as db:
            cur = await db.execute(
                "SELECT platform_ref FROM inbound_image_refs WHERE session=? AND message_id=? "
                "AND (?='' OR message_id IN (SELECT message_id FROM inbound_image_windows WHERE window=?))",
                (session, message_id, window, window))
            for reference, in await cur.fetchall():
                image = await self.recalled_image(session, reference)
                if image and image["paths"]:
                    return image["paths"][:2]
        return []

    async def image_history(self, session: str, limit: int = 12, *, window: str = "") -> list[dict]:
        """回查本会话近期有图注的原消息，独立于普通上下文窗口。"""
        from app_core import forget_policy

        async with aiosqlite.connect(DB, timeout=15) as db:
            cur = await db.execute(
                "SELECT m.id, m.content, m.ts, COALESCE(w.window, '') FROM messages m "
                "LEFT JOIN inbound_image_windows w ON w.message_id=m.id "
                "WHERE m.session=? AND m.role='user' "
                "AND m.ts>=? AND instr(m.content, '｜图注：')>0 "
                "AND (?='' OR w.window=?) "
                "ORDER BY m.id DESC LIMIT ?",
                (session, time.time() - 30 * 86400, window, window, limit))
            rows = await cur.fetchall()
        return [
            {"id": row[0], "content": row[1], "ts": row[2], "window": row[3]}
            for row in rows
            if not forget_policy.is_suppressed(msg_ids=(int(row[0]),), text=row[1], db_path=DB)
        ]

    async def resolve_reference_speaker(self, session: str, reference: str | None) -> str:
        """核实平台引用是否指向本会话已登记的用户入站或机器人送达记录。"""
        if not (session and reference):
            return ""
        plat, _, raw_evt = reference.partition(":")
        evt = raw_evt or reference
        async with aiosqlite.connect(DB, timeout=2) as db:
            cur = await db.execute(
                "SELECT 1 FROM delivery_refs WHERE session=? AND platform_ref=? LIMIT 1",
                (session, reference),
            )
            if await cur.fetchone():
                return "assistant"
            cur = await db.execute(
                "SELECT 1 FROM inbound_image_refs WHERE session=? AND platform_ref=? LIMIT 1",
                (session, reference),
            )
            if await cur.fetchone():
                return "user"
            cur = await db.execute(
                "SELECT 1 FROM inbound_event_refs r JOIN messages m ON m.id=r.message_id "
                "WHERE m.session=? AND r.event_id=? AND (?='' OR r.window LIKE ? || ':%') LIMIT 1",
                (session, evt, plat, plat),
            )
            if await cur.fetchone():
                return "user"
        return ""

    async def existing_message_ids(self, ids: tuple[int, ...] | list[int], *, session: str = "") -> set[int] | None:
        clean = sorted({int(x) for x in (ids or ()) if str(x).isdigit() and int(x) > 0})
        if not clean:
            return None
        placeholders = ",".join("?" for _ in clean)
        async with aiosqlite.connect(DB, timeout=2) as db:
            if session:
                cur = await db.execute("SELECT COALESCE(MAX(id), 0) FROM messages WHERE session=?", (session,))
            else:
                cur = await db.execute("SELECT COALESCE(MAX(id), 0) FROM messages")
            max_row = await cur.fetchone()
            max_id = int((max_row or [0])[0] or 0)
            if max_id <= 0:
                return None
            cur = await db.execute(f"SELECT id FROM messages WHERE id IN ({placeholders})", clean)
            found = {int(r[0]) for r in await cur.fetchall()}
            found.update(x for x in clean if x > max_id)
            return found

    async def search_user_messages(self, session: str, query: str, limit: int = 3) -> list[dict]:
        """按关键词查本会话用户原话候选（供 /forget raw:<id> 两步确认）。"""
        from app_core import forget_policy

        q = (query or "").strip().lower()
        if not (session and q):
            return []
        async with aiosqlite.connect(DB, timeout=5) as db:
            cur = await db.execute(
                "SELECT id, content, ts FROM messages WHERE session=? AND role='user' "
                "AND instr(lower(content), ?)>0 ORDER BY id DESC LIMIT ?",
                (session, q, max(1, int(limit) * 2)),
            )
            rows = await cur.fetchall()
        out = [
            {"id": int(r[0]), "content": str(r[1]), "ts": float(r[2] or 0.0)}
            for r in rows
            if not forget_policy.is_suppressed(msg_ids=(int(r[0]),), text=str(r[1]), db_path=DB)
        ]
        return out[:max(1, int(limit))]

    async def recalled_image(self, session: str, reference: str, *, window: str = "") -> dict | None:
        if window and reference.partition(":")[0] != window.partition(":")[0]:
            return None
        async with aiosqlite.connect(DB, timeout=15) as db:
            cur = await db.execute(
                "SELECT m.id, m.content, m.ts, r.paths FROM inbound_image_refs r JOIN messages m "
                "ON m.id=r.message_id AND m.session=r.session "
                "LEFT JOIN inbound_image_windows w ON w.message_id=r.message_id "
                "WHERE r.session=? AND r.platform_ref=? AND (?='' OR w.window IS NULL OR w.window=?)",
                (session, reference, window, window))
            row = await cur.fetchone()
        if not row:
            return None
        from app_core import files

        base = files.SAVE_DIR.resolve()
        paths = [(base / name).resolve() for name in json.loads(row[3])]
        return {"id": row[0], "content": row[1], "ts": row[2],
                "paths": [str(path) for path in paths if path.is_relative_to(base) and path.is_file()]}

    async def trailing_unanswered_images(self, session: str, max_age: float = 90.0, *,
                                         window: str = "") -> list[str]:
        """若最新一条消息是刚发不久且未回复的用户发图，返回其有效本地图片路径。"""
        async with aiosqlite.connect(DB, timeout=15) as db:
            cur = await db.execute(
                "SELECT id, role, ts FROM messages WHERE session=? ORDER BY id DESC LIMIT 1",
                (session,))
            last = await cur.fetchone()
            if not last or last[1] != "user" or time.time() - float(last[2] or 0) > max_age:
                return []
            cur = await db.execute(
                "SELECT paths FROM inbound_image_refs WHERE session=? AND message_id=? "
                "AND (?='' OR message_id IN (SELECT message_id FROM inbound_image_windows WHERE window=?))",
                (session, int(last[0]), window, window))
            rows = await cur.fetchall()
        if not rows:
            return []
        from app_core import files

        base = files.SAVE_DIR.resolve()
        out: list[str] = []
        for (raw,) in rows:
            for name in json.loads(raw):
                path = (base / name).resolve()
                if path.is_relative_to(base) and path.is_file() and str(path) not in out:
                    out.append(str(path))
        return out

    async def save_image_references(self, session: str, row_id: int, sources: dict[str, list[str]], *,
                                    window: str = "") -> None:
        from app_core import files

        base = files.SAVE_DIR.resolve()
        rows = []
        for reference, paths in sources.items():
            relative = [str(path.relative_to(base)) for name in paths if
                        (path := Path(name).resolve()).is_relative_to(base) and path.is_file()]
            if relative:
                rows.append((session, reference, row_id, json.dumps(relative)))
        if rows:
            async with aiosqlite.connect(DB, timeout=15) as db:
                await db.executemany("INSERT OR IGNORE INTO inbound_image_refs "
                                     "(session, platform_ref, message_id, paths) VALUES (?, ?, ?, ?)", rows)
                if window:
                    await db.execute("INSERT OR IGNORE INTO inbound_image_windows VALUES (?, ?)",
                                     (row_id, window))
                await db.commit()

    async def message_ts(self, row_id: int) -> float:
        """某条消息的落库时间戳；拿不到返回 0。

        即时记忆（memory_instant）写库时要把「我下周三面试」换算成绝对日期，
        基准必须是**这条消息的时间**，不是写记忆那一刻——两者跨午夜时差一天。
        """
        if not row_id:
            return 0.0
        try:
            async with aiosqlite.connect(DB, timeout=15) as db:
                cur = await db.execute(
                    "SELECT ts FROM messages WHERE id=?", (int(row_id),))
                row = await cur.fetchone()
        except Exception:  # noqa: BLE001
            return 0.0
        return float((row or [0])[0] or 0)

    async def last_user_ts(self, session: str) -> float:
        """上一条用户消息的时间戳。本轮消息还没写，所以不用 before_id 排除。

        reason：gap 原来依赖「本轮刚写入的 id」，导致写库必须发生在 prepare。
        改成读「上一条的时间」之后，写库才能整体挪到 POST_WRITE。
        """
        try:
            async with aiosqlite.connect(DB, timeout=15) as db:
                cur = await db.execute(
                    "SELECT MAX(ts) FROM messages WHERE session=? AND role='user'",
                    (session,))
                row = await cur.fetchone()
        except Exception:  # noqa: BLE001
            return 0.0
        return float((row or [0])[0] or 0)

    async def gap_hours(self, session: str, before_id: int = 0) -> float:
        """距他上一条消息过去多久（小时）。before_id 用来排除本轮刚写进去的那条。"""
        sql = "SELECT MAX(ts) FROM messages WHERE session=? AND role='user'"
        args: list = [session]
        if before_id:
            sql += " AND id<?"
            args.append(before_id)
        try:
            async with aiosqlite.connect(DB, timeout=15) as db:
                cur = await db.execute(sql, args)
                row = await cur.fetchone()
        except Exception:  # noqa: BLE001
            return 0.0
        last = float((row or [0])[0] or 0)
        return max(0.0, (time.time() - last) / 3600.0) if last else 0.0

    def _is_owner(self, session: str) -> bool:
        """这个会话是不是他本人。

        **没配可信身份时不是本人**。以前这里 return True（"总比哑掉好"），
        代价是配置被清空或新环境漏配时，任意会话都能拿到私有记忆和写工具——
        权限边界不能靠"应该配了"来保证。现在缺省退成普通对话：
        仍能聊，但没有主人记忆、没有写工具、不发主动消息；启动自检会报配置缺失。
        """
        ids = ([self.admin_uid] if self.admin_uid else []) + list(self.admin_ids)
        if ids and any(session == f"private:{uid}" for uid in ids):
            return True
        # 其他平台没有 QQ 号可共用时，用平台自己的主人会话
        # （如 feishu.owner_open_id → "feishu:<open_id>"）。
        # 这些是配置里明确写下的可信身份，不是"空配置默认放行"。
        return session in getattr(self, "platform_owner_sessions", set())

    def is_owner(self, session: str) -> bool:
        """公共只读入口：插件判断会话身份用这个，不直接碰 _is_owner。"""
        return self._is_owner(session)

    def private_session(self) -> str:
        """主人会话的唯一解析入口（与 config.owner_session 口径一致）。

        QQ / admin.identities 优先；只配飞书主人时退回平台会话
        feishu:<open_id>。都没有时返回空串，调用方必须把它当成「没有可信
        主人会话」而不是「查所有用户」。
        """
        uid = self.admin_uid or (self.admin_ids[0] if self.admin_ids else "")
        if uid:
            return f"private:{uid}"
        return getattr(self, "platform_owner_session", "") or ""

    async def inbound_recorded(self, window: str, event_id: str) -> bool:
        if not (window and event_id):
            return False
        async with aiosqlite.connect(DB, timeout=2) as db:
            cur = await db.execute("SELECT 1 FROM inbound_event_refs WHERE window=? AND event_id=?",
                                   (window, event_id))
            return await cur.fetchone() is not None

    async def stage_inbound(self, session: str, window: str, event_id: str, text: str,
                            *, media: str = "", attachment_spec: dict | None = None) -> bool:
        """在等待连发、下载和转写之前持久化可恢复的最小输入与附件续传描述。"""
        if not event_id:
            return True
        spec_json = json.dumps(attachment_spec, ensure_ascii=False) if attachment_spec else ""
        async with aiosqlite.connect(DB, timeout=2) as db:
            cur = await db.execute(
                "INSERT OR IGNORE INTO staged_inbound(window,event_id,session,text,media,received_at,attachment_spec) "
                "SELECT ?,?,?,?,?,?,? WHERE NOT EXISTS "
                "(SELECT 1 FROM inbound_event_refs WHERE window=? AND event_id=?)",
                (window, event_id, session, text, media, time.time(), spec_json, window, event_id))
            await db.commit()
            return cur.rowcount == 1

    async def persist_inbound(self, session: str, content: str, *, window: str = "",
                              event_ids: tuple[str, ...] = (), turn_id: str = "") -> int:
        """读完历史后、生成前落用户消息。

        生成超时如果发生在 POST_WRITE 之前，下一轮会读不到这句。
        必须在 history() 之后调用，否则同一句会进 prompt 两遍。
        """
        if not (session and (content or "").strip()):
            return 0
        if window and event_ids:
            async with aiosqlite.connect(DB, timeout=15) as db:
                cur = await db.execute(
                    "INSERT INTO messages(session, role, content, ts) VALUES (?,'user',?,?)",
                    (session, content, time.time()))
                message_id = int(cur.lastrowid or 0)
                await db.executemany(
                    "INSERT INTO inbound_event_refs(window,event_id,message_id,turn_id) VALUES (?,?,?,?)",
                    [(window, event_id, message_id, turn_id) for event_id in event_ids])
                await db.executemany("DELETE FROM staged_inbound WHERE window=? AND event_id=?",
                                     [(window, event_id) for event_id in event_ids])
                await db.commit()
                return message_id
        try:
            return await self.remember_safe(session, "user", content) or 0
        except Exception:  # noqa: BLE001
            return 0

    def note_user_active(self, session: str) -> None:
        """入站一进队列就记活跃。reply() 才记的话，排队那一两秒主动消息还会插进来。"""
        try:
            from app_core import inflight
            inflight.note_inbound(session)
        except Exception:  # noqa: BLE001
            return

    def note_followup_asked(self, text: str, msg_id: int = 0) -> None:
        """实际发出的助手文本如果在问某条跟进，和主动消息共用提问记录。"""
        try:
            from app_core import followup
            followup.note_asked(text, msg_id=msg_id)
        except Exception:  # noqa: BLE001
            return

    async def record_delivery(self, session: str, text: str, *,
                              references: tuple[tuple[str, str], ...] = (),
                              topic_key: str = "", topic: str = "",
                              track_followup: bool = True, turn_id: str = "") -> int:
        """统一写入一条已经送达的回复或主动消息。"""
        from app_core import followup_store

        if not (session and text.strip()):
            return 0
        try:
            return await asyncio.to_thread(
                followup_store.record_delivery, DB, session, text,
                track_followup=track_followup and self._is_owner(session), references=references,
                topic_key=topic_key, topic=topic, turn_id=turn_id)
        except Exception as e:  # noqa: BLE001
            log.warning("已送达消息入账失败：%s", e)
            return 0

    async def record_assistant(self, session: str, text: str, kind: str = "push") -> None:
        """把机器人**主动发出**的消息也写进历史。

        不写的话它会忘掉自己说过什么：用户回「你刚说什么」，历史里没有那句就接不上；
        主动消息里提的事也进不了总结，等于说出去就没了。
        和 reply() 里的写入共用同一张表，历史、总结、纪要都会自然包含它。
        """
        if not (session and text):
            return
        try:
            await self.remember(session, "assistant", text)
            log.info("[chat] 主动消息已写回历史（%s）：%s", kind, text[:30])
        except Exception as e:  # noqa: BLE001
            log.warning("写回主动消息失败（%s）：%s", kind, e)

    async def remember_safe(self, session: str, role: str, content: str) -> int:
        """写库失败不能把整轮对话打死：重试一次，仍失败就降级继续，只留日志。

        返回行号（失败返回 0）。图片轮靠它事后补图注。
        """
        for attempt in (1, 2):
            try:
                return await self.remember(session, role, content)
            except Exception as e:  # noqa: BLE001
                log.warning("写库失败（%d/2）：%s", attempt, e)
                await asyncio.sleep(0.2 * attempt)
        return 0

    async def append_to_message(self, row_id: int, suffix: str) -> bool:
        """给某条历史消息追加一段文字（用于补图注）。"""
        if not row_id or not suffix:
            return False
        try:
            async with aiosqlite.connect(DB, timeout=15) as db:
                # 并发的同步与后台图注即使措辞不同，也只保留先成功写入的一份。
                marker = CAPTION_MARK if suffix.startswith(CAPTION_MARK) else suffix
                cur = await db.execute(
                    "UPDATE messages SET content = content || ? WHERE id = ? AND instr(content, ?) = 0",
                    (suffix, int(row_id), marker))
                await db.commit()
            return cur.rowcount > 0
        except Exception as e:  # noqa: BLE001
            log.warning("补写消息失败：%s", e)
            return False

    async def remember(self, session: str, role: str, content: str) -> int:
        """写一条消息，返回行号。行号用来事后补写（比如给图片补图注）。"""
        async with aiosqlite.connect(DB, timeout=15) as db:
            cur = await db.execute(
                "INSERT INTO messages(session, role, content, ts) VALUES (?,?,?,?)",
                (session, role, content, time.time()))
            await db.commit()
            return int(cur.lastrowid or 0)

    async def _log_prompt(self, session: str, msgs: list[dict], **flags) -> None:
        """留一份 prompt 快照：出问题时能对上「当时到底发了什么、带了哪些块」。

        存 sha/长度 + 正文前 6000 字（只留最近 100 条）。正文里有他的原话，
        是刻意的取舍：只留哈希的话按 /prompt_last 时查不出问题；靠表行数上限控体积。
        """
        try:
            import hashlib

            blob = json.dumps(msgs, ensure_ascii=False).encode()
            tag = ",".join(k for k, v in flags.items() if v)
            body = blob.decode("utf-8", errors="replace")[:6000]
            # 分块账：和正文一起落，事后才答得上「哪块在长」。
            blocks = json.dumps(prompt_blocks(msgs), ensure_ascii=False)
            async with aiosqlite.connect(DB, timeout=15) as db:
                await db.execute(
                    "INSERT INTO prompt_log(ts,session,sha,chars,flags,body,blocks) "
                    "VALUES(?,?,?,?,?,?,?)",
                    (time.time(), session, hashlib.sha256(blob).hexdigest()[:16],
                     # chars 记**字符数**，与 prompt_blocks / `/prompt_last` 的展示同口径。
                     # 原来存 len(blob)（UTF-8 字节数），中文下约为字符数的 3 倍，
                     # 同一行「字符」与「分块合计」永远对不上。
                     len(blob.decode("utf-8", errors="replace")), tag, body, blocks))
                # 只留最近 100 条：正文占空间，排障也只看最近的
                await db.execute(
                    "DELETE FROM prompt_log WHERE id < "
                    "(SELECT COALESCE(MAX(id), 0) - 100 FROM prompt_log)")
                await db.commit()
        except Exception as e:  # noqa: BLE001
            log.debug("prompt 快照失败：%s", e)
