#!/usr/bin/env python3
"""将旧版 profile.json 与 livingmemory.db 幂等迁移至微内核记忆扩展（core_memory / md_memory）并重建 L0 FTS5。

默认以 --dry-run 预览，不写入任何文件；传入 --apply 执行迁移。
用法：
  python ops/migrate-memory-v2.py                          # 预览将要迁移的条目
  python ops/migrate-memory-v2.py --apply                  # 执行迁移（跳过已存在条目）
  python ops/migrate-memory-v2.py --apply --force          # 覆盖已有 core_memory 块与同名 legacy 笔记
  python ops/migrate-memory-v2.py --apply --min-importance 0.3
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import logging
import re
import sqlite3
import sys
import time
from datetime import datetime
from pathlib import Path

import yaml

HERE = Path(__file__).resolve().parent
CODE = HERE.parent / "nonebot"
if not (CODE / "app_core").is_dir():
    CODE = HERE.parent
sys.path.insert(0, str(CODE))

logging.basicConfig(level=logging.INFO, format="%(message)s")
log = logging.getLogger("migrate-memory-v2")

STYLE_FIELDS = ("明确讨厌",)
USER_FIELDS = ("家庭", "审美与偏好")
FOCUS_FIELDS = ("当前项目", "职业与求职", "技术与项目", "作息与身体")
DEFAULT_BLOCK_MAX = 400


def _safe_id(raw: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_-]+", "-", str(raw or "").strip()).strip("-")
    return cleaned[:48] or "item"


def _fmt_iso(val) -> str:
    if isinstance(val, (int, float)) and val > 0:
        return datetime.fromtimestamp(float(val)).strftime("%Y-%m-%d %H:%M:%S")
    s = str(val or "").strip()
    if s:
        return s[:19].replace("T", " ")
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _dump_md(meta: dict, body: str) -> str:
    front = yaml.safe_dump(meta, allow_unicode=True, sort_keys=False).strip()
    return f"---\n{front}\n---\n\n{body.strip()}\n"


def _load_profile_fields(profile_path: Path) -> dict[str, str]:
    if not profile_path.exists():
        return {}
    try:
        raw = json.loads(profile_path.read_text(encoding="utf-8"))
    except Exception:
        return {}
    fields = raw.get("fields") if isinstance(raw, dict) else None
    if not isinstance(fields, dict):
        fields = raw if isinstance(raw, dict) else {}
    out: dict[str, str] = {}
    for k, v in fields.items():
        text = v.get("text") or v.get("value") or "" if isinstance(v, dict) else v
        text = str(text or "").strip()
        if text:
            out[str(k)] = text
    return out


def _build_core_blocks(fields: dict[str, str], max_chars: int = DEFAULT_BLOCK_MAX) -> tuple[dict[str, str], list[tuple[str, int, str]]]:
    buckets: dict[str, list[str]] = {"user": [], "focus": [], "style": []}
    for k, v in fields.items():
        line = f"- {k}：{v}"
        if k in STYLE_FIELDS:
            buckets["style"].append(line)
        elif k in FOCUS_FIELDS:
            buckets["focus"].append(line)
        elif k in USER_FIELDS:
            buckets["user"].append(line)
        else:
            buckets["user"].append(line)
    out: dict[str, str] = {}
    truncated: list[tuple[str, int, str]] = []
    for blk, lines in buckets.items():
        if not lines:
            continue
        full = "\n".join(lines).strip()
        if len(full) > max_chars:
            truncated.append((blk, len(full), full[max_chars:max_chars + 60]))
            out[blk] = full[:max_chars].strip()
        else:
            out[blk] = full
    return out, truncated


def migrate_profile(profile_path: Path, core_dir: Path, *, apply: bool, force: bool,
                    max_chars: int = DEFAULT_BLOCK_MAX) -> dict[str, int]:
    stats = {"blocks_found": 0, "blocks_written": 0, "blocks_skipped": 0, "blocks_truncated": 0}
    fields = _load_profile_fields(profile_path)
    if not fields:
        log.info("[profile] 未找到可迁移画像：%s", profile_path)
        return stats
    blocks, truncated = _build_core_blocks(fields, max_chars=max_chars)
    stats["blocks_found"] = len(blocks)
    stats["blocks_truncated"] = len(truncated)
    for blk, orig_len, dropped_preview in truncated:
        log.warning(
            "[profile] WARNING 块 %s 超长（%d/%d 字），截断丢弃片段：%s",
            blk, orig_len, max_chars, dropped_preview.replace("\n", " "),
        )
    for blk, content in blocks.items():
        target = core_dir / f"{blk}.md"
        exists = target.exists() and bool(target.read_text(encoding="utf-8").strip())
        if exists and not force:
            stats["blocks_skipped"] += 1
            log.info("[profile] 跳过已有块 %s（如需覆盖请加 --force）", target.name)
            continue
        if apply:
            core_dir.mkdir(parents=True, exist_ok=True)
            if exists:
                snap_dir = core_dir / "snapshots"
                snap_dir.mkdir(parents=True, exist_ok=True)
                snap = snap_dir / f"{blk}-pre-migrate-{int(time.time())}.md"
                snap.write_text(target.read_text(encoding="utf-8"), encoding="utf-8")
            target.write_text(content + "\n", encoding="utf-8")
            stats["blocks_written"] += 1
            log.info("[profile] 已写入 %s（%d 字）", target, len(content))
        else:
            log.info("[profile][dry-run] 将写入 %s（%d 字）", target, len(content))
    return stats


def _rebuild_md_index(md_root: Path) -> int:
    mod_path = CODE / "extensions" / "md_memory" / "__init__.py"
    spec = importlib.util.spec_from_file_location("_migrate_md_memory", mod_path)
    if spec is None or spec.loader is None:
        return 0
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    store = mod._Store(md_root)
    return int(store.rebuild())


def migrate_livingmemory(mem_db: Path, md_root: Path, *, min_importance: float,
                         apply: bool, force: bool) -> dict[str, int]:
    stats = {"docs_found": 0, "docs_written": 0, "docs_skipped": 0, "indexed": 0}
    if not mem_db.exists():
        log.info("[livingmemory] 未找到旧记忆库：%s", mem_db)
        return stats
    with sqlite3.connect(mem_db, timeout=10) as conn:
        has_docs = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='documents'"
        ).fetchone()
        if not has_docs:
            log.info("[livingmemory] 库中无 documents 表：%s", mem_db)
            return stats
        rows = conn.execute(
            "SELECT id, doc_id, text, metadata, created_at FROM documents ORDER BY id ASC"
        ).fetchall()

    notes_dir = md_root / "notes"
    for row_id, doc_id, text, raw_meta, created_at in rows:
        body = str(text or "").strip()
        if not body:
            continue
        try:
            meta = json.loads(raw_meta) if raw_meta else {}
        except Exception:
            meta = {}
        if not isinstance(meta, dict):
            meta = {}
        status = str(meta.get("status") or "active").strip().lower()
        if status != "active":
            continue
        try:
            importance = float(meta.get("importance", 0.5))
        except (TypeError, ValueError):
            importance = 0.5
        if importance < min_importance:
            continue

        stats["docs_found"] += 1
        key = _safe_id(str(doc_id or f"row-{row_id}"))
        nid = f"legacy-{key}"
        target = notes_dir / f"{nid}.md"
        if target.exists() and not force:
            stats["docs_skipped"] += 1
            continue

        first_line = body.splitlines()[0].strip()
        title = str(meta.get("title") or first_line[:36] or nid).strip()[:80]
        mtype = str(meta.get("type") or meta.get("memory_type") or "fact").strip().lower()
        if mtype not in ("fact", "insight"):
            mtype = "fact"
        tags = ["migrated", mtype]
        for tag_key in ("category", "type", "topic"):
            tv = str(meta.get(tag_key) or "").strip()
            if tv and tv not in tags:
                tags.append(tv)
        if isinstance(meta.get("tags"), list):
            for t in meta["tags"]:
                ts = str(t).strip()
                if ts and ts not in tags:
                    tags.append(ts)
        raw_sids = meta.get("source_msg_ids") or ()
        source_msg_ids = (
            [int(x) for x in raw_sids if str(x).isdigit() and int(x) > 0]
            if isinstance(raw_sids, (list, tuple)) else []
        )

        front = {
            "id": nid,
            "title": title,
            "tags": tags,
            "memory_type": mtype,
            "valid_from": _fmt_iso(meta.get("create_time") or created_at),
            "invalid_at": "",
            "supersedes": "",
            "legacy_doc_id": str(doc_id or row_id),
            "source_msg_ids": source_msg_ids,
            "importance": round(importance, 3),
        }
        if apply:
            notes_dir.mkdir(parents=True, exist_ok=True)
            target.write_text(_dump_md(front, body), encoding="utf-8")
            stats["docs_written"] += 1

    if apply:
        if stats["docs_written"] > 0 or (notes_dir.exists() and any(notes_dir.glob("*.md"))):
            stats["indexed"] = _rebuild_md_index(md_root)
        log.info(
            "[livingmemory] 活跃条目 %d，新写入 %d，跳过已有 %d，md_memory 索引重建 %d 份",
            stats["docs_found"], stats["docs_written"], stats["docs_skipped"], stats["indexed"],
        )
    else:
        will_write = stats["docs_found"] - stats["docs_skipped"]
        log.info(
            "[livingmemory][dry-run] 活跃条目 %d，将写入 %d，跳过已有 %d",
            stats["docs_found"], will_write, stats["docs_skipped"],
        )
    return stats


def rebuild_l0_fts(chat_db: Path, *, apply: bool) -> int:
    if not chat_db.exists():
        log.info("[L0 FTS5] 未找到 chat.db：%s", chat_db)
        return 0
    if not apply:
        with sqlite3.connect(chat_db, timeout=10) as conn:
            row = conn.execute(
                "SELECT COUNT(*) FROM messages WHERE role IN ('user', 'assistant')"
            ).fetchone()
            cnt = int((row or [0])[0] or 0)
        log.info("[L0 FTS5][dry-run] 将为 %s 中的 %d 条原话重建 messages_fts", chat_db, cnt)
        return cnt
    from app_core import history_fts
    indexed = history_fts.rebuild_sync(chat_db)
    log.info("[L0 FTS5] 已重建 %s 的 messages_fts 索引（%d 条原话）", chat_db, indexed)
    return indexed


def run_migration(*, data_dir: Path, qdata_dir: Path, min_importance: float = 0.0,
                  apply: bool = False, force: bool = False, skip_fts: bool = False,
                  max_block_chars: int = DEFAULT_BLOCK_MAX) -> dict:
    profile_path = qdata_dir / "workspace" / "learn" / "profile.json"
    mem_db = qdata_dir / "livingmemory.db"
    chat_db = data_dir / "chat.db"
    core_dir = data_dir / "extensions" / "core_memory"
    md_root = data_dir / "extensions" / "md_memory"

    mode = "APPLY" if apply else "DRY-RUN"
    log.info("=== 记忆迁移 v2（%s）===", mode)
    p_stats = migrate_profile(profile_path, core_dir, apply=apply, force=force, max_chars=max_block_chars)
    m_stats = migrate_livingmemory(mem_db, md_root, min_importance=min_importance, apply=apply, force=force)
    fts_count = 0 if skip_fts else rebuild_l0_fts(chat_db, apply=apply)
    if not apply:
        log.info("提示：以上仅为预览；确认无误后加 --apply 执行实际写入。")
    return {"profile": p_stats, "livingmemory": m_stats, "l0_fts": fts_count}


def main(argv: list[str] | None = None) -> int:
    from app_core import paths

    parser = argparse.ArgumentParser(description="将旧版画像与 livingmemory 迁移至微内核记忆扩展并重建 L0 FTS5")
    parser.add_argument("--apply", action="store_true", help="执行实际写入（默认仅 --dry-run 预览）")
    parser.add_argument("--dry-run", action="store_true", help="仅预览不写入（默认行为）")
    parser.add_argument("--force", action="store_true", help="覆盖已存在的 core_memory 块与同名 legacy 笔记")
    parser.add_argument("--min-importance", type=float, default=0.0, help="仅迁移 importance >= 该阈值的活跃记忆")
    parser.add_argument("--skip-fts", action="store_true", help="跳过 chat.db L0 FTS5 索引重建")
    parser.add_argument("--max-block-chars", type=int, default=DEFAULT_BLOCK_MAX, help="core_memory 单块字数上限（默认 400）")
    parser.add_argument("--data-dir", type=Path, default=paths.DATA, help="nonebot/data 目录路径")
    parser.add_argument("--qdata-dir", type=Path, default=paths.QDATA, help="qqbot-data 目录路径")
    args = parser.parse_args(argv)

    run_migration(
        data_dir=args.data_dir,
        qdata_dir=args.qdata_dir,
        min_importance=args.min_importance,
        apply=bool(args.apply and not args.dry_run),
        force=bool(args.force),
        skip_fts=bool(args.skip_fts),
        max_block_chars=max(100, int(args.max_block_chars)),
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
