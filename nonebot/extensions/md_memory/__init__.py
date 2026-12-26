"""开源借鉴插件：md_memory（Markdown 单一真相源 + 双时态取代链 + 可重建 SQLite FTS5 索引）。

借鉴自 2026 开源项目 tigerless-labs/agent-memory 的核心不变量：
1. 每条记忆是一份带 YAML Frontmatter 的独立 Markdown 文件（可读、可手改、可 Git diff）；
2. 用 valid_from / invalid_at 维护双时态取代链（支持按日期回溯，旧记忆不物理丢失）；
3. 旁边的 index.sqlite（SQLite FTS5）只是随时可丢弃重建的加速缓存，零 Embedding 费用。

启用方式：在 config.yaml 的 extensions.enabled 中加入 "md_memory"。
"""
from __future__ import annotations

import re
import asyncio
import sqlite3
from contextlib import closing
import uuid
from datetime import datetime
from pathlib import Path

import yaml

_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,80}$")
_TOKEN_RE = re.compile(r"[A-Za-z0-9_]+|[\u4e00-\u9fff]+")
_CJK_RE = re.compile(r"[\u4e00-\u9fff]")


def _valid_id(note_id: str) -> str:
    nid = str(note_id or "").strip()
    return nid if _ID_RE.fullmatch(nid) else ""


def _cjk_tokenize(text: str) -> str:
    """让 SQLite FTS5 无需外部 jieba 也能精准检索中文（连续汉字做 2-gram，英文数字原样保留）。"""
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


def _build_match_query(query: str) -> str:
    """词内 AND、词间 OR 的 FTS5 MATCH 表达式；纯单汉字返回空串回退子串扫描。"""
    raw = (query or "").strip()
    if not raw:
        return ""
    groups: list[str] = []
    for chunk in raw.split():
        toks: list[str] = []
        for part in _TOKEN_RE.findall(chunk):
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


def _is_suppressed(meta: dict, nid: str, body: str) -> bool:
    try:
        from app_core.storage import forget_policy
        doc_id = str(meta.get("legacy_doc_id") or nid)
        msg_ids = meta.get("source_msg_ids") or ()
        if not isinstance(msg_ids, (list, tuple)):
            msg_ids = ()
        title = str(meta.get("title") or "")
        return bool(forget_policy.is_suppressed(
            doc_id=doc_id, msg_ids=msg_ids, text=f"{title}\n{body}".strip()
        ))
    except Exception:  # noqa: BLE001
        return True


def _parse_md(path: Path) -> tuple[dict, str]:
    return _decode(path, path.read_text(encoding="utf-8"))


def _decode(path, raw):
    if raw.startswith("---\n"):
        parts = raw.split("\n---\n", 1)
        if len(parts) == 2:
            meta = yaml.safe_load(parts[0][4:]) or {}
            return (meta if isinstance(meta, dict) else {}), parts[1].strip()
    return {"id": path.stem, "title": path.stem}, raw.strip()


def _dump_md(meta: dict, body: str) -> str:
    front = yaml.safe_dump(meta, allow_unicode=True, sort_keys=False).strip()
    return f"---\n{front}\n---\n\n{body.strip()}\n"


