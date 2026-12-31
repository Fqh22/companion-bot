"""[orchestration] 分级遗忘（禁提 / 清派生 / 删原话）与备份恢复墓碑对齐。"""
from __future__ import annotations

import asyncio
import json
import logging
import time
import threading
import uuid
from pathlib import Path

from app_core.infra import files
from app_core import paths
from app_core.storage.forget_match import (
    TextMatch, clause_hashes, hash_clause, literal, matches_records, raw_fingerprint as _raw_fingerprint,
)
from app_core.kernel import db as _db

log = logging.getLogger("qqbot.forget")

# 进程内墓碑缓存：按 (chat_db_path, revision) 加速每轮召回过滤
_CACHE: dict[str, list[dict]] = {}
_LOCK = threading.RLock()


def _chat_db() -> Path:
    return paths.DATA / "chat.db"


def _tombstone_file() -> Path:
    return paths.QDATA / "forgotten.jsonl"


def _matches_hashes(text: str, hashes: set[str]) -> bool:
    return TextMatch(text).matches(hashes)


def init_schema_sync(db_path: Path | None = None) -> None:
    target = db_path or _chat_db()
    target.parent.mkdir(parents=True, exist_ok=True)
    conn = _db.connect(target, timeout=15.0)
    try:
        with conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS forgotten_records ("
                "id TEXT PRIMARY KEY, tier TEXT NOT NULL, "
                "doc_id TEXT NOT NULL DEFAULT '', msg_ids TEXT NOT NULL DEFAULT '[]', "
                "term_hash TEXT NOT NULL DEFAULT '[]', mute_term TEXT NOT NULL DEFAULT '', "
                "created_at REAL NOT NULL)"
            )
    finally:
        conn.close()


async def init_schema(db) -> None:
    await db.execute(
        "CREATE TABLE IF NOT EXISTS forgotten_records ("
        "id TEXT PRIMARY KEY, tier TEXT NOT NULL, "
        "doc_id TEXT NOT NULL DEFAULT '', msg_ids TEXT NOT NULL DEFAULT '[]', "
        "term_hash TEXT NOT NULL DEFAULT '[]', mute_term TEXT NOT NULL DEFAULT '', "
        "created_at REAL NOT NULL)"
    )


def _parse_json_list(raw: str) -> list:
    if not raw:
        return []
    try:
        val = json.loads(raw)
        return list(val) if isinstance(val, list) else ([val] if val else [])
    except Exception:  # noqa: BLE001
        return [raw] if raw else []


def _load_db_records(db_path: Path | None = None) -> list[dict]:
    target = db_path or _chat_db()
    if not target.exists():
        return []
    init_schema_sync(target)
    conn = _db.connect(target, timeout=10.0)
    try:
        rows = conn.execute(
            "SELECT id, tier, doc_id, msg_ids, term_hash, mute_term, created_at "
            "FROM forgotten_records ORDER BY created_at, id"
        ).fetchall()
    finally:
        conn.close()
    out: list[dict] = []
    for rid, tier, doc_id, msg_ids, term_hash, mute_term, created_at in rows:
        out.append({
            "id": str(rid),
            "tier": str(tier),
            "doc_id": str(doc_id or ""),
            "msg_ids": [int(x) for x in _parse_json_list(msg_ids) if str(x).isdigit()],
            "hashes": [str(x) for x in _parse_json_list(term_hash) if x],
            "mute_term": str(mute_term or ""),
            "created_at": float(created_at or 0.0),
        })
    return out


def _load_file_records(file_path: Path | None = None, *, damaged=None) -> list[dict]:
    fp = file_path or _tombstone_file()
    if not fp.exists():
        return []
    out: list[dict] = []
    for index, ln in enumerate(fp.read_bytes().splitlines(), 1):
        if not ln.strip():
            continue
        try:
            d = json.loads(ln)
            if not isinstance(d, dict) or not d.get("id") or d.get("tier") not in ("mute", "raw", "derived"):
                raise ValueError("invalid record")
            out.append({
                "id": str(d["id"]),
                "tier": str(d["tier"]),
                "doc_id": str(d.get("doc_id") or ""),
                "msg_ids": [int(x) for x in (d.get("msg_ids") or ()) if str(x).isdigit()],
                "hashes": [str(x) for x in (d.get("hashes") or ()) if x],
                "mute_term": "" if d["tier"] == "raw" else str(d.get("mute_term") or ""),
                "created_at": float(d.get("created_at") or 0.0),
            })
        except (ValueError, TypeError, OverflowError):
            log.warning("遗忘清单第 %d 行损坏，继续恢复其余记录", index)
            if damaged is not None:
                damaged.append(ln)
    return out


_backup_error: Path | None = None


def backup_issue() -> str:
    if _backup_error == _tombstone_file():
        return "遗忘清单文件未同步，先修复写入并重启核对，再恢复旧备份。"
    return ""


