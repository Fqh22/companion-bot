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

    def _tool_search(core, args: dict) -> str:
        hits = store.search(
            str((args or {}).get("query") or ""),
            limit=int((args or {}).get("limit") or 5),
            as_of=str((args or {}).get("as_of") or "").strip(),
        )
        if not hits:
            return "未在 Markdown 记忆库中检索到相关条目。"
        return "\n\n".join(
            f"[{h['id']}] {h['title']}（{h['valid_from'][:10]}）\n{h['body']}" for h in hits
        )

    def _tool_read(core, args: dict) -> str:
        return store.read(str((args or {}).get("id") or ""))

    def _tool_save(core, args: dict) -> str:
        title = str((args or {}).get("title") or "").strip()
        content = str((args or {}).get("content") or "").strip()
        if not title or not content:
            return "title 和 content 不能为空。"
        tags = (args or {}).get("tags") or []
        supersedes = str((args or {}).get("supersedes") or "").strip()
        related = (args or {}).get("related") or []
        src_ids: list[int] = []
        try:
            from app_core.runtime import ACTIVE_INBOUND_ID

            mid = int(ACTIVE_INBOUND_ID.get() or 0)
            if mid > 0:
                src_ids = [mid]
        except Exception:  # noqa: BLE001
            src_ids = []
        try:
            meta = store.save(title, content, tags=tags if isinstance(tags, list) else [],
                              supersedes=supersedes,
                              related=related if isinstance(related, list) else [],
                              source_msg_ids=src_ids)
        except ValueError as e:
            return str(e)
        extra = f"（已取代旧记忆 {supersedes}）" if supersedes else ""
        if meta.get("related"):
            extra += f"（关联 {len(meta['related'])} 条）"
        return f"已保存 Markdown 记忆 [{meta['id']}] {meta['title']}{extra}"

    if bool(ctx.config.get("tools_enabled", True)):
        ctx.add_tool(
            "md_mem_search",
            "用本地 FTS5 全文检索 Markdown 长期记忆与知识笔记（仅在需要核实旧事或查找保存过的笔记时调用，日常闲聊无需调用；支持 as_of=YYYY-MM-DD 按日期回溯）。",
            {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "检索关键词"},
                    "limit": {"type": "integer", "description": "返回条数，默认 5"},
                    "as_of": {"type": "string", "description": "可选，回溯某天（YYYY-MM-DD）当时有效的记忆"},
                },
                "required": ["query"],
            },
            _tool_search,
            read_only=True,
        )
        ctx.add_tool(
            "md_mem_read",
            "按编号读取某条 Markdown 记忆的完整内容与 Frontmatter。",
            {"type": "object", "properties": {"id": {"type": "string"}}, "required": ["id"]},
            _tool_read,
            read_only=True,
        )
        ctx.add_tool(
            "md_mem_save",
            "写入一条长期稳定的事实、决定、偏好或值得留存的知识笔记（可用 tags 区分类型，不记录未定论的临时猜测）；若后续推翻或更新旧结论，必须填 supersedes=旧编号 将旧条目失效。",
            {
                "type": "object",
                "properties": {
                    "title": {"type": "string"},
                    "content": {"type": "string"},
                    "tags": {"type": "array", "items": {"type": "string"}},
                    "supersedes": {"type": "string", "description": "可选，被本条取代的旧记忆编号"},
                    "related": {"type": "array", "items": {"type": "string"}, "description": "可选，关联的已有记忆编号列表（自动双向挂链）"},
                },
                "required": ["title", "content"],
            },
            _tool_save,
            read_only=False,
        )

    async def _cmd(cctx) -> str:
        arg = (cctx.args or "").strip()
        if not arg or arg == "list":
            items = store.list_active(15)
            if not items:
                return "Markdown 记忆库目前为空。"
            return "\n".join(f"[{it['id']}] {it['title']} ({it['valid_from']})" for it in items)
        if arg == "rebuild":
            n = store.rebuild()
            return f"FTS5 索引重建完成，共索引 {n} 份 Markdown 文件。"
        if arg.startswith("search "):
            return _tool_search(ctx.core, {"query": arg[7:].strip()})
        if arg.startswith("asof "):
            parts = arg[5:].strip().split(" ", 1)
            if len(parts) < 2:
                return "用法：/mdmem asof YYYY-MM-DD 关键词"
            return _tool_search(ctx.core, {"as_of": parts[0], "query": parts[1]})
        return "用法：/mdmem [list | search <词> | asof <日期> <词> | rebuild]"

    ctx.add_command("mdmem", "Markdown 记忆库：/mdmem [list | search | asof | rebuild]", _cmd)

    async def _cmd_digest(cctx) -> str:
        from extensions.md_memory import digest as _digest

        core_port = ctx.resolve("core_memory")
        arg = str(cctx.args or "").strip()
        if not arg:
            return await _digest.generate(ctx.core, store, ctx.data_dir, cctx.session, days=7, core_port=core_port)
        parts = arg.split(maxsplit=1)
        sub = parts[0].lower()
        rest = parts[1].strip() if len(parts) > 1 else ""
        if sub == "show":
            return _digest.show(ctx.data_dir)
        if sub == "drop":
            return _digest.drop(ctx.data_dir)
        if sub == "keep":
            return await asyncio.to_thread(
                _digest.keep, store, ctx.data_dir, rest, session=cctx.session, core_port=core_port
            )
        if sub.isdigit():
            return await _digest.generate(ctx.core, store, ctx.data_dir, cctx.session, days=int(sub), core_port=core_port)
        return "用法：/digest [天数(1-30) | show | keep <编号|all> | drop]"

    ctx.add_command("digest", "人审记忆轻沉淀：/digest [天数 | show | keep <编号|all> | drop]", _cmd_digest, owner_only=True)
    ctx.add_job("reindex", 4, 20, lambda core, send=None: store.rebuild(), window_minutes=180)

    wd_cfg = ctx.config.get("weekly_digest")
    if isinstance(wd_cfg, dict) and bool(wd_cfg.get("enabled", False)):
        wd_weekday = max(0, min(6, int(wd_cfg.get("weekday", 6) if wd_cfg.get("weekday") is not None else 6)))
        wd_hour = max(0, min(23, int(wd_cfg.get("hour", 21) if wd_cfg.get("hour") is not None else 21)))
        wd_minute = max(0, min(59, int(wd_cfg.get("minute", 0) if wd_cfg.get("minute") is not None else 0)))
        wd_days = max(1, min(30, int(wd_cfg.get("days", 7) or 7)))
        wd_channel = str(wd_cfg.get("channel") or "qq").strip().lower()
        wd_fallback = str(wd_cfg.get("fallback_channel") or "feishu").strip().lower()

        async def _weekly_digest_job(core, send=None):
            del send
            from extensions.md_memory import digest as _digest

            res = await _digest.run_weekly_draft(
                core,
                store,
                ctx.data_dir,
                days=wd_days,
                channel=wd_channel,
                fallback_channel=wd_fallback,
                core_port=ctx.resolve("core_memory"),
                weekday=wd_weekday,
            )
            ctx.logger.info(
                "[md_memory] weekly_digest status=%s channel=%s candidates=%s",
                res.get("status"),
                res.get("channel", ""),
                res.get("candidates", 0),
            )
            return res

        ctx.add_job("weekly_digest", wd_hour, wd_minute, _weekly_digest_job, window_minutes=180)

    auto_recall = bool(ctx.config.get("auto_recall", False))
    auto_extract = bool(ctx.config.get("auto_extract", False))
    auto_extract_every = max(1, int(ctx.config.get("auto_extract_every", 6) or 6))
    turn_counts: dict[str, int] = {}

    def _grams(s: str) -> set[str]:
        t = "".join(str(s or "").split())
        return {t[i:i + 2] for i in range(len(t) - 1)} if len(t) >= 2 else ({t} if t else set())

    def _is_dup(title: str, content: str, existing: list[dict]) -> bool:
        g_new = _grams(f"{title} {content}")
        if not g_new:
            return True
        for it in existing:
            g_old = _grams(f"{it['title']} {it['body']}")
            if g_old and len(g_new & g_old) / len(g_new | g_old) >= 0.65:
                return True
        return False

    async def _before_prompt_policy(view: dict) -> str:
        if not auto_recall or not view.get("owner"):
            return ""
        user_text = str(view.get("user_text") or "").strip()
        if not user_text or user_text.startswith("/"):
            return ""
        from app_core.storage import forget_policy
        from app_core.storage.memory_port import MemoryItem
        from extensions.md_memory.policy import choose, terms

        recent: list[str] = []
        session = str(view.get("session") or "")
        if session and hasattr(ctx.core, "history"):
            try:
                rows = await ctx.core.history(session, max_items=10, max_chars=1200)
                recent = [str(r.get("content") or "").strip()
                          for r in rows if r.get("role") == "user" and str(r.get("content") or "").strip()]
                if recent and recent[-1] == user_text:
                    recent.pop()
                recent = recent[-6:]
            except Exception:  # noqa: BLE001
                recent = []

        found_ids: set[str] = set()
        for part in [user_text, *recent]:
            words = sorted(terms(part))
            for offset in range(0, len(words), 6):
                q = " ".join(words[offset:offset + 6])
                if not q:
                    continue
                for hit in await asyncio.to_thread(store.search, q, limit=5):
                    found_ids.add(str(hit["id"]))
        if not found_ids:
            return ""
        matched_items = await asyncio.to_thread(store.get_items, sorted(found_ids))
        candidates = [
            MemoryItem(
                type="fact",
                text=f"{it['title']}：{it['body']}" if it["title"] and it["title"] not in it["body"] else it["body"],
                ref=it["id"],
                confidence=it["confidence"],
                payload={
                    "source_role": "user",
                    "invalid": False,
                    "sensitive": it["sensitive"],
                    "source_msg_ids": tuple(it["source_msg_ids"]),
                },
            )
            for it in matched_items
        ]
        if not candidates:
            return ""
        decision = choose(user_text, recent, candidates, owner=True, suppressed=forget_policy.is_suppressed)
        if decision.action == "mention":
            return f"[相关记忆，自然承接即可，勿生硬背诵]\n{decision.context}"
        if decision.action == "verify":
            return f"[记忆核实提示]\n{decision.context}"
        if decision.action == "implicit":
            return f"[表达风格提示，仅顺从勿复述]\n{decision.context}"
        return ""

    async def _extract_memories(session: str) -> None:
        import json as _json
        from app_core.storage import forget_policy

        if not hasattr(ctx.core, "history") or not hasattr(ctx.core, "complete_summary"):
            return
        rows = await ctx.core.history(session, max_items=12, max_chars=2400)
        if len(rows) < 2:
            return
        dialog = "\n".join(
            f"{'他' if r.get('role') == 'user' else '我'}：{str(r.get('content') or '')[:300]}"
            for r in rows
        )
        system = (
            "你负责从最近对话里提炼 0-2 条真正值得长期记住的新事实、重要决定、偏好或明确计划。"
            "跳过寒暄、一次性闲聊、模糊猜测以及无关第三方的事；不确定就不记。"
            '只输出 JSON 数组：[{"title":"<=16字标题","content":"1-2句事实","tags":["标签"]}]，没有值得记的就输出 []。'
        )
        raw = await ctx.core.complete_summary(
            [{"role": "system", "content": system}, {"role": "user", "content": dialog}],
            max_tokens=400,
        )
        m = re.search(r"\[[\s\S]*\]", str(raw or ""))
        if not m:
            return
        entries = _json.loads(m.group(0))
        if not isinstance(entries, list):
            return
        existing = await asyncio.to_thread(store.list_items, None)
        for item in entries[:2]:
            if not isinstance(item, dict):
                continue
            title = str(item.get("title") or "").strip()[:40]
            content = str(item.get("content") or "").strip()[:400]
            if not title or not content:
                continue
            if forget_policy.is_suppressed(text=f"{title}\n{content}"):
                continue
            if _is_dup(title, content, existing):
                continue
            tags = item.get("tags") if isinstance(item.get("tags"), list) else []
            meta = await asyncio.to_thread(store.save, title, content, tags=tags)
            existing.append({"id": meta["id"], "title": title, "body": content})

    async def _after_turn_extract(view: dict) -> None:
        if not auto_extract or not view.get("owner"):
            return
        user_text = str(view.get("user_text") or "").strip()
        if not user_text or user_text.startswith("/"):
            return
        session = str(view.get("session") or "")
        if not session:
            return
        cnt = turn_counts.get(session, 0) + 1
        turn_counts[session] = cnt
        if cnt % auto_extract_every != 0:
            return
        if hasattr(ctx.core, "spawn_background"):
            ctx.core.spawn_background(_extract_memories(session))

    ctx.add_hook("before_prompt", _before_prompt_policy)
    ctx.add_hook("after_turn", _after_turn_extract)