class _Store:
    def __init__(self, root: Path) -> None:
        self.notes_dir = root / "notes"
        self.notes_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = root / "index.sqlite"
        self._ensure_db()

    def _conn(self) -> sqlite3.Connection:
        con = sqlite3.connect(self.db_path, timeout=10)
        con.execute("PRAGMA journal_mode=WAL")
        return con

    def _ensure_db(self) -> None:
        with closing(self._conn()) as con, con:
            con.execute(
                "CREATE VIRTUAL TABLE IF NOT EXISTS notes_fts USING fts5("
                "note_id UNINDEXED, title, tags, body, valid_from UNINDEXED, invalid_at UNINDEXED)"
            )
            con.commit()

    def _note_path(self, note_id: str) -> Path | None:
        nid = _valid_id(note_id)
        if not nid:
            return None
        base = self.notes_dir.resolve()
        candidate = (self.notes_dir / f"{nid}.md").resolve()
        if candidate.parent != base:
            return None
        return candidate

    def _upsert_index(self, meta: dict, body: str) -> None:
        nid = str(meta.get("id") or "")
        if not nid:
            return
        title = str(meta.get("title") or nid)
        tags = " ".join(str(t) for t in (meta.get("tags") or []))
        with closing(self._conn()) as con, con:
            con.execute("DELETE FROM notes_fts WHERE note_id = ?", (nid,))
            con.execute(
                "INSERT INTO notes_fts(note_id, title, tags, body, valid_from, invalid_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (
                    nid,
                    _cjk_tokenize(title),
                    _cjk_tokenize(tags),
                    _cjk_tokenize(body),
                    str(meta.get("valid_from") or ""),
                    str(meta.get("invalid_at") or ""),
                ),
            )
            con.commit()

    def _rebuild_in_db(self) -> int:
        count = 0
        with closing(self._conn()) as con, con:
            con.execute(
                "CREATE VIRTUAL TABLE IF NOT EXISTS notes_fts USING fts5("
                "note_id UNINDEXED, title, tags, body, valid_from UNINDEXED, invalid_at UNINDEXED)"
            )
            con.execute("DELETE FROM notes_fts")
            for p in sorted(self.notes_dir.glob("*.md")):
                meta, body = _parse_md(p)
                nid = str(meta.get("id") or p.stem)
                title = str(meta.get("title") or nid)
                tags = " ".join(str(t) for t in (meta.get("tags") or []))
                con.execute(
                    "INSERT INTO notes_fts(note_id, title, tags, body, valid_from, invalid_at) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        nid,
                        _cjk_tokenize(title),
                        _cjk_tokenize(tags),
                        _cjk_tokenize(body),
                        str(meta.get("valid_from") or ""),
                        str(meta.get("invalid_at") or ""),
                    ),
                )
                count += 1
            con.commit()
        return count

    def rebuild(self) -> int:
        """事务内重建 FTS5 索引：验证“丢弃索引知识丢失严格为零”。"""
        try:
            return self._rebuild_in_db()
        except sqlite3.DatabaseError:
            try:
                self.db_path.unlink(missing_ok=True)
            except OSError:
                pass
            self._ensure_db()
            return self._rebuild_in_db()

    def save(self, title: str, content: str, *, tags: list[str] | None = None,
             supersedes: str = "", related: list[str] | None = None,
             source_msg_ids=()) -> dict:
        now_iso = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        nid = f"{datetime.now().strftime('%Y%m%d')}-{uuid.uuid4().hex[:6]}"
        sup = str(supersedes or "").strip()
        old_updated: tuple[dict, str] | None = None
        if sup:
            old_path = self._note_path(sup)
            if old_path is None:
                raise ValueError(f"非法的旧记忆编号：{sup}")
            if old_path.exists():
                old_meta, old_body = _parse_md(old_path)
                old_meta["id"] = str(old_meta.get("id") or sup)
                old_meta["invalid_at"] = now_iso
                old_meta["superseded_by"] = nid
                old_updated = (old_meta, old_body)

        valid_related: list[str] = []
        related_targets: list[tuple[Path, dict, str]] = []
        for raw_rid in (related or ()):
            rid = _valid_id(str(raw_rid or ""))
            if not rid or rid == nid or rid == sup or rid in valid_related:
                continue
            rpath = self._note_path(rid)
            if rpath is None or not rpath.exists():
                continue
            rmeta, rbody = _parse_md(rpath)
            if rmeta.get("invalid_at"):
                continue
            rmeta["id"] = str(rmeta.get("id") or rid)
            valid_related.append(rid)
            related_targets.append((rpath, rmeta, rbody))
            if len(valid_related) >= 8:
                break

        meta = {
            "id": nid,
            "title": str(title).strip()[:80],
            "tags": [str(t).strip() for t in (tags or []) if str(t).strip()],
            "valid_from": now_iso,
            "invalid_at": "",
            "supersedes": sup,
            "related": valid_related,
            "source_msg_ids": list(source_msg_ids),
        }
        path = self._note_path(nid)
        assert path is not None
        with path.open("x", encoding="utf-8") as stream:
            stream.write(_dump_md(meta, content))
        if old_updated is not None:
            tmp = old_path.with_suffix("." + uuid.uuid4().hex + ".tmp")
            tmp.write_text(_dump_md(*old_updated), encoding="utf-8")
            tmp.replace(old_path)
            self._upsert_index(old_updated[0], old_updated[1])
        for rpath, rmeta, rbody in related_targets:
            cur_rel = [str(x).strip() for x in (rmeta.get("related") or ()) if str(x).strip()]
            if nid not in cur_rel:
                cur_rel.append(nid)
            rmeta["related"] = cur_rel[-12:]
            rtmp = rpath.with_suffix("." + uuid.uuid4().hex + ".tmp")
            rtmp.write_text(_dump_md(rmeta, rbody), encoding="utf-8")
            rtmp.replace(rpath)
        self._upsert_index(meta, content)
        return meta

    def archive(self, note_id: str, *, reason: str = "") -> dict | None:
        p = self._note_path(note_id)
        if p is None or not p.exists():
            return None
        meta, body = _parse_md(p)
        if meta.get("invalid_at"):
            return None
        now_iso = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        meta["id"] = str(meta.get("id") or p.stem)
        meta["invalid_at"] = now_iso
        clean_reason = str(reason or "").strip()[:120]
        if clean_reason:
            meta["archive_reason"] = clean_reason
        tmp = p.with_suffix("." + uuid.uuid4().hex + ".tmp")
        tmp.write_text(_dump_md(meta, body), encoding="utf-8")
        tmp.replace(p)
        self._upsert_index(meta, body)
        return meta

    def search(self, query: str, *, limit: int = 5, as_of: str = "") -> list[dict]:
        raw_q = (query or "").strip()
        if not raw_q:
            return []
        fts_expr = _build_match_query(raw_q)
        rows = []
        if fts_expr:
            with closing(self._conn()) as con, con:
                rows = con.execute(
                    "SELECT note_id, valid_from, invalid_at, bm25(notes_fts) AS rank "
                    "FROM notes_fts WHERE notes_fts MATCH ? ORDER BY rank LIMIT ?",
                    (fts_expr, max(1, min(40, limit * 5))),
                ).fetchall()
        out: list[dict] = []
        seen: set[str] = set()
        for nid, vf, ia, _rank in rows:
            if as_of:
                if vf and vf[:10] > as_of:
                    continue
                if ia and ia[:10] <= as_of:
                    continue
            else:
                if ia:
                    continue
            p = self._note_path(str(nid))
            if p is None or not p.exists():
                continue
            meta, body = _parse_md(p)
            if _is_suppressed(meta, str(nid), body):
                continue
            seen.add(str(nid))
            out.append({"id": str(nid), "title": meta.get("title", nid),
                        "valid_from": vf, "body": body[:300]})
            if len(out) >= limit:
                return out
        if not fts_expr or len(out) < limit:
            terms = [t.lower() for t in raw_q.split() if t.strip()]
            for p in sorted(self.notes_dir.glob("*.md"), reverse=True):
                meta, body = _parse_md(p)
                nid = str(meta.get("id") or p.stem)
                if nid in seen:
                    continue
                vf = str(meta.get("valid_from") or "")
                ia = str(meta.get("invalid_at") or "")
                if as_of:
                    if vf and vf[:10] > as_of:
                        continue
                    if ia and ia[:10] <= as_of:
                        continue
                elif ia:
                    continue
                title = str(meta.get("title") or nid)
                tags = " ".join(str(t) for t in (meta.get("tags") or []))
                hay = f"{title}\n{tags}\n{body}".lower()
                if terms and not all(t in hay for t in terms):
                    continue
                if _is_suppressed(meta, nid, body):
                    continue
                out.append({"id": nid, "title": title, "valid_from": vf, "body": body[:300]})
                if len(out) >= limit:
                    break
        return out

    def read(self, note_id: str) -> str:
        p = self._note_path(note_id)
        if p is None:
            return f"非法的记忆编号：{note_id}"
        if not p.exists():
            return f"未找到记忆文件：{note_id}"
        meta, body = _parse_md(p)
        nid = str(meta.get("id") or p.stem)
        if _is_suppressed(meta, nid, body):
            return "该记忆已被遗忘或禁提，不可读取。"
        raw_text = p.read_text(encoding="utf-8")[:2000]
        rel_ids = meta.get("related") or ()
        links: list[str] = []
        if isinstance(rel_ids, (list, tuple)):
            seen_rel: set[str] = set()
            for raw_rid in rel_ids:
                rid = _valid_id(str(raw_rid or ""))
                if not rid or rid == nid or rid in seen_rel:
                    continue
                seen_rel.add(rid)
                rp = self._note_path(rid)
                if rp is None or not rp.exists():
                    continue
                rmeta, rbody = _parse_md(rp)
                if rmeta.get("invalid_at") or _is_suppressed(rmeta, rid, rbody):
                    continue
                links.append(f"- [{rid}] {rmeta.get('title', rid)}")
                if len(links) >= 8:
                    break
        if links:
            return raw_text.rstrip() + "\n\n[关联记忆]\n" + "\n".join(links)
        return raw_text

    def _load_item(self, path: Path) -> dict | None:
        meta, body = _parse_md(path)
        if meta.get("invalid_at"):
            return None
        nid = str(meta.get("id") or path.stem)
        if _is_suppressed(meta, nid, body):
            return None
        return {
            "id": nid,
            "title": str(meta.get("title") or nid),
            "body": body,
            "valid_from": str(meta.get("valid_from") or ""),
            "source_msg_ids": list(meta.get("source_msg_ids") or ()),
            "confidence": float(meta.get("confidence", 1.0) or 1.0),
            "sensitive": bool(meta.get("sensitive", False)),
        }

    def get_items(self, note_ids) -> list[dict]:
        """按编号精准读取活跃 Markdown 记忆，避免 list_items(80) 截断已命中条目。"""
        items: list[dict] = []
        seen: set[str] = set()
        for raw_id in note_ids:
            nid = _valid_id(str(raw_id or ""))
            if not nid or nid in seen:
                continue
            seen.add(nid)
            path = self._note_path(nid)
            if path is None or not path.exists():
                continue
            item = self._load_item(path)
            if item is not None:
                items.append(item)
        return items

    def list_items(self, limit: int | None = 80) -> list[dict]:
        """返回活跃 Markdown 记忆的完整元数据，供 rule-policy 候选组装与去重使用。"""
        items: list[dict] = []
        for p in sorted(self.notes_dir.glob("*.md"), reverse=True):
            item = self._load_item(p)
            if item is None:
                continue
            items.append(item)
            if limit is not None and limit > 0 and len(items) >= limit:
                break
        return items

    def list_active(self, limit: int = 15) -> list[dict]:
        items: list[dict] = []
        for p in sorted(self.notes_dir.glob("*.md"), reverse=True):
            meta, body = _parse_md(p)
            if meta.get("invalid_at"):
                continue
            nid = str(meta.get("id") or p.stem)
            if _is_suppressed(meta, nid, body):
                continue
            items.append({"id": nid, "title": meta.get("title", p.stem),
                          "valid_from": str(meta.get("valid_from") or "")[:10]})
            if len(items) >= limit:
                break
        return items