def _write_file_records(records: list[dict], file_path: Path | None = None) -> None:
    global _backup_error
    fp = file_path or _tombstone_file()
    tmp = fp.with_suffix("." + uuid.uuid4().hex + ".tmp")
    try:
        fp.parent.mkdir(parents=True, exist_ok=True)
        lines = []
        for rec in sorted(records, key=lambda r: (r["created_at"], r["id"])):
            safe = {
                "id": rec["id"],
                "tier": rec["tier"],
                "doc_id": rec["doc_id"],
                "msg_ids": rec["msg_ids"],
                "hashes": rec["hashes"],
                "mute_term": "" if rec["tier"] in ("raw", "derived") else rec["mute_term"],
                "created_at": rec["created_at"],
            }
            lines.append(json.dumps(safe, ensure_ascii=False, sort_keys=True))
        damaged = []
        _load_file_records(fp, damaged=damaged)
        with tmp.open("xb") as stream:
            for line in lines:
                stream.write(line.encode("utf-8") + b"\n")
            for raw in damaged:
                stream.write(raw + b"\n")
        tmp.replace(fp)
        if _backup_error == fp:
            _backup_error = None
    except Exception as exc:  # noqa: BLE001
        _backup_error = fp
        log.warning("写入 forgotten.jsonl 失败：%s", type(exc).__name__)
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


def invalidate_cache() -> None:
    with _LOCK:
        _CACHE.clear()


def _original_row(rec, row):
    fingerprints = {item for item in rec["hashes"] if item.startswith("raw:")}
    if fingerprints:
        return _raw_fingerprint(*row) in fingerprints
    return bool(rec["hashes"] and hash_clause(row[2]) == rec["hashes"][0])


def records(db_path: Path | None = None) -> list[dict]:
    target = db_path or _chat_db()
    key = str(target)
    with _LOCK:
        if key not in _CACHE:
            loaded = _load_db_records(target)
            raw = [r for r in loaded if r["tier"] == "raw"]
            if raw:
                # 旧快照可能把相同编号分给了别的消息。只在内存过滤视图中排除重用的编号。
                with _db.transaction(target) as conn:
                    if conn.execute("SELECT 1 FROM sqlite_master WHERE name='messages'").fetchone():
                        for rec in raw:
                            active = []
                            for mid in rec["msg_ids"]:
                                row = conn.execute("SELECT session,role,content,ts FROM messages WHERE id=?",
                                                   (mid,)).fetchone()
                                if not row or _original_row(rec, row):
                                    active.append(mid)
                            rec["msg_ids"] = active
            _CACHE[key] = loaded
        return _CACHE[key]


def _save_record(rec: dict, db_path: Path | None = None, file_path: Path | None = None) -> None:
    with _LOCK:
        _persist_record(rec, db_path, file_path)


def _persist_record(rec: dict, db_path: Path | None = None, file_path: Path | None = None) -> None:
    target = db_path or _chat_db()
    init_schema_sync(target)
    mute_term = "" if rec["tier"] in ("raw", "derived") else str(rec.get("mute_term") or "")[:120]
    conn = _db.connect(target, timeout=15.0)
    try:
        with conn:
            conn.execute(
                "INSERT OR REPLACE INTO forgotten_records"
                "(id, tier, doc_id, msg_ids, term_hash, mute_term, created_at) "
                "VALUES (?,?,?,?,?,?,?)",
                (
                    rec["id"],
                    rec["tier"],
                    rec.get("doc_id") or "",
                    json.dumps(sorted(set(int(x) for x in rec.get("msg_ids") or ()))),
                    json.dumps(list(dict.fromkeys(rec.get("hashes") or ()))),
                    mute_term,
                    float(rec.get("created_at") or time.time()),
                ),
            )
    finally:
        conn.close()
    invalidate_cache()
    all_recs = _load_db_records(target)
    _write_file_records(all_recs, file_path)


def is_suppressed(
    *,
    doc_id: str = "",
    msg_ids: tuple[int, ...] | list[int] = (),
    text: str = "",
    db_path: Path | None = None,
    purge_only: bool = False,
) -> bool:
    return matches_records(records(db_path), doc_id=doc_id, msg_ids=msg_ids, text=text, purge_only=purge_only)


