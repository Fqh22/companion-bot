#!/usr/bin/env python3
"""将旧版 kb_ext 笔记（LEARN/notes/*.md）幂等无损迁入 md_memory 并重建 FTS5 索引。

特点：
- 默认 --dry-run 预览，不写入任何文件；传入 --apply 执行迁移；
- 绝不删除或修改原 LEARN/notes 目录（保留只读原件，便于随时回退）；
- 自动跳过空正文与已被 /forget 遗忘或禁提的笔记；
- 与 migrate-memory-v2.py 解耦，避免误将旧 livingmemory.db 的 legacy 条目导回。

用法：
  python ops/migrate-kb-notes.py                        # 预览将要迁移的笔记
  python ops/migrate-kb-notes.py --apply                # 执行迁移（跳过已存在条目）
  python ops/migrate-kb-notes.py --apply --force        # 覆盖同名目标文件
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import logging
import re
import sys
from datetime import datetime
from pathlib import Path

import yaml

HERE = Path(__file__).resolve().parent
CODE = HERE.parent / "nonebot"
if not (CODE / "app_core").is_dir():
    CODE = HERE.parent
sys.path.insert(0, str(CODE))

logging.basicConfig(level=logging.INFO, format="%(message)s")
log = logging.getLogger("migrate-kb-notes")

_ASCII_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,60}$")


def _parse_kb_md(path: Path) -> tuple[dict, str]:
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


def _make_note_id(stem: str) -> str:
    raw = str(stem or "").strip()
    if _ASCII_ID_RE.fullmatch(raw):
        return f"kb-{raw}"
    digest = hashlib.sha1(raw.encode("utf-8")).hexdigest()
    ascii_part = re.sub(r"[^A-Za-z0-9_-]+", "-", raw).strip("-")
    if ascii_part:
        return f"kb-{ascii_part[:40]}-{digest[:6]}"
    return f"kb-{digest[:10]}"


def _fmt_valid_from(raw_ts, path: Path) -> str:
    if isinstance(raw_ts, datetime):
        return raw_ts.strftime("%Y-%m-%d %H:%M:%S")
    s = str(raw_ts or "").strip()
    if s:
        normalized = s.replace("T", " ")[:19]
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}( \d{2}:\d{2}(:\d{2})?)?", normalized):
            if len(normalized) == 10:
                return normalized + " 00:00:00"
            if len(normalized) == 16:
                return normalized + ":00"
            return normalized
    try:
        return datetime.fromtimestamp(path.stat().st_mtime).strftime("%Y-%m-%d %H:%M:%S")
    except OSError:
        return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _rebuild_md_index(md_root: Path) -> int:
    mod_path = CODE / "extensions" / "md_memory" / "__init__.py"
    spec = importlib.util.spec_from_file_location("_migrate_kb_md_memory", mod_path)
    if spec is None or spec.loader is None:
        return 0
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    store = mod._Store(md_root)
    return int(store.rebuild())


def run_kb_migration(
    *,
    data_dir: Path,
    qdata_dir: Path,
    notes_dir: Path | None = None,
    apply: bool = False,
    force: bool = False,
) -> dict[str, int]:
    from app_core import forget_policy

    src_dir = Path(notes_dir) if notes_dir is not None else Path(qdata_dir) / "workspace" / "learn" / "notes"
    md_root = Path(data_dir) / "extensions" / "md_memory"
    dst_dir = md_root / "notes"
    chat_db = Path(data_dir) / "chat.db"

    stats = {"found": 0, "written": 0, "skipped": 0, "suppressed": 0, "indexed": 0}
    mode = "APPLY" if apply else "DRY-RUN"
    log.info("=== kb_ext 笔记迁入 md_memory（%s）===", mode)
    if not src_dir.is_dir():
        log.info("[kb_notes] 未找到源目录：%s", src_dir)
        return stats

    forget_policy.invalidate_cache()
    for p in sorted(src_dir.glob("*.md")):
        meta, body = _parse_kb_md(p)
        if not body:
            continue
        title = str(meta.get("title") or p.stem).strip()[:80]
        if forget_policy.is_suppressed(text=f"{title}\n{body}".strip(), db_path=chat_db):
            stats["suppressed"] += 1
            log.info("[kb_notes] 跳过已遗忘/禁提笔记：%s", p.name)
            continue

        stats["found"] += 1
        nid = _make_note_id(p.stem)
        target = dst_dir / f"{nid}.md"
        if target.exists() and not force:
            stats["skipped"] += 1
            log.info("[kb_notes] 跳过已存在目标：%s -> %s", p.name, target.name)
            continue

        tags = ["note"]
        raw_tag = str(meta.get("tag") or "").strip()
        if raw_tag and raw_tag not in tags:
            tags.append(raw_tag)
        if isinstance(meta.get("tags"), list):
            for t in meta["tags"]:
                ts = str(t).strip()
                if ts and ts not in tags:
                    tags.append(ts)

        front = {
            "id": nid,
            "title": title,
            "tags": tags,
            "valid_from": _fmt_valid_from(meta.get("updated_at"), p),
            "invalid_at": "",
            "supersedes": "",
            "source_msg_ids": [],
        }
        if apply:
            dst_dir.mkdir(parents=True, exist_ok=True)
            target.write_text(_dump_md(front, body), encoding="utf-8")
            stats["written"] += 1
            log.info("[kb_notes] 已迁移：%s -> %s（%s）", p.name, target.name, title)
        else:
            log.info("[kb_notes][dry-run] 将迁移：%s -> %s（%s）", p.name, target.name, title)

    if apply and (stats["written"] > 0 or (dst_dir.exists() and any(dst_dir.glob("*.md")))):
        stats["indexed"] = _rebuild_md_index(md_root)
        log.info(
            "[kb_notes] 发现 %d，新写入 %d，跳过已有 %d，遗忘跳过 %d，索引重建 %d 份",
            stats["found"], stats["written"], stats["skipped"], stats["suppressed"], stats["indexed"],
        )
    else:
        will_write = stats["found"] - stats["skipped"]
        log.info(
            "[kb_notes][dry-run] 发现 %d，将写入 %d，跳过已有 %d，遗忘跳过 %d",
            stats["found"], will_write, stats["skipped"], stats["suppressed"],
        )
    if not apply:
        log.info("提示：以上仅为预览；确认无误后加 --apply 执行实际写入（原目录保持只读不动）。")
    return stats


def main(argv: list[str] | None = None) -> int:
    from app_core import paths

    parser = argparse.ArgumentParser(description="将 LEARN/notes 笔记幂等无损迁入 md_memory 并重建 FTS5 索引")
    parser.add_argument("--apply", action="store_true", help="执行实际写入（默认仅 --dry-run 预览）")
    parser.add_argument("--dry-run", action="store_true", help="仅预览不写入（默认行为）")
    parser.add_argument("--force", action="store_true", help="覆盖已存在的同名迁移笔记")
    parser.add_argument("--notes-dir", type=Path, default=None, help="源笔记目录（默认 qdata/workspace/learn/notes）")
    parser.add_argument("--data-dir", type=Path, default=paths.DATA, help="nonebot/data 目录路径")
    parser.add_argument("--qdata-dir", type=Path, default=paths.QDATA, help="qqbot-data 目录路径")
    args = parser.parse_args(argv)

    run_kb_migration(
        data_dir=args.data_dir,
        qdata_dir=args.qdata_dir,
        notes_dir=args.notes_dir,
        apply=bool(args.apply and not args.dry_run),
        force=bool(args.force),
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
