"""[orchestration] 分级遗忘（禁提 / 清派生 / 删原话）与备份恢复墓碑对齐。"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import time
import uuid
from pathlib import Path

from app_core import files, learn_store, paths, profile as profile_mod
from app_core.grounding import CAPTION_MARK, direct_words
from app_core.kernel import db as _db

log = logging.getLogger("qqbot.forget")

_SPLIT_RE = re.compile(r"[。！？!?\n；;｜]+")
_NORM_RE = re.compile(r"[\s，。、；：！？!?「」“”\"'（）()\[\]【】\-—…~,.:;]+")

# 进程内墓碑缓存：按 (chat_db_path, revision) 加速每轮召回过滤
_CACHE: dict[str, list[dict]] = {}


def _chat_db() -> Path:
    return paths.DATA / "chat.db"


def _tombstone_file() -> Path:
    return paths.QDATA / "forgotten.jsonl"


def _norm(text: str) -> str:
    raw = direct_words(str(text or ""))
    if CAPTION_MARK in raw:
        raw = raw.split(CAPTION_MARK, 1)[0]
    raw = re.sub(r"^\[(?:语音|图片|文件|文字|通用)[^\]]*\]\s*", "", raw)
    return _NORM_RE.sub("", raw).lower()


def _has_cjk(text: str) -> bool:
    return any("\u4e00" <= ch <= "\u9fff" for ch in text)


def _shingle_hashes(norm_str: str, *, max_items: int = 0) -> list[str]:
    if not norm_str:
        return []
    raw: list[str] = []
    if len(norm_str) >= 6:
        for i in range(len(norm_str) - 5):
            w = norm_str[i : i + 6]
            if _has_cjk(w):
                raw.append("s:" + hashlib.sha256(w.encode("utf-8")).hexdigest()[:20])
    if len(norm_str) >= 12:
        for i in range(len(norm_str) - 11):
            w = norm_str[i : i + 12]
            if not _has_cjk(w):
                raw.append("s:" + hashlib.sha256(w.encode("utf-8")).hexdigest()[:20])
    dedup = list(dict.fromkeys(raw))
    if max_items > 0 and len(dedup) > max_items:
        step = len(dedup) / max_items
        return [dedup[int(i * step)] for i in range(max_items)]
    return dedup


def hash_clause(text: str) -> str:
    n = _norm(text)
    if len(n) < 2:
        return ""
    return hashlib.sha256(n.encode("utf-8")).hexdigest()[:24]


def _raw_fingerprint(session: str, role: str, text: str, ts: float) -> str:
    """身份包括存储时间与会话。图注可以晚于备份补写，指纹以正文为准。"""
    original = str(text or "").split(CAPTION_MARK, 1)[0]
    packed = json.dumps([session, role, original, float(ts)], ensure_ascii=False)
    return "raw:" + hashlib.sha256(packed.encode("utf-8")).hexdigest()


def clause_hashes(text: str, *, extra_texts: list[str] | tuple[str, ...] = ()) -> list[str]:
    out: list[str] = []
    shingles: list[str] = []
    for src in (text, *(extra_texts or ())):
        if not src:
            continue
        full = hash_clause(src)
        if full and full not in out:
            out.append(full)
        for part in _SPLIT_RE.split(str(src)):
            h = hash_clause(part)
            np = _norm(part)
            if h and h not in out and len(np) >= 4:
                out.append(h)
            shingles.extend(_shingle_hashes(np, max_items=16))
    for sh in _shingle_hashes(_norm(" ".join([str(text or ""), *(str(x) for x in (extra_texts or ()))] )), max_items=24):
        if sh not in shingles:
            shingles.append(sh)
    for sh in shingles[:32]:
        if sh not in out:
            out.append(sh)
    return out


def _matches_hashes(text: str, hashes: set[str]) -> bool:
    if not text or not hashes:
        return False
    n = _norm(text)
    if not n:
        return False
    full = hashlib.sha256(n.encode("utf-8")).hexdigest()[:24]
    if full in hashes:
        return True
    for part in _SPLIT_RE.split(str(text)):
        np = _norm(part)
        if len(np) >= 2 and hashlib.sha256(np.encode("utf-8")).hexdigest()[:24] in hashes:
            return True
    if any(h.startswith("s:") for h in hashes):
        for sh in _shingle_hashes(n, max_items=0):
            if sh in hashes:
                return True
    return False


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


def _load_file_records(file_path: Path | None = None) -> list[dict]:
    fp = file_path or _tombstone_file()
    if not fp.exists():
        return []
    out: list[dict] = []
    try:
        for ln in fp.read_text(encoding="utf-8", errors="replace").splitlines():
            ln = ln.strip()
            if not ln:
                continue
            d = json.loads(ln)
            if isinstance(d, dict) and d.get("id") and d.get("tier"):
                out.append({
                    "id": str(d["id"]),
                    "tier": str(d["tier"]),
                    "doc_id": str(d.get("doc_id") or ""),
                    "msg_ids": [int(x) for x in (d.get("msg_ids") or ()) if str(x).isdigit()],
                    "hashes": [str(x) for x in (d.get("hashes") or ()) if x],
                    "mute_term": "" if d["tier"] == "raw" else str(d.get("mute_term") or ""),
                    "created_at": float(d.get("created_at") or 0.0),
                })
    except Exception as exc:  # noqa: BLE001
        log.warning("读取 forgotten.jsonl 失败：%s", exc)
    return out


def _write_file_records(records: list[dict], file_path: Path | None = None) -> None:
    fp = file_path or _tombstone_file()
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
        tmp = fp.with_suffix(".tmp")
        tmp.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")
        tmp.replace(fp)
    except Exception as exc:  # noqa: BLE001
        log.warning("写入 forgotten.jsonl 失败：%s", exc)


def invalidate_cache() -> None:
    _CACHE.clear()


def records(db_path: Path | None = None) -> list[dict]:
    target = db_path or _chat_db()
    key = str(target)
    if key not in _CACHE:
        _CACHE[key] = _load_db_records(target)
    return _CACHE[key]


def _save_record(rec: dict, db_path: Path | None = None, file_path: Path | None = None) -> None:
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
) -> bool:
    recs = records(db_path)
    if not recs:
        return False
    mset = {int(x) for x in (msg_ids or ()) if str(x).isdigit() and int(x) > 0}
    norm_text = _norm(text) if text else ""
    for rec in recs:
        if doc_id and rec["doc_id"] and rec["doc_id"] == doc_id:
            return True
        if (mset and rec["msg_ids"] and (mset & set(rec["msg_ids"]))
                and (rec["tier"] != "raw" or not text or hash_clause(text) in rec["hashes"])):
            return True
        if norm_text and rec["mute_term"]:
            mt = _norm(rec["mute_term"])
            if mt and mt in norm_text:
                return True
        if norm_text and rec["hashes"] and _matches_hashes(text, set(rec["hashes"])):
            return True
    return False


def _clean_profile_and_corrections(msg_ids: set[int], hashes: set[str], mute_term: str = "") -> None:
    p_path = learn_store.profile_path()
    if p_path.exists():
        fields = profile_mod.load(p_path)
        conf = profile_mod.load_conf(p_path)
        seen = profile_mod.load_seen(p_path)
        prev = profile_mod.load_previous(p_path)
        sources = profile_mod.load_source_ids(p_path)
        removed: list[str] = []
        for k, val in list(fields.items()):
            sid = int(sources.get(k) or 0)
            mt_hit = bool(mute_term and _norm(mute_term) and _norm(mute_term) in _norm(val))
            if (sid and sid in msg_ids) or _matches_hashes(val, hashes) or mt_hit:
                removed.append(k)
                fields.pop(k, None)
                conf.pop(k, None)
                seen.pop(k, None)
                prev.pop(k, None)
                sources.pop(k, None)
                learn_store.record_provenance(
                    "profile", k, "", status="retracted", source_msg_id=sid,
                )
        if removed:
            extra = {"updated_at": time.time()}
            if sources:
                extra["source_msg_ids"] = sources
            profile_mod.save(p_path, fields, conf, seen, prev, extra=extra)
            learn_store.PROFILE.write_text(profile_mod.render_md(fields), encoding="utf-8")

    c_path = learn_store.CORRECTIONS
    if c_path.exists():
        existing = learn_store.read_list(c_path)
        kept = []
        for item in existing:
            mt_hit = bool(mute_term and _norm(mute_term) and _norm(mute_term) in _norm(item))
            if _matches_hashes(item, hashes) or mt_hit:
                learn_store.record_provenance("behavior_correction", "corrections", "", status="retracted")
                continue
            kept.append(item)
        if len(kept) != len(existing):
            learn_store.write_list(c_path, "他纠正过我的", kept)
            learn_store._CORR_CACHE.clear()
    provenance_ids = {str(mid) for mid in msg_ids}
    learn_store.redact_provenance(
        lambda row: str(row.get("source_msg_id", "")) in provenance_ids
        or any(_matches_hashes(str(row.get(field) or ""), hashes)
               for field in ("key", "value", "quote", "supersedes")))


def _scrub_digest_text(digest: str, hashes: set[str], mute_term: str = "") -> str:
    if not digest:
        return ""
    parts = re.split(r"([。！？!?\n；;]+)", digest)
    out: list[str] = []
    i = 0
    mt = _norm(mute_term) if mute_term else ""
    while i < len(parts):
        seg = parts[i]
        sep = parts[i + 1] if i + 1 < len(parts) else ""
        i += 2
        if not seg.strip():
            continue
        if _matches_hashes(seg, hashes) or (mt and mt in _norm(seg)):
            continue
        out.append(seg + sep)
    return "".join(out).strip()


def _clean_chat_derivatives(
    chat_db: Path,
    *,
    doc_id: str = "",
    msg_ids: set[int] | None = None,
    hashes: set[str] | None = None,
    mute_term: str = "",
) -> None:
    if not chat_db.exists():
        return
    mset = set(msg_ids or ())
    hset = set(hashes or ())
    conn = _db.connect(chat_db, timeout=15.0)
    try:
        source_sessions = {}
        for mid in mset:
            source = conn.execute("SELECT session FROM messages WHERE id=?", (mid,)).fetchone()
            if source:
                source_sessions.setdefault(source[0], set()).add(mid)
        has_fu = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='followups'"
        ).fetchone()
        if has_fu:
            rows = conn.execute("SELECT id, text, ref_id, source_msg_id FROM followups").fetchall()
            drop_fu = []
            for fid, ftext, ref_id, smid in rows:
                mt_hit = bool(mute_term and _norm(mute_term) and _norm(mute_term) in _norm(ftext or ""))
                if ((doc_id and ref_id == doc_id)
                        or (smid and int(smid) in mset)
                        or _matches_hashes(ftext or "", hset)
                        or mt_hit):
                    drop_fu.append((int(fid),))
            if drop_fu:
                with conn:
                    conn.executemany("DELETE FROM followups WHERE id=?", drop_fu)

        has_sd = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='summary_derivations'"
        ).fetchone()
        if has_sd:
            srows = conn.execute(
                "SELECT session, lo, hi, step, item_key, payload FROM summary_derivations"
            ).fetchall()
            drop_sd = []
            for ses, lo, hi, step, ikey, payload in srows:
                hit_doc = bool(doc_id and doc_id in (payload or ""))
                hit_msg = any(int(lo) < mid <= int(hi) for mid in source_sessions.get(ses, ()))
                hit_hash = _matches_hashes(payload or "", hset)
                if hit_doc or hit_msg or hit_hash:
                    drop_sd.append((ses, lo, hi, step, ikey))
            if drop_sd:
                with conn:
                    conn.executemany(
                        "DELETE FROM summary_derivations "
                        "WHERE session=? AND lo=? AND hi=? AND step=? AND item_key=?",
                        drop_sd,
                    )

        has_dg = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='session_digest'"
        ).fetchone()
        if has_dg and (hset or mute_term or mset):
            drows = conn.execute("SELECT session, digest, last_id FROM session_digest").fetchall()
            for ses, dtext, last_id in drows:
                cleaned = _scrub_digest_text(dtext or "", hset, mute_term)
                if (any(mid <= int(last_id or 0) for mid in source_sessions.get(ses, ()))
                        and cleaned == (dtext or "")):
                    # 若被删原话在纪要水位之内但字面被完全意译，用剩余未屏蔽的用户消息重拼简明纪要
                    rem = conn.execute(
                        "SELECT id, content FROM messages WHERE session=? AND role='user' "
                        "AND id<=? ORDER BY id DESC LIMIT 12",
                        (ses, int(last_id or 0)),
                    ).fetchall()
                    kept_lines = [
                        direct_words(c)[:60] for mid, c in reversed(rem)
                        if int(mid) not in mset and not is_suppressed(msg_ids=(int(mid),), text=c, db_path=chat_db)
                    ]
                    cleaned = "；".join(x for x in kept_lines if x)[:600]
                if cleaned != (dtext or ""):
                    with conn:
                        if cleaned:
                            conn.execute(
                                "UPDATE session_digest SET digest=?, updated_ts=? WHERE session=?",
                                (cleaned, time.time(), ses),
                            )
                        else:
                            conn.execute("DELETE FROM session_digest WHERE session=?", (ses,))
    finally:
        conn.close()


def _delete_memory_docs_matching(mem, *, doc_ids: set[str], msg_ids: set[int], hashes: set[str]) -> int:
    if mem is None:
        return 0
    target_docs = set(doc_ids)
    try:
        conn = mem._conn()
        try:
            rows = conn.execute("SELECT doc_id, text, metadata FROM documents").fetchall()
        finally:
            conn.close()
    except Exception:  # noqa: BLE001
        rows = []
    for did, text, meta in rows:
        if did in target_docs:
            continue
        try:
            m = json.loads(meta or "{}")
        except Exception:  # noqa: BLE001
            m = {}
        sids = {int(x) for x in (m.get("source_msg_ids") or ()) if str(x).isdigit()}
        if (sids and (sids & msg_ids)) or _matches_hashes(text or "", hashes):
            target_docs.add(str(did))
    deleted = 0
    for did in target_docs:
        if mem.delete(did):
            deleted += 1
    if deleted:
        mem._mat = None
    return deleted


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
                except OSError:
                    pass
    finally:
        conn.close()

    raw_dir = learn_store.RAW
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
    if not clean and not doc_id and not msg_ids:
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
    _save_record(rec)
    return {"ok": True, "tier": "mute", "id": rec["id"]}


async def purge_derived(core, doc_id: str) -> dict:
    """第二级遗忘：删除派生记忆、向量、关联跟进、补偿作业、画像与纪要残留，并落防复活墓碑。"""
    mem = getattr(core, "memory", None)
    if mem is None:
        return {"ok": False, "reason": "no_memory"}
    if not hasattr(mem, "_conn"):
        ok = bool(mem.delete(doc_id))
        return {"ok": ok, "tier": "derived", "deleted_docs": 1 if ok else 0}
    text = ""
    sids: list[int] = []
    conn = mem._conn()
    try:
        row = conn.execute("SELECT text, metadata FROM documents WHERE doc_id=?", (doc_id,)).fetchone()
    finally:
        conn.close()
    if not row:
        mem.delete(doc_id)
        return {"ok": False, "reason": "not_found"}
    text = str(row[0] or "")
    try:
        meta = json.loads(row[1] or "{}")
    except Exception:  # noqa: BLE001
        meta = {}
    sids = [int(x) for x in (meta.get("source_msg_ids") or ()) if str(x).isdigit()]
    extra_facts = [str(x) for x in (meta.get("key_facts") or ()) if x]
    hashes = clause_hashes(text, extra_texts=extra_facts)
    rec = {
        "id": "fg-" + uuid.uuid4().hex[:10],
        "tier": "derived",
        "doc_id": doc_id,
        "msg_ids": sids,
        "hashes": hashes,
        "mute_term": "",
        "created_at": time.time(),
    }
    _save_record(rec)
    deleted_docs = _delete_memory_docs_matching(
        mem, doc_ids={doc_id}, msg_ids=set(sids), hashes=set(hashes),
    )
    _clean_chat_derivatives(_chat_db(), doc_id=doc_id, msg_ids=set(sids), hashes=set(hashes))
    _clean_profile_and_corrections(set(sids), set(hashes))
    return {"ok": deleted_docs > 0, "tier": "derived", "id": rec["id"], "deleted_docs": deleted_docs}


async def purge_raw(core, msg_id: int) -> dict:
    """第三级遗忘：删除原话消息、图片附件、派生记忆、纪要与日志残留；墓碑仅存哈希不留明文。"""
    mid = int(msg_id or 0)
    if mid <= 0:
        return {"ok": False, "reason": "invalid_id"}
    chat_db = _chat_db()
    if not chat_db.exists():
        return {"ok": False, "reason": "not_found"}
    conn = _db.connect(chat_db, timeout=10.0)
    try:
        row = conn.execute("SELECT session,role,content,ts FROM messages WHERE id=?", (mid,)).fetchone()
    finally:
        conn.close()
    if not row:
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
    _save_record(rec)
    mem = getattr(core, "memory", None)
    deleted_docs = _delete_memory_docs_matching(
        mem, doc_ids=set(), msg_ids={mid}, hashes=set(hashes),
    )
    _clean_chat_derivatives(chat_db, msg_ids={mid}, hashes=set(hashes))
    _delete_raw_messages(chat_db, {mid}, set(hashes))
    _clean_profile_and_corrections({mid}, set(hashes))
    return {"ok": True, "tier": "raw", "id": rec["id"], "deleted_docs": deleted_docs}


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

    mem = getattr(core, "memory", None) if core is not None else None
    derived_docs: set[str] = set()
    derived_msgs: set[int] = set()
    derived_hashes: set[str] = set()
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
                    hashes = rec["hashes"]
                    fingerprints = {item for item in hashes if item.startswith("raw:")}
                    for mid in rec["msg_ids"]:
                        row = conn.execute(
                            "SELECT session,role,content,ts FROM messages WHERE id=?", (mid,)).fetchone()
                        if row is None:
                            continue
                        # 老墓碑没有身份指纹，只允许完整正文哈希匹配，片段命中不触发删原话。
                        same = (_raw_fingerprint(*row) in fingerprints if fingerprints
                                else bool(hashes and hash_clause(row[2]) == hashes[0]))
                        if same:
                            raw_msgs.add(mid)
                        else:
                            reused_raw_ids.add(mid)
        finally:
            conn.close()
    for rec in merged:
        if rec["tier"] in ("derived", "raw"):
            if rec["doc_id"]:
                derived_docs.add(rec["doc_id"])
            derived_msgs.update(rec["msg_ids"])
            derived_hashes.update(rec["hashes"])
        if rec["tier"] == "raw":
            raw_hashes.update(rec["hashes"])

    derived_msgs.difference_update(reused_raw_ids - raw_msgs)
    if reused_raw_ids - raw_msgs:
        log.warning("遗忘恢复：保留 %d 条编号相同但身份不匹配的消息", len(reused_raw_ids - raw_msgs))

    if derived_docs or derived_msgs or derived_hashes:
        _delete_memory_docs_matching(mem, doc_ids=derived_docs, msg_ids=derived_msgs, hashes=derived_hashes)
        _clean_chat_derivatives(cdb, msg_ids=derived_msgs, hashes=derived_hashes)
        _clean_profile_and_corrections(derived_msgs, derived_hashes)
    if raw_msgs:
        _delete_raw_messages(cdb, raw_msgs, raw_hashes)
    return len(merged)
