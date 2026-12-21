"""精简知识库扩展：kb_ext（纯 Markdown 单一真相源 + 可重建 SQLite FTS5）。

直接复用 app_core.paths.LEARN / "notes" 目录（兼容历史笔记 *.md，零迁移）。
启用方式：在 config.yaml 的 extensions.enabled 中加入 "kb_ext"。
"""
from __future__ import annotations

import re
import sqlite3
import uuid
from contextlib import closing
from datetime import datetime
from pathlib import Path

import yaml

_TOKEN_RE = re.compile(r"[A-Za-z0-9_]+|[\u4e00-\u9fff]+")
_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_SAFE_STEM_RE = re.compile(r"[^\w\u4e00-\u9fa5\-]+")


def _cjk_tokenize(text: str) -> str:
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


def _match_query(query: str) -> str:
    raw = (query or "").strip()
    if not raw:
        return ""
    groups: list[str] = []
    for chunk in raw.split():
        toks: list[str] = []
        for part in _TOKEN_RE.findall(chunk):
            if _CJK_RE.match(part):
                if len(part) >= 2:
                    toks.extend(part[i:i + 2] for i in range(len(part) - 1))
            elif len(part) >= 2:
                toks.append(part.lower())
        seen = list(dict.fromkeys(toks))
        if seen:
            expr = " AND ".join('"' + t.replace('"', '""') + '"' for t in seen[:12])
            groups.append(f"({expr})" if len(seen) > 1 else expr)
    return " OR ".join(groups[:6])


def _parse_md(path: Path) -> tuple[dict, str]:
    raw = path.read_text(encoding="utf-8", errors="replace")
    if raw.startswith("---\n"):
        parts = raw.split("\n---\n", 1)
        if len(parts) == 2:
            try:
                meta = yaml.safe_load(parts[0][4:]) or {}
            except Exception:  # noqa: BLE001
                meta = {}
            return (meta if isinstance(meta, dict) else {}), parts[1].strip()
    return {}, raw.strip()


def _dump_md(meta: dict, body: str) -> str:
    front = yaml.safe_dump(meta, allow_unicode=True, sort_keys=False).strip()
    return f"---\n{front}\n---\n\n{body.strip()}\n"


def _is_suppressed(title: str, body: str) -> bool:
    try:
        from app_core import forget_policy
        return bool(forget_policy.is_suppressed(text=f"{title}\n{body}".strip()))
    except Exception:  # noqa: BLE001
        return False


def _safe_stem(title: str) -> str:
    cleaned = _SAFE_STEM_RE.sub("-", str(title or "").strip()).strip("-_")
    return cleaned[:48] or f"note-{uuid.uuid4().hex[:8]}"


