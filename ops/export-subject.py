#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""导出实例级私人快照。只读源文件和数据库，校验时不访问源数据。

导出人格、核心记忆、长期笔记、遗忘清单和可用的旧版资料。
不含聊天流水、部署配置和密钥。禁提仍保留底层资料，删除按来源和文本过滤。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

BASE = Path(__file__).resolve().parents[1]
CODE = BASE / "nonebot" if (BASE / "nonebot" / "app_core").is_dir() else BASE
DEFAULT_ROOT = BASE if CODE != BASE else Path("/opt")
sys.path.insert(0, str(CODE))

FORMAT_VERSION = 1
MEMORY_TABLES = ("documents", "memory_atoms")
REQUIRED_PARTS = ("README.md", "persona.json", "memory.jsonl", "profile.json",
                  "relations.md", "corrections.md", "followups.json", "forgotten.json")

README = """# companion 主体快照 · format_version {version}

这是整个实例的私人资料，包含旧版数据和禁提词。请限制访问，不要提交 Git 或对外分享。
改人格请改运行时的 `data/persona.json`，本目录是**单向快照**，不回写。

| 文件 | 内容 |
|---|---|
| `persona.json` | 人格本体：`system_prompt` + `begin_dialogs`，其余键原样保留 |
| `memory.jsonl` | 记忆：`documents` / `memory_atoms` 两张表，每行带 `_table` |
| `profile.json` | 画像字段与置信度 |
| `relations.md` | 关系小抄（长期关系状态） |
| `corrections.md` | 他纠正过的事 |
| `followups.json` | 还没跟进的话头；`source_ts` 是「他什么时候说的」，与入库时间分开 |
| `extensions.json` | 存在时包含核心记忆和 Markdown 笔记，含归档 |
| `forgotten.json` | 遗忘记录，迁移时先与最新记录合并 |
| `manifest.json` | 每份文件的 sha256 / 字节数 / 条目数，源状态与导出错误 |

**没导出的**：`keys.json` / `config.yaml`（凭证与部署配置）、聊天历史（体量与隐私）。

校验：`python ops/export-subject.py --verify <本目录>`
旧版记忆表可能为空。恢复服务请另用完整备份，并保留最新的遗忘清单。
"""


def _clean(v):
    """SQLite 值转 JSON：blob（向量）不导出，长得像 JSON 的字符串还原成对象。"""
    if isinstance(v, (bytes, bytearray)):
        return None
    if isinstance(v, str):
        s = v.strip()
        if s[:1] in "[{" and s[-1:] in "]}":
            try:
                return json.loads(s)
            except Exception:  # noqa: BLE001
                return v
    return v


def _dumps(obj) -> bytes:
    """稳定序列化：排序键 + 缩进 + 中文不转义 + LF，保证 diff 可读。"""
    return (json.dumps(obj, ensure_ascii=False, sort_keys=True, indent=1) + "\n").encode("utf-8")


