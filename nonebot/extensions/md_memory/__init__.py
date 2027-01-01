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
import logging
import math
from itertools import chain
import uuid
from datetime import datetime
from pathlib import Path

import yaml

from extensions.md_memory.index import NoteIndex
from extensions.md_memory.policy import (
    normalize_bool, normalize_confidence, normalize_kind, normalize_status,
)

log = logging.getLogger("qqbot.md_memory")

_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,80}$")


def _valid_id(note_id: str) -> str:
    nid = str(note_id or "").strip()
    return nid if _ID_RE.fullmatch(nid) else ""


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
    if path.is_symlink():
        raise ValueError("记忆文件不能是链接")
    return _decode(path, path.read_text(encoding="utf-8-sig"))


def _decode(path, raw):
    raw = raw.removeprefix("\ufeff")
    if not raw.startswith("---\n"):
        return {"id": path.stem, "title": path.stem}, raw.strip()
    front, end, text = raw[4:].partition("\n---\n")
    if not end:
        raise ValueError("记忆元数据不完整")
    try:
        meta = yaml.safe_load(front)
    except (yaml.YAMLError, RecursionError):
        raise ValueError("记忆元数据无法解析") from None
    if not isinstance(meta, dict) or str(meta.get("id") or path.stem) != path.stem:
        raise ValueError("记忆编号与文件不一致")
    meta["id"] = path.stem
    if isinstance(meta.get("tags"), str):
        meta["tags"] = [meta["tags"]]
    for key in ("tags", "related", "source_msg_ids"):
        if meta.get(key) is not None and not isinstance(meta[key], list):
            raise ValueError("记忆引用或标签无效")
    try:
        if not math.isfinite(float(meta.get("confidence", 1))):
            raise ValueError
    except (ValueError, TypeError, OverflowError):
        raise ValueError("记忆置信度无效") from None
    return meta, text.strip()


def _dump_md(meta: dict, body: str) -> str:
    front = yaml.safe_dump(meta, allow_unicode=True, sort_keys=False).strip()
    return f"---\n{front}\n---\n\n{body.strip()}\n"


def _meta_flags(meta: dict) -> dict:
    kind = normalize_kind(str(meta.get("kind") or ""))
    return {
        "kind": kind, "status": normalize_status(str(meta.get("status") or "active")),
        "sensitive": bool(normalize_bool(meta.get("sensitive")) or kind == "sensitive"),
        "confidence": normalize_confidence(meta.get("confidence"), 1.0),
    }


