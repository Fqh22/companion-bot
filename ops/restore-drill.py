#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""restore-drill.py —— 每周真的把备份恢复一次，验证它能用。

**为什么需要**：`cloud-backup.sh` 只做 `tar -tzf`（能解压），没验证过「解出来能用」。
备份坏了、缺库、库是空的，这些事情只有真恢复才看得见。

做法：解到临时目录 → 按备份自带的 `manifest.json` 逐一核对文件（sha256 / 字节数）
→ 对每个必需库跑 `PRAGMA integrity_check` → 表行数与备份时一致 → 抽查代码文件
→ 写 `ops/restore.state`（健康检查会读它）。

**空库不一律算通过**：
- 清单里备份时就是 0 行 → `empty_by_design`（新装允许，日志里明说）；
- 备份时有数据、恢复后 0 行 → 失败；
- 旧备份没有 manifest → 严格模式：必需库和表必须存在且有行（无法区分空与坏）。

用法：
    ops/restore-drill.py                 # 用最新的 cloud-*.tgz
    ops/restore-drill.py /opt/backup/x.tgz
    ops/restore-drill.py --check-only   # 不更新状态、日志，也不启动任何服务
    ops/restore-drill.py --keep         # 保留临时目录（排障用）
"""
from __future__ import annotations

import ast
import gzip
import hashlib
import json
import shutil
import sqlite3
import sys
import tarfile
import tempfile
import time
from pathlib import Path

BACKUP = Path("/opt/backup")
STATE = Path("/opt/nonebot/ops/restore.state")
LOG = Path("/opt/nonebot/ops/restore.log")

# 必需库（备份内的相对路径）→ 必须存在的表。
# 路径与 cloud-backup.sh 的 staging 结构一致：/opt/<rel> → sqlite/<rel>。
REQUIRED_DBS = {
    "sqlite/qqbot-data/livingmemory.db": ("documents", "memory_atoms"),
    "sqlite/nonebot/data/chat.db": ("messages",),
}
# 代码文件：与发布清单对齐。缺 adapters 时 QQ/飞书插件导入即失败，
# 只抽查 chat.py 会让「能解压、通道起不来」的备份通过演练。
CODE_FILES = [
    "code/app_core/runtime.py",
    "code/extensions/md_memory/__init__.py",
    "code/plugins/chat/__init__.py",
    "code/plugins/feishu/__init__.py",
    "code/adapters/qq.py",
    "code/adapters/feishu.py",
]
MANIFEST_FORMAT = 3
LEGACY_DB = "sqlite/qqbot-data/livingmemory.db"
FULL_FILES = ("code/bot.py", "code/companion_core/__init__.py", "code/config.yaml",
              "code/requirements.txt", "nonebot-data/persona.json", "ops/restore-drill.py",
              "ops/verify.py", "ops/tests/harness.py")


def required_dbs(manifest) -> dict:
    # 只有新格式且明确标记极简安装时，才允许没有旧版记忆库。
    if isinstance(manifest, dict) and manifest.get("format") == 3 and manifest.get("legacy_memory") is False:
        return {k: v for k, v in REQUIRED_DBS.items() if k != LEGACY_DB}
    return REQUIRED_DBS


def load_restored_plugins(code: Path) -> list[str]:
    """只编译并核对入口与符号，在恢复机上不执行备份内的 Python。"""
    errors = []
    for path in code.rglob("*.py"):
        try:
            tree = ast.parse(path.read_text(encoding="utf-8-sig"))
            compile(tree, str(path), "exec")
        except (ValueError, SyntaxError, OSError):
            errors.append("代码无法编译：" + path.name)
            continue
        if path.relative_to(code).as_posix() not in ("plugins/chat/__init__.py", "plugins/feishu/__init__.py"):
            continue
        refs = [node for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)
                and (node.module or "").startswith("adapters.")]
        if not refs:
            errors.append("通道缺适配器引用")
        for node in refs:
            adapter = code.joinpath(*node.module.split(".")).with_suffix(".py")
            if not adapter.is_file():
                errors.append(f"缺适配器 {node.module}")
                continue
            module = ast.parse(adapter.read_text(encoding="utf-8-sig"))
            names = {stmt.name for stmt in module.body if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))}
            if any(alias.name not in names for alias in node.names):
                errors.append(f"{node.module} 通道引用的接口不全")
    return errors


def _extract(src: Path, dest: Path) -> None:
    # tar 读到末尾空块便会停止，额外走完 gzip，确认尾部校验和也完整。
    with gzip.open(src, "rb") as stream:
        while stream.read(1024 * 1024):
            pass
    names = set()
    with tarfile.open(src, "r:gz") as tf:
        for member in tf:
            if not (member.isfile() or member.isdir()):
                raise ValueError("备份包含非常规文件")
            rel = Path(member.name)
            if (rel.is_absolute() or ".." in rel.parts or "\\" in member.name or ":" in member.name
                    or (member.isfile() and rel in names)):
                raise ValueError("备份含无效或重复路径")
            names.add(rel)
            tf.extract(member, dest, filter="data")


def log(msg: str) -> None:
    line = "[%s] %s" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg)
    if "--check-only" in sys.argv:
        print(line)
        return
    try:
        with LOG.open("a", encoding="utf-8") as f:
            f.write(line + chr(10))
    except Exception:  # noqa: BLE001
        pass
    print(line)


def latest() -> Path | None:
    items = sorted(BACKUP.glob("cloud-*.tgz"), key=lambda p: p.stat().st_mtime)
    return items[-1] if items else None


def check_db(path: Path, expected: dict | None = None) -> dict:
    """校验一个库。

    expected: 备份清单里的 {表名: 行数}；None 表示旧备份（严格模式）。
    返回 ok / integrity / tables / rows / empty_by_design / error。
    """
    out: dict = {"path": str(path), "ok": False, "tables": 0, "rows": {},
                 "empty_by_design": False, "errors": []}
    try:
        c = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=10)
        try:
            out["integrity"] = c.execute("PRAGMA integrity_check").fetchone()[0]
            names = [r[0] for r in c.execute(
                "SELECT name FROM sqlite_master WHERE type='table'").fetchall()]
            out["tables"] = len(names)
            want = expected
            if want is None:      # 旧备份：只要求主表存在且有行
                want = {}
                tables = (REQUIRED_DBS.get("sqlite/qqbot-data/" + path.name)
                          or REQUIRED_DBS.get("sqlite/nonebot/data/" + path.name)
                          or ())
                if tables:
                    want[tables[0]] = 1
            for t, n in want.items():
                if t not in names:
                    out["rows"][t] = -1
                    out["errors"].append(f"{path.name} 缺表 {t}")
                    continue
                if t not in {table for tables in REQUIRED_DBS.values() for table in tables}:
                    out["errors"].append("清单含未知表名")
                    continue
                got = c.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                out["rows"][t] = got
                if (got != int(n) if expected is not None else got < 1):
                    out["errors"].append(
                        f"{path.name}.{t} 行数 {got} != 备份时 {int(n)}")
            out["empty_by_design"] = bool(want) and all(
                int(n) == 0 for n in want.values())
        finally:
            c.close()
        if out.get("integrity") != "ok":
            out["errors"].append(f"{path.name} integrity_check = {out.get('integrity')}")
        if out["tables"] <= 0:
            out["errors"].append(f"{path.name} 没有任何表")
        out["ok"] = not out["errors"]
    except Exception as e:  # noqa: BLE001
        out["error"] = f"{type(e).__name__}: {e}"
        out["errors"].append(out["error"])
    return out


def check_manifest(tmp: Path, manifest) -> list[str]:
    """清单里的每个文件都要在、字节数与 sha256 对得上；必需库必须在清单里。"""
    errors: list[str] = []
    if not isinstance(manifest, dict):
        return ["manifest.json 不是对象"]
    if manifest.get("format") not in (2, MANIFEST_FORMAT):
        return [f"manifest 版本不支持：{manifest.get('format')!r}"]
    files = manifest.get("files")
    if not isinstance(files, dict) or not files:
        return ["manifest 没有 files 清单"]
    present = {p.relative_to(tmp).as_posix() for p in tmp.rglob("*") if p.is_file()}
    if manifest.get("format") == 2 and manifest.get("layout") != 3:
        # 旧脚本统计完文件再查询 WAL 模式副本，SQLite 会生成空 WAL 和 shm。
        for db in REQUIRED_DBS:
            wal, shm = db + "-wal", db + "-shm"
            if wal in present and wal not in files and (tmp / wal).stat().st_size == 0:
                present.discard(wal)
                if shm not in files:
                    present.discard(shm)
    if present != set(files) | {"manifest.json"}:
        errors.append("清单未覆盖全部文件或存在缺件")
    if manifest.get("format") == MANIFEST_FORMAT or manifest.get("layout") == 3:
        if type(manifest.get("legacy_memory")) is not bool:
            errors.append("未声明旧版记忆库状态")
        if any(rel not in files for rel in FULL_FILES):
            errors.append("代码、配置、人格或运维入口缺件")
    for rel, meta in files.items():
        if rel not in present or not isinstance(meta, dict) or rel == "manifest.json":
            errors.append("清单含未知路径或无效元数据")
            continue
        p = tmp / rel
        if not p.is_file():
            errors.append(f"清单文件缺失：{rel}")
            continue
        if p.stat().st_size != meta.get("bytes"):
            errors.append(f"{rel} 字节数不符")
        with p.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        if digest != meta.get("sha256"):
            errors.append(f"{rel} sha256 不符")
    dbs = manifest.get("dbs")
    if not isinstance(dbs, dict):
        return errors + ["manifest 没有 dbs 清单"]
    needed = required_dbs(manifest)
    if set(dbs) != set(needed) or (LEGACY_DB in files) != (LEGACY_DB in needed):
        errors.append("备份数据库清单与安装模式不符")
    for rel, keys in needed.items():
        meta = dbs.get(rel)
        tables = meta.get("tables") if isinstance(meta, dict) else None
        if (not isinstance(tables, dict) or set(tables) != set(keys) or rel not in files
                or any(type(n) is not int or n < 0 for n in tables.values())):
            errors.append(f"清单缺必需库或表计数无效：{rel}")
    return errors


def main() -> int:
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    readonly = "--check-only" in sys.argv
    keep = "--keep" in sys.argv and not readonly
    src = Path(args[0]) if args else latest()
    if not src or not src.exists():
        log("恢复演练失败：找不到备份文件")
        if readonly:
            return 2
        STATE.write_text(json.dumps({"ts": time.time(), "ok": False,
                                     "error": "no backup"}, ensure_ascii=False))
        return 2

    t0 = time.time()
    tmp = Path(tempfile.mkdtemp(prefix="restore-drill-"))
    result = {"ts": time.time(), "file": src.name, "ok": False, "dbs": [],
              "errors": [], "legacy": False}
    try:
        _extract(src, tmp)

        manifest = None
        mf = tmp / "manifest.json"
        if mf.is_file():
            try:
                manifest = json.loads(mf.read_text(encoding="utf-8"))
            except Exception as e:  # noqa: BLE001
                result["errors"].append(f"manifest.json 不可解析：{e}")
        else:
            # 旧备份没有清单：不能证明完整性，按严格模式（必需库 + 表非空）判。
            result["legacy"] = True
            result["errors"].append("备份缺 manifest.json（旧格式，无法核对文件完整性）")

        if manifest is not None:
            result["errors"].extend(check_manifest(tmp, manifest))
            result["dbs_manifest"] = {
                k: v.get("tables") for k, v in (manifest.get("dbs") or {}).items()
                if isinstance(v, dict)}

        for rel in required_dbs(manifest):
            p = tmp / rel
            if not p.is_file():
                result["errors"].append(f"缺必需库 {rel}")
                continue
            expected = None
            if manifest is not None:
                meta = (manifest.get("dbs") or {}).get(rel) or {}
                tables = meta.get("tables")
                expected = tables if isinstance(tables, dict) else None
            info = check_db(p, expected)
            result["dbs"].append(info)
            if not info["ok"]:
                result["errors"].extend(info["errors"] or [f"{rel} 校验失败"])

        for rel in CODE_FILES:
            if not (tmp / rel).exists():
                result["errors"].append(f"缺代码文件 {rel}")
        result["errors"].extend(load_restored_plugins(tmp / "code"))
        result["ok"] = not result["errors"]
    except Exception as e:  # noqa: BLE001
        result["errors"].append(f"{type(e).__name__}: {e}")
    finally:
        if keep:
            log(f"临时目录保留在 {tmp}")
        else:
            shutil.rmtree(tmp, ignore_errors=True)

    result["seconds"] = round(time.time() - t0, 1)
    if not readonly:
        try:
            state = STATE.resolve()
            state.parent.mkdir(parents=True, exist_ok=True)
            tmp_state = state.with_name(state.name + ".tmp")
            tmp_state.write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")
            tmp_state.replace(state)
        except OSError:
            log("恢复演练结果未能写入状态文件")
            return 1
    if result["ok"]:
        detail = "、".join(
            "%s %d 表/%s%s" % (Path(d["path"]).name, d["tables"], d["rows"],
                               "（空库按设计）" if d.get("empty_by_design") else "")
            for d in result["dbs"])
        log(f"恢复演练通过（{src.name}，{result['seconds']}s）：{detail}")
        return 0
    log(f"恢复演练失败（{src.name}）：" + "；".join(result["errors"])[:600])
    return 1


if __name__ == "__main__":
    sys.exit(main())