def _line(obj) -> bytes:
    return (json.dumps(obj, ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8")


def default_sources() -> dict[str, Path]:
    """生产路径；测试时用 `collect()` 注入临时目录。"""
    root = Path(os.environ.get("QQBOT_ROOT") or DEFAULT_ROOT)
    data = root / "nonebot" / "data"
    qdata = root / "qqbot-data"
    learn = qdata / "workspace" / "learn"
    return {
        "extensions": data / "extensions",
        "ledger": qdata / "forgotten.jsonl",
        "persona": data / "persona.json",
        "mem_db": qdata / "livingmemory.db",
        "chat_db": data / "chat.db",
        "profile": learn / "profile.json",
        "relations": data / "relation.md",
        "corrections": learn / "corrections.md",
    }


def _read_table(path: Path, table: str) -> tuple[list[dict], str]:
    """返回 (rows, state)。state: ok / empty / missing / missing_table。

    读失败**抛错**，不折叠成空列表——否则损坏的库和空库在清单里长得一样。
    """
    if not path.exists():
        return [], "missing"
    try:
        c = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
        try:
            cur = c.execute("select * from %s" % table)
            cols = [d[0] for d in cur.description]
            rows = [dict(zip(cols, [_clean(v) for v in row]))
                    for row in cur.fetchall()]
        finally:
            c.close()
    except sqlite3.OperationalError as e:
        if "no such table" in str(e).lower():
            return [], "missing_table"
        raise RuntimeError(f"{path.name}.{table} 读取失败：{e}") from e
    except sqlite3.Error as e:
        raise RuntimeError(f"{path.name}.{table} 读取失败：{e}") from e
    return rows, ("empty" if not rows else "ok")


def _read_json(path: Path) -> tuple[object, str]:
    """返回 (value, state)。文件在但 JSON 坏了 → 抛错，不当成 missing。"""
    if not path.exists():
        return None, "missing"
    try:
        return json.loads(path.read_text(encoding="utf-8")), "ok"
    except Exception as e:  # noqa: BLE001
        raise RuntimeError(f"{path.name} 不是合法 JSON：{e}") from e


def _read_text(path: Path) -> tuple[bytes, str]:
    if not path.exists():
        return f"# missing: {path.name}\n".encode("utf-8"), "missing"
    try:
        return path.read_bytes(), "ok"
    except Exception as e:  # noqa: BLE001
        raise RuntimeError(f"{path.name} 读取失败：{e}") from e


def _combine(states: list[str]) -> str:
    """一个源由多张表组成时的总状态：failed > ok > empty > missing。"""
    if "failed" in states:
        return "failed"
    if "ok" in states:
        return "ok"
    if "empty" in states:
        return "empty"
    return "missing"


def _ledger(sources, records):
    """合并 DB 和恢复时保留的独立清单。损坏时不导出未过滤的资料。"""
    merged = {}
    rows = list(records)
    path = sources.get("ledger")
    if path and path.exists():
        rows.extend(json.loads(line) for line in path.read_text("utf-8").splitlines() if line.strip())
    for row in rows:
        if not isinstance(row, dict) or not row.get("id") or row.get("tier") not in ("mute", "raw", "derived"):
            raise ValueError("invalid ledger entry")
        hashes = row.get("hashes", row.get("term_hash")) or []
        ids = row.get("msg_ids") or []
        if isinstance(hashes, str):
            hashes = [hashes]
        if not isinstance(hashes, list) or not isinstance(ids, list):
            raise ValueError("invalid ledger sources")
        entry = dict(id=str(row["id"]), tier=row["tier"], doc_id=str(row.get("doc_id") or ""),
                     hashes=[str(x) for x in hashes], msg_ids=[int(x) for x in ids],
                     created_at=float(row.get("created_at") or 0),
                     mute_term=str(row.get("mute_term") or "") if row["tier"] == "mute" else "")
        if entry["id"] in merged and merged[entry["id"]] != entry:
            raise ValueError("conflicting ledger entries")
        merged[entry["id"]] = entry
    return list(merged.values())


def _snapshot_text(name, path, suppressed):
    raw = path.read_text(encoding="utf-8-sig")
    if name == "core_memory":
        return "".join(line for line in raw.splitlines(keepends=True) if not suppressed(text=line))
    from extensions.md_memory import _decode
    meta, body = _decode(path, raw)
    if suppressed(doc_id=str(meta.get("legacy_doc_id") or meta["id"]), msg_ids=meta.get("source_msg_ids"),
                  text=f"{meta.get('title', '')}\n{body}".strip()):
        return ""
    return raw


def collect(sources: dict[str, Path], now: float | None = None) -> tuple[dict[str, bytes], dict]:
    """纯读，返回 `(parts, report)`；路径全部可注入，便于往返测试。

    report: {"counts": {...}, "sources": {...}, "errors": [...]}
    """
    stamp = datetime.fromtimestamp(now or datetime.now().timestamp()).isoformat(timespec="seconds")
    parts: dict[str, bytes] = {}
    counts: dict[str, int] = {}
    source_state: dict[str, str] = {}
    errors: list[str] = []

    from functools import partial
    from app_core.storage.forget_match import matches_records
    try:
        forgotten, st_fg = _read_table(sources["chat_db"], "forgotten_records")
        forgotten = _ledger(sources, forgotten)
    except (ValueError, OSError, TypeError, OverflowError, RuntimeError) as exc:
        return {}, {"counts": {}, "sources": {"chat_db": "failed"},
                    "errors": [f"遗忘记录不可读，停止导出（{type(exc).__name__}）"]}
    suppressed = partial(matches_records, forgotten, purge_only=True)
    try:
        follows, st = _read_table(sources["chat_db"], "followups")
        source_state["chat_db"] = _combine([st, st_fg])
        follows = [row for row in follows if not suppressed(
            text=json.dumps(row, ensure_ascii=False), msg_ids=[row.get("source_msg_id")])]
    except RuntimeError as exc:
        follows = []
        source_state["chat_db"] = "failed"
        errors.append(str(exc))
    counts["followups"] = len(follows)
    counts["forgotten"] = len(forgotten)
    parts["followups.json"] = _dumps(follows)
    parts["forgotten.json"] = _dumps([{**r, "term_hash": r["hashes"]} for r in forgotten])

    try:
        persona, st = _read_json(sources["persona"])
        source_state["persona"] = st
        parts["persona.json"] = _dumps(persona if st != "missing" else {"missing": True})
    except Exception as e:  # noqa: BLE001
        source_state["persona"] = "failed"
        errors.append(str(e))
        parts["persona.json"] = _dumps({"error": str(e)})

    mem_lines: list[bytes] = []
    mem_states: list[str] = []
    removed = set()
    for table in MEMORY_TABLES:
        try:
            rows, st = _read_table(sources["mem_db"], table)
        except Exception as e:  # noqa: BLE001
            source_state["mem_db"] = "failed"
            errors.append(str(e))
            rows, st = [], "failed"
        mem_states.append(st)
        counts[table] = 0
        for r in rows:
            if table == "documents":
                meta = r.get("metadata") if isinstance(r.get("metadata"), dict) else {}
                if suppressed(doc_id=str(r.get("doc_id") or ""), text=str(r.get("text") or ""),
                              msg_ids=meta.get("source_msg_ids") if isinstance(meta.get("source_msg_ids"), list) else ()):
                    removed.add(r.get("id"))
                    continue
            elif r.get("parent_memory_id") in removed or suppressed(text=str(r.get("content") or "")):
                continue
            counts[table] += 1
            mem_lines.append(_line({**r, "_table": table}))
    if source_state.get("mem_db") != "failed":
        source_state["mem_db"] = _combine(mem_states)
    parts["memory.jsonl"] = b"".join(mem_lines)

    try:
        profile, st = _read_json(sources["profile"])
        source_state["profile"] = st
        if isinstance(profile, dict):
            profile = {k: v for k, v in profile.items() if not suppressed(text=json.dumps(v, ensure_ascii=False))}
        parts["profile.json"] = _dumps(profile if st != "missing" else {"missing": True})
    except Exception as e:  # noqa: BLE001
        source_state["profile"] = "failed"
        errors.append(str(e))
        parts["profile.json"] = _dumps({"error": str(e)})

    for key, name in (("relations", "relations.md"), ("corrections", "corrections.md")):
        try:
            blob, st = _read_text(sources[key])
            blob = b"".join(line for line in blob.splitlines(keepends=True)
                            if not suppressed(text=line.decode("utf-8")))
            source_state[key] = st
        except Exception as e:  # noqa: BLE001
            source_state[key] = "failed"
            errors.append(str(e))
            blob = f"# error: {sources[key].name}\n".encode("utf-8")
        parts[name] = blob

    ext_root = sources.get("extensions")
    if ext_root is not None and ext_root.is_dir():
        snapshots = {}
        for name, patterns in {"core_memory": ("*.md", "snapshots/*.md"),
                               "md_memory": ("notes/*.md",)}.items():
            root = ext_root / name
            if not root.is_dir():
                continue
            try:
                if root.resolve() != ext_root.parent.resolve() / "extensions" / name:
                    raise ValueError("linked extension root")
                files = {}
                for pattern in patterns:
                    for path in sorted(root.glob(pattern)):
                        if path.resolve() != root.resolve() / path.relative_to(root) or path.is_symlink():
                            raise ValueError("linked state")
                        raw = _snapshot_text(name, path, suppressed)
                        if raw:
                            files[path.relative_to(root).as_posix()] = raw
                snapshots[name] = {"version": 1, "files": files}
                source_state[name] = "ok"
            except (OSError, ValueError, ImportError) as exc:
                source_state[name] = "failed"
                errors.append(f"{name}: {type(exc).__name__}")
        if snapshots:
            parts["extensions.json"] = _dumps(snapshots)
            for name, data in snapshots.items():
                counts[name] = len(data["files"])
    parts["README.md"] = README.format(version=FORMAT_VERSION).encode("utf-8")

    manifest = {
        "format_version": FORMAT_VERSION,
        "exported_at": stamp,
        "counts": counts,
        "sources": source_state,
        "errors": errors,
        "parts": {
            name: {"sha256": hashlib.sha256(blob).hexdigest(), "bytes": len(blob)}
            for name, blob in sorted(parts.items())
        },
    }
    parts["manifest.json"] = _dumps(manifest)
    return parts, {"counts": counts, "sources": source_state, "errors": errors}


def _validate_part(name, data, counts, sources):
    if name == "memory.jsonl":
        lengths = dict.fromkeys(MEMORY_TABLES, 0)
        for line in data.splitlines():
            row = json.loads(line)
            table = row.get("_table") if isinstance(row, dict) else None
            if table not in lengths or (table == "documents" and not row.get("doc_id")):
                raise ValueError
            lengths[table] += 1
        if any(counts.get(key) != n for key, n in lengths.items()):
            raise ValueError
    elif name.endswith(".json"):
        parsed = json.loads(data)
        if name in ("followups.json", "forgotten.json"):
            if not isinstance(parsed, list) or len(parsed) != counts.get(Path(name).stem):
                raise ValueError
            if name == "forgotten.json":
                if len(_ledger({}, parsed)) != len(parsed):
                    raise ValueError
        elif name == "extensions.json":
            if not isinstance(parsed, dict) or set(parsed) != {n for n in ("core_memory", "md_memory")
                                                               if sources.get(n) == "ok"}:
                raise ValueError
            for ext, state in parsed.items():
                files = state["files"]
                if state["version"] != 1 or not isinstance(files, dict) or len(files) != counts.get(ext, len(files)):
                    raise ValueError
                for path, body in files.items():
                    allowed = r"(?:snapshots/)?[^/\\:]+\.md" if ext == "core_memory" else r"notes/[^/\\:]+\.md"
                    if not re.fullmatch(allowed, path) or not isinstance(body, str):
                        raise ValueError
        elif name == "persona.json" and not isinstance(parsed, dict):
            raise ValueError


def verify(directory: Path) -> tuple[bool, list[str]]:
    """只读取约定分片，拒绝链接、未知路径、缺件、损坏内容和计数不符。"""
    errors: list[str] = []
    mf = directory / "manifest.json"
    if directory.is_symlink() or mf.is_symlink() or not mf.is_file():
        return False, ["缺 manifest.json 或为链接"]
    try:
        manifest = json.loads(mf.read_text(encoding="utf-8"))
        if not isinstance(manifest, dict) or manifest.get("format_version") != FORMAT_VERSION:
            return False, ["清单格式或版本错误"]
        sources, parts, counts = (manifest.get(key) for key in ("sources", "parts", "counts"))
        if not all(isinstance(x, dict) for x in (parts, sources, counts)):
            return False, ["清单结构错误"]
        if manifest.get("errors") != [] or "failed" in sources.values():
            errors.append("导出时源读取失败")
        if any(type(n) is not int or n < 0 for n in counts.values()):
            errors.append("清单计数无效")
        required = set(REQUIRED_PARTS)
        if any(sources.get(n) == "ok" for n in ("core_memory", "md_memory")):
            required.add("extensions.json")
        if set(parts) != required:
            errors.append("分片清单有遗漏或未知文件")
        for name in sorted(required):
            meta = parts.get(name)
            path = directory / name
            if not isinstance(meta, dict) or path.is_symlink() or not path.is_file():
                errors.append(f"缺分片、元数据异常或链接：{name}")
                continue
            try:
                blob = path.read_bytes()
                if len(blob) != meta.get("bytes") or hashlib.sha256(blob).hexdigest() != meta.get("sha256"):
                    errors.append(f"{name} 字节数或 sha256 不符")
                    continue
                _validate_part(name, blob.decode("utf-8"), counts, sources)
            except (OSError, ValueError, TypeError, KeyError, OverflowError, RecursionError):
                errors.append(f"{name} 数据结构或计数不符")
    except (OSError, ValueError, TypeError, RecursionError):
        errors.append("manifest.json 不可解析")
    return not errors, errors


def main() -> int:
    ap = argparse.ArgumentParser(description="导出 / 校验 companion 主体快照")
    ap.add_argument("--out", type=Path,
                    default=default_sources()["ledger"].parent / "workspace" / "subject",
                    help="输出根目录；脚本在其下建 subject-YYYYmmdd-HHMMSS/")
    ap.add_argument("--verify", type=Path, help="校验一个已导出的目录，不写任何文件")
    args = ap.parse_args()

    if args.verify is not None:
        ok, errors = verify(args.verify)
        for e in errors:
            print("FAIL " + e)
        print("=== 校验通过：manifest 与所有分片一致 ===" if ok
              else f"=== 校验失败：{len(errors)} 项 ===")
        return 0 if ok else 1

    parts, report = collect(default_sources())
    if report["errors"] or not parts:
        print("=== 导出失败，资料或遗忘记录读取异常，未生成快照 ===")
        return 1
    if all(state in ("missing", "empty") for state in report["sources"].values()) and not any(report["counts"].values()):
        print("=== 未找到可导出的资料，请检查 QQBOT_ROOT ===")
        return 1
    target = args.out / ("subject-" + datetime.now().strftime("%Y%m%d-%H%M%S-%f"))
    try:
        if any(p.is_symlink() for p in (args.out, *args.out.parents)):
            raise ValueError("linked output")
        target.mkdir(mode=0o700, parents=True, exist_ok=False)
        for name, blob in parts.items():
            with (target / name).open("xb") as out:
                out.write(blob)
    except (OSError, ValueError) as exc:
        print(f"=== 快照创建失败（{type(exc).__name__}），不要使用未完成目录 ===")
        return 1
    ok, errors = verify(target)
    for e in errors:
        print("FAIL " + e)
    if not ok or report["errors"]:
        print("=== 导出失败：源有读取错误，快照不可当作有效备份 ===")
        return 1
    print(f"ok: {target} | {len(parts)} files | counts={report['counts']} "
          f"| sources={report['sources']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