class _Store:
    def __init__(self, root: Path) -> None:
        self.notes_dir = root / "notes"
        self.notes_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = root / "index.sqlite"
        self.invalid = set()
        self.index = NoteIndex(self.db_path)

    def skip_invalid(self, path):
        if path.name not in self.invalid:
            log.warning("跳过一份不可读的 Markdown 记忆，原文件已保留")
        self.invalid.add(path.name)

    def _load(self, path):
        try:
            note = _parse_md(path)
        except (ValueError, OSError, RuntimeError):
            self.skip_invalid(path)
            return None, ""
        self.invalid.discard(path.name)
        return note

    def issues(self):
        result = [self.index.issue] if self.index.issue else []
        if self.invalid:
            result.append(f"有 {len(self.invalid)} 份长期记忆暂不可读，已跳过并保留原文件。")
        return result

    def _note_path(self, note_id: str) -> Path | None:
        nid = _valid_id(note_id)
        if not nid:
            return None
        base = self.notes_dir.resolve()
        candidate = base / f"{nid}.md"
        if candidate.is_symlink():
            return None
        if candidate.parent != base:
            return None
        return candidate

    def rebuild(self, *, repair=False) -> int:
        def entries():
            for path in sorted(self.notes_dir.glob("*.md")):
                meta, body = self._load(path)
                if meta is not None:
                    yield meta, body
        return self.index.rebuild(entries(), repair=repair)

    def save(self, title: str, content: str, *, tags: list[str] | None = None,
             supersedes: str = "", related: list[str] | None = None,
             source_msg_ids=(), kind: str = "", status: str = "active",
             sensitive: bool = False, confidence: float = 1.0) -> dict:
        now_iso = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        nid = f"{datetime.now().strftime('%Y%m%d')}-{uuid.uuid4().hex[:6]}"
        sup = str(supersedes or "").strip()
        old_updated: tuple[dict, str] | None = None
        if sup:
            old_path = self._note_path(sup)
            if old_path is None:
                raise ValueError(f"非法的旧记忆编号：{sup}")
            if not old_path.is_file():
                raise ValueError("旧记忆不存在，未执行取代")
            old_meta, old_body = _parse_md(old_path)
            if old_meta.get("invalid_at") or _is_suppressed(old_meta, sup, old_body):
                raise ValueError("旧记忆已归档或禁提，未执行取代")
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
            rmeta, rbody = self._load(rpath)
            if not rmeta or rmeta.get("invalid_at") or _is_suppressed(rmeta, rid, rbody):
                continue
            rmeta["id"] = str(rmeta.get("id") or rid)
            valid_related.append(rid)
            related_targets.append((rpath, rmeta, rbody))
            if len(valid_related) >= 8:
                break

        clean_kind, clean_status = normalize_kind(kind), normalize_status(status)
        conf = normalize_confidence(confidence, 1.0)
        is_sens = normalize_bool(sensitive) or clean_kind == "sensitive"
        meta = {
            "id": nid, "title": str(title).strip()[:80],
            "tags": [str(t).strip() for t in (tags or []) if str(t).strip()],
            "valid_from": now_iso, "invalid_at": "", "supersedes": sup,
            "related": valid_related, "source_msg_ids": list(source_msg_ids),
        }
        if clean_kind:
            meta["kind"] = clean_kind
        if clean_status == "resolved" or clean_kind == "ongoing":
            meta["status"] = clean_status
        if is_sens:
            meta["sensitive"] = True
        if conf < 1.0:
            meta["confidence"] = round(conf, 2)
        path = self._note_path(nid)
        assert path is not None
        with path.open("x", encoding="utf-8") as stream:
            stream.write(_dump_md(meta, content))
        if old_updated is not None:
            self._write_existing(old_path, *old_updated, reindex=True)
        for rpath, rmeta, rbody in related_targets:
            cur_rel = [str(x).strip() for x in (rmeta.get("related") or ()) if str(x).strip()]
            if nid not in cur_rel:
                cur_rel.append(nid)
            rmeta["related"] = cur_rel[-12:]
            self._write_existing(rpath, rmeta, rbody)
        self.index.update(meta, content)
        return meta

    def _write_existing(self, path: Path, meta: dict, body: str, *, reindex: bool = False) -> None:
        tmp = path.with_suffix("." + uuid.uuid4().hex + ".tmp")
        tmp.write_text(_dump_md(meta, body), encoding="utf-8")
        tmp.replace(path)
        if reindex:
            self.index.update(meta, body)

    def _update_active(self, note_id: str, updater) -> dict | None:
        p = self._note_path(note_id)
        if p is None or not p.exists():
            return None
        meta, body = self._load(p)
        if not meta or meta.get("invalid_at") or _is_suppressed(meta, p.stem, body):
            return None
        meta["id"] = str(meta.get("id") or p.stem)
        updater(meta, datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
        self._write_existing(p, meta, body, reindex=True)
        return meta

    def archive(self, note_id: str, *, reason: str = "") -> dict | None:
        def _apply(meta: dict, now_iso: str) -> None:
            meta["invalid_at"] = now_iso
            if str(reason or "").strip():
                meta["archive_reason"] = str(reason).strip()[:120]
        return self._update_active(note_id, _apply)

    def mark_resolved(self, note_id: str, *, reason: str = "") -> dict | None:
        def _apply(meta: dict, now_iso: str) -> None:
            meta["status"] = "resolved"
            meta["resolved_at"] = now_iso
            if str(reason or "").strip():
                meta["resolve_reason"] = str(reason).strip()[:120]
        return self._update_active(note_id, _apply)

    def search(self, query: str, *, limit: int = 5, as_of: str = "") -> list[dict]:
        raw_q = (query or "").strip()
        if not raw_q:
            return []
        limit = max(1, min(100, int(limit)))
        ranked = self.index.ranked(raw_q, limit)
        paths = (self._note_path(nid) for nid in ranked)
        terms = raw_q.casefold().split()
        seen = set()
        out = []
        # 索引只提供候选编号。手工修改、归档和遗忘后都按当前 Markdown 再判断。
        for path in chain(paths, sorted(self.notes_dir.glob("*.md"), reverse=True)):
            if path is None or path.stem in seen or not path.is_file():
                continue
            seen.add(path.stem)
            meta, body = self._load(path)
            if not meta:
                continue
            vf = str(meta.get("valid_from") or "")
            ia = str(meta.get("invalid_at") or "")
            if (as_of and vf and vf[:10] > as_of) or (ia and (not as_of or ia[:10] <= as_of)):
                continue
            title = str(meta.get("title") or path.stem)
            tags = " ".join(str(t) for t in (meta.get("tags") or []))
            hay = f"{title}\n{tags}\n{body}".casefold()
            if not any(t in hay for t in terms) or _is_suppressed(meta, path.stem, body):
                continue
            out.append({"id": path.stem, "title": title, "valid_from": vf, "body": body[:300], **_meta_flags(meta)})
            if len(out) >= min(100, limit * 2):
                break
        out.sort(key=lambda h: h["status"] == "resolved")
        return out[:limit]

    def read(self, note_id: str) -> str:
        p = self._note_path(note_id)
        if p is None:
            return f"非法的记忆编号：{note_id}"
        if not p.exists():
            return f"未找到记忆文件：{note_id}"
        meta, body = self._load(p)
        if not meta:
            return "该记忆暂时无法读取，原文件已保留。"
        nid = str(meta.get("id") or p.stem)
        if _is_suppressed(meta, nid, body):
            return "该记忆已被遗忘或禁提，不可读取。"
        raw_text = _dump_md(meta, body)[:2000]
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
                rmeta, rbody = self._load(rp)
                if not rmeta or rmeta.get("invalid_at") or _is_suppressed(rmeta, rid, rbody):
                    continue
                links.append(f"- [{rid}] {rmeta.get('title', rid)}")
                if len(links) >= 8:
                    break
        if links:
            return raw_text.rstrip() + "\n\n[关联记忆]\n" + "\n".join(links)
        return raw_text

    def _load_item(self, path: Path) -> dict | None:
        meta, body = self._load(path)
        if not meta or meta.get("invalid_at"):
            return None
        nid = str(meta.get("id") or path.stem)
        if _is_suppressed(meta, nid, body):
            return None
        return {
            "id": nid, "title": str(meta.get("title") or nid), "body": body,
            "valid_from": str(meta.get("valid_from") or ""),
            "source_msg_ids": list(meta.get("source_msg_ids") or ()), **_meta_flags(meta),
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
            meta, body = self._load(p)
            if not meta or meta.get("invalid_at"):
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

    def issues(self):
        return self.store.issues()

    async def recall(self, query, types=("fact",), limit=5, qv=None, touch=True, trace=None):
        from app_core.storage.memory_port import MemoryItem
        if "fact" not in types:
            return []
        hits = await asyncio.to_thread(self.store.search, query, limit=limit)
        return [MemoryItem(
            "fact", h["body"], ref=h["id"], source="md_memory", confidence=h.get("confidence", 1.0),
            payload={"title": h["title"], "kind": h.get("kind", ""), "status": h.get("status", "active"),
                     "sensitive": bool(h.get("sensitive", False))},
        ) for h in hits]

    async def remember(self, item):
        if item.type != "fact" or not item.text.strip():
            raise ValueError("MarkdownPort requires a fact")
        meta = await asyncio.to_thread(
            self.store.save, item.payload.get("title", item.text[:30]), item.text,
            supersedes=item.supersedes or "", source_msg_ids=item.payload.get("source_msg_ids", ()),
            kind=item.payload.get("kind", ""), status=item.payload.get("status", "active"),
            sensitive=item.payload.get("sensitive", False), confidence=item.confidence,
        )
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
    ctx.persistent(TextState(ctx.data_dir, ("notes/*.md",), sanitize, store.rebuild, on_invalid=store.skip_invalid))
    ctx.provide("memory", MarkdownPort(store, ctx.core))
    register_handlers(ctx, store)
