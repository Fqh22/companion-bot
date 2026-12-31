"""[orchestration] 会话历史、入站事件和附件引用。数据库路径在导入前由 QQBOT_ROOT 选定。"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from datetime import datetime

import aiosqlite

from app_core import paths as _paths
from app_core.host.grounding import CAPTION_MARK
from app_core.channel.text_layout import clip as _clip

log = logging.getLogger("qqbot.chat")

DB = _paths.DATA / "chat.db"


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


def _fold_old_caption(text: str, max_chars: int = 240) -> str:
    """超过近期窗口的含图注长消息，在进 prompt 时折叠图注为简短一行，不改数据库原话。"""
    if not text or CAPTION_MARK not in text or len(text) <= max_chars:
        return text
    head, _, cap = text.partition(CAPTION_MARK)
    brief = " ".join(cap.split())[:80]
    folded = f"{head.rstrip()}{CAPTION_MARK}{brief}…（旧图注已折叠）"
    return _clip(folded, max_chars)


def _prepare_history(rows, item_max, fold_after):
    """按最新到最旧过滤。长窗口的逐条比对不阻塞其它通道和投递超时计时器。"""
    from app_core.storage import forget_policy

    prepared = []
    for idx, (mid, role, content, ts) in enumerate(rows):
        if forget_policy.is_suppressed(msg_ids=(mid,), text=content, db_path=DB):
            continue
        shown = _clip(content, item_max)
        if fold_after > 0 and idx >= fold_after:
            shown = _fold_old_caption(shown)
        prepared.append((int(mid), role, shown, float(ts or 0)))
    return prepared, len(rows) - len(prepared)


class HistoryMixin:

    async def history(self, session: str, max_chars: int | None = None,
                      max_items: int | None = None) -> list[dict]:
        """只有主对话能推进锚点。扩展临时读取几条近况时不能缩小主对话的上下文。"""
        budget = max_chars or self.history_max_chars
        limit = max_items or self.history_max_items
        low_water = getattr(self, "history_low_water_chars", 0) or 0
        low_items = max(20, int(limit * 0.6)) if limit >= 40 else limit
        fold_after = int(getattr(self, "history_fold_after", 10) or 0)
        floor_id = int(getattr(self, "history_min_id", 0) or 0) if max_chars is None else 0
        main_window = max_chars is None and max_items is None
        use_sticky = main_window and 0 < low_water < budget
        anchors = getattr(self, "_history_anchors", None)
        if anchors is None:
            anchors = {}
            self._history_anchors = anchors

        anchor = anchors.get(session, 0) if use_sticky else 0
        async with aiosqlite.connect(DB, timeout=15) as db:
            if use_sticky and anchor > 0:
                min_inc = max(anchor, floor_id + 1) if floor_id > 0 else anchor
                cur = await db.execute(
                    "SELECT id, role, content, ts FROM messages "
                    "WHERE session=? AND id>=? ORDER BY id DESC LIMIT ?",
                    (session, min_inc, limit + 16))
                rows = await cur.fetchall()
            elif floor_id > 0:
                cur = await db.execute(
                    "SELECT id, role, content, ts FROM messages "
                    "WHERE session=? AND id>? ORDER BY id DESC LIMIT ?",
                    (session, floor_id, limit + 1))
                rows = await cur.fetchall()
            else:
                cur = await db.execute(
                    "SELECT id, role, content, ts FROM messages "
                    "WHERE session=? ORDER BY id DESC LIMIT ?",
                    (session, limit + 1))
                rows = await cur.fetchall()

        hist_filtered = getattr(self, "_last_history_filtered", None)
        if hist_filtered is None:
            hist_filtered = {}
            self._last_history_filtered = hist_filtered
        if main_window:
            hist_filtered[session] = 0

        if not rows:
            return []

        prepared, filtered = await asyncio.to_thread(
            _prepare_history, rows, self.history_item_max, fold_after)
        if main_window:
            hist_filtered[session] = filtered

        # 若已有锚点且未撞字符/条数高水位：直接返回，头部锚点 1 字节不动（保 90%+ 前缀缓存）。
        if use_sticky and anchor > 0:
            anchored = [item for item in prepared if item[0] >= anchor]
            if (anchored
                    and len(anchored) <= limit
                    and sum(len(item[2]) for item in anchored) <= budget):
                return [{"id": mid, "role": r, "content": c, "ts": t}
                        for mid, r, c, t in reversed(anchored)]

        # 首次冷启动或撞到高水位：截断到目标水位（高水位回落到低水位）。
        total_chars = sum(len(item[2]) for item in prepared)
        over_high = (total_chars > budget) or (len(prepared) > limit)
        target_chars = low_water if (use_sticky and over_high) else budget
        target_items = low_items if (use_sticky and over_high) else limit

        picked: list[tuple[int, str, str, float]] = []
        used = 0
        for item in prepared:
            c = len(item[2])
            if picked and (used + c > target_chars or len(picked) >= target_items):
                break
            picked.append(item)
            used += c

        if main_window and picked:
            anchors[session] = picked[-1][0]

        return [{"id": mid, "role": r, "content": c, "ts": t}
                for mid, r, c, t in reversed(picked)]

    async def search_history(self, session: str, query: str, limit: int = 5,
                             context_window: int = 2, *, roles: tuple[str, ...] = ("user", "assistant"),
                             context_roles: tuple[str, ...] | None = None, min_chars: int = 0, before_id: int = 0) -> list[dict]:
        """按关键词检索本会话历史原话（优先走 L0 FTS5，不足时回落子串扫描），并附带前后上下文。"""
        from app_core.storage import forget_policy, history_fts

        raw_q = (query or "").strip().lower()
        if not (session and raw_q):
            return []
        allowed_roles = tuple(r for r in roles if r in ("user", "assistant")) or ("user", "assistant")
        ctx_roles = tuple(r for r in (context_roles or allowed_roles) if r in ("user", "assistant")) or allowed_roles
        role_placeholders = ",".join("?" for _ in allowed_roles)
        ctx_ph = ",".join("?" for _ in ctx_roles)
        min_len = max(0, int(min_chars or 0))
        max_id = max(0, int(before_id or 0))
        id_sql, id_args = (" AND id<?", (max_id,)) if max_id > 0 else ("", ())
        terms = [t for t in raw_q.split() if len(t) >= 2] or [raw_q]
        terms = sorted(set(terms), key=lambda x: -len(x))[:6]
        where = " OR ".join("instr(lower(content), ?)>0" for _ in terms)
        max_hits = max(1, min(10, int(limit or 5)))
        win = max(0, min(4, int(2 if context_window is None else context_window)))

        def _eligible(role: str, content: str) -> bool:
            if role not in allowed_roles:
                return False
            if min_len > 0:
                stripped = str(content or "").strip()
                if stripped.startswith("/") or len(stripped) < min_len:
                    return False
            return True

        async with aiosqlite.connect(DB, timeout=5) as db:
            fts_rows = await history_fts.search_async(
                db, session, raw_q, limit=max_hits * 8, before_id=max_id, roles=allowed_roles)
            seen_ids: set[int] = set()
            candidates: list[tuple[int, str, str, float]] = []
            for row in fts_rows:
                mid = int(row[0])
                role, content = str(row[1]), str(row[2] or "")
                if mid not in seen_ids and (max_id <= 0 or mid < max_id) and _eligible(role, content):
                    seen_ids.add(mid)
                    candidates.append((mid, role, content, float(row[3] or 0.0)))
            if len(candidates) < max_hits:
                cur = await db.execute(
                    f"SELECT id, role, content, ts FROM messages WHERE session=?{id_sql} AND role IN ({role_placeholders}) AND ({where}) ORDER BY id DESC LIMIT ?",
                    (session, *id_args, *allowed_roles, *terms, max_hits * 8))
                for mid, role, content, ts in await cur.fetchall():
                    imid = int(mid)
                    srole, scontent = str(role), str(content or "")
                    if imid not in seen_ids and _eligible(srole, scontent):
                        seen_ids.add(imid)
                        candidates.append((imid, srole, scontent, float(ts or 0)))
            hits = []
            for rank, (mid, role, content, ts) in enumerate(candidates):
                if forget_policy.is_suppressed(msg_ids=(int(mid),), text=str(content), db_path=DB):
                    continue
                low = str(content or "").lower()
                score = sum(1 for t in terms if t in low)
                hits.append((score, -rank, int(mid), role, str(content or ""), float(ts or 0)))
            hits.sort(key=lambda x: (-x[0], -x[1], -x[2]))
            chosen = [(h[0], h[2], h[3], h[4], h[5]) for h in hits[:max_hits]]

            results: list[dict] = []
            for _score, mid, _role, _content, _ts in chosen:
                if win > 0:
                    c_before = await db.execute(
                        f"SELECT id, role, content, ts FROM messages WHERE session=? AND id<=? AND role IN ({ctx_ph}) ORDER BY id DESC LIMIT ?",
                        (session, mid, *ctx_roles, win + 1))
                    before_rows = list(reversed(await c_before.fetchall()))
                    c_after = await db.execute(
                        f"SELECT id, role, content, ts FROM messages WHERE session=? AND id>?{id_sql} AND role IN ({ctx_ph}) ORDER BY id ASC LIMIT ?",
                        (session, mid, *id_args, *ctx_roles, win))
                    snippet_rows = before_rows + await c_after.fetchall()
                else:
                    snippet_rows = [(mid, _role, _content, _ts)]
                lines = []
                for smid, srole, scontent, sts in snippet_rows:
                    if min_len and str(scontent).lstrip().startswith("/"):
                        continue
                    if forget_policy.is_suppressed(msg_ids=(int(smid),), text=str(scontent), db_path=DB):
                        continue
                    d = datetime.fromtimestamp(float(sts or 0)) if sts else None
                    stamp = f"[{d:%Y-%m-%d %H:%M}]" if d else ""
                    who = "他" if srole == "user" else "我"
                    mark = "▶ " if int(smid) == mid else "  "
                    lines.append(f"{mark}{stamp}[{who}] {_clip(' '.join(str(scontent).split()), 280)}")
                if lines:
                    results.append({
                        "id": mid,
                        "ts": _ts,
                        "role": _role,
                        "content": _content,
                        "snippet": "\n".join(lines),
                    })
            return results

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
            scope = " AND session=?" if session else ""
            cur = await db.execute(f"SELECT id FROM messages WHERE id IN ({placeholders}){scope}",
                                   [*clean, session] if session else clean)
            found = {int(r[0]) for r in await cur.fetchall()}
            if not session:
                found.update(x for x in clean if x > max_id)
            return found

    async def search_user_messages(self, session: str, query: str, limit: int = 3) -> list[dict]:
        """按关键词查本会话用户原话候选（供 /forget raw:<id> 两步确认）。"""
        from app_core.storage import forget_policy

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

    async def recent_messages_since(self, session: str, since_ts: float,
                                    limit: int = 120) -> list[dict]:
        """按时间窗口读取有效对话原话（过滤斜杠命令与已遗忘消息），供 /digest 整理使用。"""
        from app_core.storage import forget_policy

        if not session:
            return []
        cap = max(1, min(300, int(limit or 120)))
        async with aiosqlite.connect(DB, timeout=5) as db:
            cur = await db.execute(
                "SELECT id, role, content, ts FROM messages "
                "WHERE session=? AND role IN ('user','assistant') AND ts>=? "
                "ORDER BY id DESC LIMIT ?",
                (session, float(since_ts), cap),
            )
            rows = await cur.fetchall()
        out: list[dict] = []
        for mid, role, content, ts in reversed(rows):
            text = str(content or "")
            if text.strip().startswith("/"):
                continue
            if forget_policy.is_suppressed(msg_ids=(int(mid),), text=text, db_path=DB):
                continue
            out.append({"id": int(mid), "role": str(role), "content": text, "ts": float(ts or 0.0)})
        return out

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
                              event_ids: tuple[str, ...] = (), turn_id: str = "", attachments=None) -> int:
        """读完历史后、生成前落用户消息。

        生成超时如果发生在 POST_WRITE 之前，下一轮会读不到这句。
        必须在 history() 之后调用，否则同一句会进 prompt 两遍。
        """
        if not (session and (content or "").strip()):
            return 0
        if window and event_ids:
            from app_core.storage import history_fts, turn_journal
            async with aiosqlite.connect(DB, timeout=15) as db:
                cur = await db.execute(
                    "INSERT INTO messages(session, role, content, ts) VALUES (?,'user',?,?)",
                    (session, content, time.time()))
                message_id = int(cur.lastrowid or 0)
                await history_fts.upsert_async(db, message_id, session, "user", content)
                await db.executemany(
                    "INSERT INTO inbound_event_refs(window,event_id,message_id,turn_id) VALUES (?,?,?,?)",
                    [(window, event_id, message_id, turn_id) for event_id in event_ids])
                await turn_journal.remember_attachments(db, session, window, message_id, attachments)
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
            from app_core.infra import inflight
            inflight.note_inbound(session)
        except Exception:  # noqa: BLE001
            return

    def note_followup_asked(self, text: str, msg_id: int = 0) -> None:
        return None

    async def record_delivery(self, session: str, text: str, *,
                              references: tuple[tuple[str, str], ...] = (),
                              topic_key: str = "", topic: str = "",
                              track_followup: bool = True, turn_id: str = "") -> int:
        """统一写入一条已经送达的回复。"""
        from app_core.storage import conversation_store

        if not (session and text.strip()):
            return 0
        try:
            mid = await asyncio.to_thread(
                conversation_store.record_delivery, DB, session, text,
                track_followup=track_followup and self._is_owner(session), references=references,
                topic_key=topic_key, topic=topic, turn_id=turn_id)
            if hasattr(self, "extensions"):
                await self.extensions.emit("delivered", {"session": session, "owner": self.is_owner(session),
                                                        "message_id": mid, "text": text})
            return mid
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
            log.info("[chat] 主动消息已写回历史（%s，%d 字）", kind, len(text))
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
            from app_core.storage import history_fts
            async with aiosqlite.connect(DB, timeout=15) as db:
                # 并发的同步与后台图注即使措辞不同，也只保留先成功写入的一份。
                marker = CAPTION_MARK if suffix.startswith(CAPTION_MARK) else suffix
                cur = await db.execute(
                    "UPDATE messages SET content = content || ? WHERE id = ? AND instr(content, ?) = 0",
                    (suffix, int(row_id), marker))
                if cur.rowcount > 0:
                    row_cur = await db.execute(
                        "SELECT session, role, content FROM messages WHERE id = ?", (int(row_id),))
                    row = await row_cur.fetchone()
                    if row:
                        await history_fts.upsert_async(db, int(row_id), str(row[0]), str(row[1]), str(row[2]))
                await db.commit()
            return cur.rowcount > 0
        except Exception as e:  # noqa: BLE001
            log.warning("补写消息失败：%s", e)
            return False

    async def remember(self, session: str, role: str, content: str) -> int:
        """写一条消息，返回行号。行号用来事后补写（比如给图片补图注）。"""
        from app_core.storage import history_fts
        async with aiosqlite.connect(DB, timeout=15) as db:
            cur = await db.execute(
                "INSERT INTO messages(session, role, content, ts) VALUES (?,?,?,?)",
                (session, role, content, time.time()))
            msg_id = int(cur.lastrowid or 0)
            await history_fts.upsert_async(db, msg_id, session, role, content)
            await db.commit()
            return msg_id