class MarkdownPort:
    def __init__(self, store, core):
        self.store, self.core = store, core

    async def recall(self, query, types=("fact",), limit=5, qv=None, touch=True, trace=None):
        from app_core.storage.memory_port import MemoryItem
        if "fact" not in types:
            return []
        hits = await asyncio.to_thread(self.store.search, query, limit=limit)
        return [MemoryItem("fact", h["body"], ref=h["id"], source="md_memory") for h in hits]

    async def remember(self, item):
        if item.type != "fact" or not item.text.strip():
            raise ValueError("MarkdownPort requires a fact")
        meta = await asyncio.to_thread(self.store.save, item.payload.get("title", item.text[:30]),
                                       item.text, supersedes=item.supersedes or "",
                                       source_msg_ids=item.payload.get("source_msg_ids", ()))
        return meta["id"]

    async def forget(self, ref, type="fact"):
        from app_core.storage import forget_policy
        path = self.store._note_path(ref)
        if type != "fact" or not path or not path.is_file():
            return False
        meta, text = _parse_md(path)
        ids = [int(x) for x in meta.get("source_msg_ids", ()) if str(x).isdigit()]
        await forget_policy.forget_document(self.core, str(meta.get("legacy_doc_id") or ref),
                                             ids, forget_policy.clause_hashes(text))
        return not path.exists()


def setup(ctx) -> None:
    from app_core.infra.extension_state import TextState
    from extensions.md_memory.handlers import register_handlers

    def sanitize(name, raw):
        from app_core.storage import forget_policy
        meta, body = _decode(Path(name), raw)
        source = meta.get("source_msg_ids") or ()
        if not isinstance(source, (list, tuple)):
            raise ValueError("invalid source references")
        if forget_policy.is_suppressed(doc_id=str(meta.get("legacy_doc_id") or meta.get("id") or Path(name).stem),
                                       msg_ids=source, text=f"{meta.get('title', '')}\n{body}".strip(),
                                       purge_only=True):
            return ""
        return raw

    needs_index = not (ctx.data_dir / "index.sqlite").exists()
    store = _Store(ctx.data_dir)
    if needs_index:
        store.rebuild()
    ctx.persistent(TextState(ctx.data_dir, ("notes/*.md",), sanitize, store.rebuild))
    ctx.provide("memory", MarkdownPort(store, ctx.core))
    register_handlers(ctx, store)