def _delete_raw_messages(chat_db: Path, msg_ids: set[int], hashes: set[str]) -> int:
    if not chat_db.exists() or not msg_ids:
        return 0
    conn = _db.connect(chat_db, timeout=15.0)
    removed = 0
    try:
        base = files.SAVE_DIR.resolve()
        candidate_files: set[Path] = set()
        has_img = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='inbound_image_refs'"
        ).fetchone()
        has_img_win = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='inbound_image_windows'"
        ).fetchone()
        has_evt = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='inbound_event_refs'"
        ).fetchone()
        if has_img:
            for mid in msg_ids:
                for (raw_paths,) in conn.execute(
                    "SELECT paths FROM inbound_image_refs WHERE message_id=?", (int(mid),)
                ).fetchall():
                    for rel in _parse_json_list(raw_paths):
                        p = (base / str(rel)).resolve()
                        if p.is_relative_to(base):
                            candidate_files.add(p)
        with conn:
            for mid in msg_ids:
                cur = conn.execute("DELETE FROM messages WHERE id=?", (int(mid),))
                removed += int(cur.rowcount or 0)
                if has_img:
                    conn.execute("DELETE FROM inbound_image_refs WHERE message_id=?", (int(mid),))
                if has_img_win:
                    conn.execute("DELETE FROM inbound_image_windows WHERE message_id=?", (int(mid),))
                if has_evt:
                    conn.execute("DELETE FROM inbound_event_refs WHERE message_id=?", (int(mid),))
            has_plog = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='prompt_log'"
            ).fetchone()
            if has_plog and hashes:
                prows = conn.execute("SELECT id, body FROM prompt_log").fetchall()
                drop_p = [
                    (int(pid),) for pid, body in prows
                    if body and _matches_hashes(body, hashes)
                ]
                if drop_p:
                    conn.executemany("DELETE FROM prompt_log WHERE id=?", drop_p)
        if has_img and candidate_files:
            still_used: set[Path] = set()
            for (raw_paths,) in conn.execute("SELECT paths FROM inbound_image_refs").fetchall():
                for rel in _parse_json_list(raw_paths):
                    still_used.add((base / str(rel)).resolve())
            for p in candidate_files - still_used:
                try:
                    p.unlink(missing_ok=True)
                    pending = files.pending()
                    if pending and Path(pending["path"]).resolve() == p:
                        files.clear_pending()
                except OSError:
                    pass
    finally:
        conn.close()

    raw_dir = paths.LEARN / "raw"
    if raw_dir.is_dir() and (hashes or msg_ids):
        for rf in raw_dir.glob("*"):
            if not rf.is_file():
                continue
            try:
                lines = rf.read_text(encoding="utf-8", errors="replace").splitlines()
                kept: list[str] = []
                for ln in lines:
                    drop = False
                    try:
                        obj = json.loads(ln)
                    except Exception:  # noqa: BLE001
                        obj = None
                    if isinstance(obj, dict):
                        rid = obj.get("id")
                        if str(rid).isdigit() and int(rid) in msg_ids:
                            drop = True
                        elif _matches_hashes(str(obj.get("text") or obj.get("content") or ""), hashes):
                            drop = True
                    elif _matches_hashes(ln, hashes):
                        drop = True
                    if not drop:
                        kept.append(ln)
                if len(kept) != len(lines):
                    rf.write_text("\n".join(kept) + ("\n" if kept else ""), encoding="utf-8")
            except OSError:
                pass
    return removed


async def suppress(core, term: str, *, doc_id: str = "", msg_ids: list[int] | tuple[int, ...] = ()) -> dict:
    """第一级遗忘：停止在召回、画像、跟进和提示词中引用，保留底层原话与存档。"""
    clean = (term or "").strip()
    if (not literal(clean) or len(clean) > 120) and not doc_id and not msg_ids:
        return {"ok": False, "reason": "empty"}
    rec = {
        "id": "fg-" + uuid.uuid4().hex[:10],
        "tier": "mute",
        "doc_id": doc_id,
        "msg_ids": [int(x) for x in msg_ids if str(x).isdigit()],
        "hashes": clause_hashes(clean),
        "mute_term": clean[:120],
        "created_at": time.time(),
    }
    await asyncio.to_thread(_save_record, rec)
    if hasattr(core, "extensions"):
        await core.extensions.emit("forgotten", rec)
    return {"ok": True, "tier": "mute", "id": rec["id"]}


async def forget_document(core, doc_id, sids, hashes):
    """Persist the tombstone before asking active providers to scrub derived data."""
    rec = {
        "id": "fg-" + uuid.uuid4().hex[:10],
        "tier": "derived",
        "doc_id": doc_id,
        "msg_ids": sids,
        "hashes": hashes,
        "mute_term": "",
        "created_at": time.time(),
    }
    await asyncio.to_thread(_save_record, rec)
    if hasattr(core, "extensions"):
        await core.extensions.emit("forgotten", rec)
    return rec


