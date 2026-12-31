"""可重建的 FTS5 排序缓存。SQLite 不可用时，读写仍以 Markdown 为准。"""
from __future__ import annotations

import logging
import re
import sqlite3
import uuid
from contextlib import closing
from pathlib import Path

log = logging.getLogger("qqbot.md_memory")
_SCHEMA = ("CREATE VIRTUAL TABLE IF NOT EXISTS notes_fts USING fts5("
           "note_id UNINDEXED, title, tags, body, valid_from UNINDEXED, invalid_at UNINDEXED)")
_INSERT = "INSERT INTO notes_fts(note_id,title,tags,body,valid_from,invalid_at) VALUES (?,?,?,?,?,?)"
_TOKEN_RE = re.compile(r"[A-Za-z0-9_]+|[\u4e00-\u9fff]+")
_CJK_RE = re.compile(r"[\u4e00-\u9fff]")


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


def _row(meta, body):
    nid = str(meta["id"])
    tags = " ".join(str(t) for t in (meta.get("tags") or ()))
    return (nid, _cjk_tokenize(str(meta.get("title") or nid)), _cjk_tokenize(tags),
            _cjk_tokenize(body), str(meta.get("valid_from") or ""), str(meta.get("invalid_at") or ""))


class NoteIndex:
    def __init__(self, path: Path):
        self.path = path
        self.issue = ""
        self.corrupt = False
        try:
            with closing(self._connect()) as db, db:
                db.execute(_SCHEMA)
        except (OSError, sqlite3.Error) as exc:
            self._failed(exc)

    def _connect(self):
        if self.path.is_symlink():
            raise OSError("invalid index path")
        return sqlite3.connect(self.path, timeout=1)

    def _failed(self, exc):
        code = getattr(exc, "sqlite_errorcode", 0) & 255
        self.corrupt = code in {sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB}
        self.issue = "长期记忆索引不可用，当前直接搜索 Markdown。可用 /mdmem rebuild 重建。"
        log.warning("索引读写失败，改用 Markdown：%s", type(exc).__name__)

    def update(self, meta, body):
        if self.issue:
            return
        try:
            with closing(self._connect()) as db, db:
                db.execute("DELETE FROM notes_fts WHERE note_id=?", (meta["id"],))
                db.execute(_INSERT, _row(meta, body))
        except (OSError, sqlite3.Error) as exc:
            self._failed(exc)

    def rebuild(self, entries, *, repair=False) -> int:
        """加锁、只读或缺少 FTS5 时不动原库。确认为损坏且用户要求重建时保留原文件。"""
        try:
            if repair and self.corrupt and self.path.is_file() and not self.path.is_symlink():
                if any(Path(str(self.path) + suffix).exists() for suffix in ("-wal", "-shm", "-journal")):
                    return 0
                self.path.rename(self.path.with_suffix(".damaged-" + uuid.uuid4().hex[:10]))
            with closing(self._connect()) as db, db:
                db.execute(_SCHEMA)
                db.execute("DELETE FROM notes_fts")
                count = 0
                for meta, body in entries:
                    db.execute(_INSERT, _row(meta, body))
                    count += 1
            self.issue = ""
            self.corrupt = False
            return count
        except (OSError, sqlite3.Error) as exc:
            self._failed(exc)
            return 0

    def ranked(self, query, limit):
        expr = _build_match_query(query[:1024])
        if self.issue or not expr:
            return []
        try:
            with closing(self._connect()) as db:
                return [str(row[0]) for row in db.execute(
                    "SELECT note_id FROM notes_fts WHERE notes_fts MATCH ? ORDER BY bm25(notes_fts) LIMIT ?",
                    (expr, min(100, limit * 5)))]
        except (OSError, sqlite3.Error) as exc:
            self._failed(exc)
            return []