class _KBStore:
    def __init__(self, notes_dir: Path, db_path: Path) -> None:
        self.notes_dir = notes_dir
        self.notes_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._ensure_db()

    def _conn(self) -> sqlite3.Connection:
        con = sqlite3.connect(self.db_path, timeout=10)
        con.execute("PRAGMA journal_mode=WAL")
        return con

    def _ensure_db(self) -> None:
        with closing(self._conn()) as con, con:
            con.execute(
                "CREATE VIRTUAL TABLE IF NOT EXISTS kb_fts USING fts5("
                "stem UNINDEXED, title, tag, body)"
            )
            con.commit()

    def _upsert(self, stem: str, title: str, tag: str, body: str) -> None:
        with closing(self._conn()) as con, con:
            con.execute(
                "CREATE VIRTUAL TABLE IF NOT EXISTS kb_fts USING fts5("
                "stem UNINDEXED, title, tag, body)"
            )
            con.execute("DELETE FROM kb_fts WHERE stem = ?", (stem,))
            con.execute(
                "INSERT INTO kb_fts(stem, title, tag, body) VALUES (?, ?, ?, ?)",
                (stem, _cjk_tokenize(title), _cjk_tokenize(tag), _cjk_tokenize(body)),
            )
            con.commit()

    def rebuild(self) -> int:
        count = 0
        with closing(self._conn()) as con, con:
            con.execute(
                "CREATE VIRTUAL TABLE IF NOT EXISTS kb_fts USING fts5("
                "stem UNINDEXED, title, tag, body)"
            )
            con.execute("DELETE FROM kb_fts")
            for p in sorted(self.notes_dir.glob("*.md")):
                meta, body = _parse_md(p)
                title = str(meta.get("title") or p.stem)
                tag = str(meta.get("tag") or "")
                con.execute(
                    "INSERT INTO kb_fts(stem, title, tag, body) VALUES (?, ?, ?, ?)",
                    (p.stem, _cjk_tokenize(title), _cjk_tokenize(tag), _cjk_tokenize(body)),
                )
                count += 1
            con.commit()
        return count

    def write(self, title: str, content: str, *, tag: str = "", stale_days: int = 0) -> str:
        t = str(title or "").strip()[:80]
        c = str(content or "").strip()
        if not t or not c:
            return "标题和正文不能为空。"
        stem = _safe_stem(t)
        target = (self.notes_dir / f"{stem}.md").resolve()
        if target.parent != self.notes_dir.resolve():
            return "非法的笔记标题。"
        meta = {
            "title": t,
            "tag": str(tag or "").strip()[:40],
            "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        }
        if stale_days and int(stale_days) > 0:
            meta["stale_days"] = int(stale_days)
        tmp = target.with_suffix("." + uuid.uuid4().hex + ".tmp")
        tmp.write_text(_dump_md(meta, c), encoding="utf-8")
        tmp.replace(target)
        self._upsert(stem, t, meta["tag"], c)
        return f"已记下笔记《{t}》（{stem}.md）。"

    def list_notes(self, limit: int = 20) -> list[str]:
        rows = sorted(self.notes_dir.glob("*.md"), key=lambda p: p.stat().st_mtime, reverse=True)
        out: list[str] = []
        for p in rows:
            meta, body = _parse_md(p)
            title = str(meta.get("title") or p.stem)
            if _is_suppressed(title, body):
                continue
            tag = str(meta.get("tag") or "").strip()
            out.append(f"- {title}" + (f" [{tag}]" if tag else ""))
            if len(out) >= limit:
                break
        return out

    def search(self, query: str, limit: int = 3) -> list[str]:
        raw_q = (query or "").strip()
        if not raw_q:
            return []
        out: list[str] = []
        seen: set[str] = set()
        expr = _match_query(raw_q)
        if expr:
            with closing(self._conn()) as con, con:
                rows = con.execute(
                    "SELECT stem, bm25(kb_fts) AS rank FROM kb_fts WHERE kb_fts MATCH ? ORDER BY rank LIMIT ?",
                    (expr, max(1, min(30, limit * 5))),
                ).fetchall()
            for stem, _rank in rows:
                p = self.notes_dir / f"{stem}.md"
                if not p.is_file():
                    continue
                meta, body = _parse_md(p)
                title = str(meta.get("title") or stem)
                if _is_suppressed(title, body):
                    continue
                seen.add(str(stem))
                out.append(f"《{title}》\n{body[:360]}")
                if len(out) >= limit:
                    return out
        terms = [x.lower() for x in raw_q.split() if x.strip()]
        for p in sorted(self.notes_dir.glob("*.md"), key=lambda x: x.stat().st_mtime, reverse=True):
            if p.stem in seen:
                continue
            meta, body = _parse_md(p)
            title = str(meta.get("title") or p.stem)
            tag = str(meta.get("tag") or "")
            hay = f"{title}\n{tag}\n{body}".lower()
            if terms and not all(t in hay for t in terms):
                continue
            if _is_suppressed(title, body):
                continue
            out.append(f"《{title}》\n{body[:360]}")
            if len(out) >= limit:
                break
        return out

    def read(self, title: str) -> str:
        q = str(title or "").strip()
        if not q:
            return "请提供标题或关键词。"
        stem = _safe_stem(q)
        exact = (self.notes_dir / f"{stem}.md").resolve()
        candidates = [exact] if exact.parent == self.notes_dir.resolve() and exact.is_file() else []
        q_low = q.lower()
        if not candidates:
            for p in sorted(self.notes_dir.glob("*.md"), key=lambda x: x.stat().st_mtime, reverse=True):
                meta, _ = _parse_md(p)
                t = str(meta.get("title") or p.stem)
                if q_low == t.lower() or q_low in t.lower() or q_low in p.stem.lower():
                    candidates.append(p)
                    break
        if not candidates:
            return f"没找到知识页：{q}"
        meta, body = _parse_md(candidates[0])
        t = str(meta.get("title") or candidates[0].stem)
        if _is_suppressed(t, body):
            return "该笔记已被遗忘或禁提，不可读取。"
        return candidates[0].read_text(encoding="utf-8", errors="replace")[:2000]


def setup(ctx) -> None:
    from app_core import paths as _paths

    store = _KBStore(_paths.LEARN / "notes", ctx.data_dir / "kb_fts.sqlite")
    if not (ctx.data_dir / "kb_fts.sqlite").exists():
        store.rebuild()

    ctx.add_tool(
        "kb_search",
        "在本地 Markdown 知识库里按关键词检索相关笔记（SQLite FTS5，零向量费用）。",
        {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]},
        lambda core, args: "\n\n---\n\n".join(store.search(str((args or {}).get("query") or ""))) or "知识库里没搜到相关内容。",
        read_only=True,
    )
    ctx.add_tool(
        "kb_read",
        "打开知识库里指定标题的一页看全文。",
        {"type": "object", "properties": {"title": {"type": "string"}}, "required": ["title"]},
        lambda core, args: store.read(str((args or {}).get("title") or "")),
        read_only=True,
    )
    ctx.add_tool(
        "note_list",
        "列出最近写过的学习笔记。",
        {"type": "object", "properties": {}},
        lambda core, args: "\n".join(store.list_notes(20)) or "还没有学习笔记。",
        read_only=True,
    )
    ctx.add_tool(
        "note_write",
        "把值得长期保留的知识或做法写成 Markdown 笔记。",
        {
            "type": "object",
            "properties": {
                "title": {"type": "string"},
                "content": {"type": "string"},
                "tag": {"type": "string"},
                "stale_days": {"type": "integer"},
            },
            "required": ["title", "content"],
        },
        lambda core, args: store.write(
            str((args or {}).get("title") or ""),
            str((args or {}).get("content") or ""),
            tag=str((args or {}).get("tag") or ""),
            stale_days=int((args or {}).get("stale_days") or 0),
        ),
        read_only=False,
    )

    async def _cmd_reindex(cctx) -> str:
        n = store.rebuild()
        return f"知识库 FTS5 索引重建完成（{n} 篇）。"

    ctx.add_command("kb_ext_reindex", "刷新知识库 FTS5 索引", _cmd_reindex)