async def purge_raw(core, msg_id: int, *, session: str = "") -> dict:
    """第三级遗忘：删除原话消息与关联图片附件；墓碑仅存哈希不留明文。"""
    mid = int(msg_id or 0)
    if not 0 < mid <= 2**63 - 1:
        return {"ok": False, "reason": "invalid_id"}
    chat_db = _chat_db()
    if not chat_db.exists():
        return {"ok": False, "reason": "not_found"}
    conn = _db.connect(chat_db, timeout=10.0)
    try:
        row = conn.execute("SELECT session,role,content,ts FROM messages WHERE id=?", (mid,)).fetchone()
    finally:
        conn.close()
    if not row or (session and row[0] != session):
        return {"ok": False, "reason": "not_found"}
    session, role, content, ts = row
    hashes = [*clause_hashes(content), _raw_fingerprint(session, role, content, ts)]
    rec = {
        "id": "fg-" + uuid.uuid4().hex[:10],
        "tier": "raw",
        "doc_id": "",
        "msg_ids": [mid],
        "hashes": hashes,
        "mute_term": "",
        "created_at": time.time(),
    }
    await asyncio.to_thread(_save_record, rec)
    if hasattr(core, "extensions"):
        await core.extensions.emit("forgotten", rec)
    await asyncio.to_thread(_delete_raw_messages, chat_db, {mid}, set(hashes))
    return {"ok": True, "tier": "raw", "id": rec["id"]}


def reconcile_sync(core=None, *, chat_db: Path | None = None, file_path: Path | None = None) -> int:
    """双向合并 chat.db 与 forgotten.jsonl 墓碑，并对备份恢复后的数据库重放派生/原话清理。"""
    cdb = chat_db or _chat_db()
    fp = file_path or _tombstone_file()
    init_schema_sync(cdb)
    by_id: dict[str, dict] = {}
    for rec in _load_db_records(cdb):
        by_id[rec["id"]] = rec
    db_ids = set(by_id)
    file_recs = _load_file_records(fp)
    changed_db = False
    for rec in file_recs:
        if rec["id"] not in by_id:
            by_id[rec["id"]] = rec
            changed_db = True
    merged = sorted(by_id.values(), key=lambda r: (r["created_at"], r["id"]))
    if changed_db:
        conn = _db.connect(cdb, timeout=15.0)
        try:
            with conn:
                for rec in merged:
                    if rec["id"] not in db_ids:
                        conn.execute(
                            "INSERT OR IGNORE INTO forgotten_records"
                            "(id, tier, doc_id, msg_ids, term_hash, mute_term, created_at) "
                            "VALUES (?,?,?,?,?,?,?)",
                            (
                                rec["id"], rec["tier"], rec["doc_id"],
                                json.dumps(rec["msg_ids"]),
                                json.dumps(rec["hashes"]),
                                "" if rec["tier"] in ("raw", "derived") else rec["mute_term"],
                                rec["created_at"],
                            ),
                        )
        finally:
            conn.close()
    if len(file_recs) != len(merged) or changed_db:
        _write_file_records(merged, fp)
    invalidate_cache()
    if not merged:
        return 0

    raw_msgs: set[int] = set()
    raw_hashes: set[str] = set()
    recorded_raw_ids = {mid for rec in merged if rec["tier"] == "raw" for mid in rec["msg_ids"]}
    reused_raw_ids: set[int] = set()
    if recorded_raw_ids:
        conn = _db.connect(cdb, timeout=15.0)
        try:
            with conn:
                schema = conn.execute("SELECT sql FROM sqlite_master WHERE name='messages' AND type='table'").fetchone()
                # 旧快照的自增序列可能落后于墓碑，恢复后不能把这些编号发给新来信。
                if schema and "AUTOINCREMENT" in schema[0].upper():
                    conn.execute("UPDATE sqlite_sequence SET seq=max(seq,?) WHERE name='messages'",
                                 (max(recorded_raw_ids),))
                    conn.execute(
                        "INSERT INTO sqlite_sequence(name,seq) SELECT 'messages',? "
                        "WHERE NOT EXISTS (SELECT 1 FROM sqlite_sequence WHERE name='messages')",
                        (max(recorded_raw_ids),))
                for rec in merged:
                    if not schema or rec["tier"] != "raw":
                        continue
                    for mid in rec["msg_ids"]:
                        row = conn.execute(
                            "SELECT session,role,content,ts FROM messages WHERE id=?", (mid,)).fetchone()
                        if row is None:
                            continue
                        # 老墓碑没有身份指纹，只允许完整正文哈希匹配，片段命中不触发删原话。
                        if _original_row(rec, row):
                            raw_msgs.add(mid)
                        else:
                            reused_raw_ids.add(mid)
        finally:
            conn.close()
    for rec in merged:
        if rec["tier"] == "raw":
            raw_hashes.update(rec["hashes"])

    if reused_raw_ids - raw_msgs:
        log.warning("遗忘恢复：保留 %d 条编号相同但身份不匹配的消息", len(reused_raw_ids - raw_msgs))

    if raw_msgs:
        _delete_raw_messages(cdb, raw_msgs, raw_hashes)
    return len(merged)
