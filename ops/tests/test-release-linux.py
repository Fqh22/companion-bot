"""在隔离的 Linux 临时目录运行真正的打包、目录交换和回滚脚本，服务管理用本地桩。"""
from __future__ import annotations

import os
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
from contextlib import closing
from pathlib import Path

OPS = Path(__file__).resolve().parents[1]


def put(path, text):
    path.parent.mkdir(exist_ok=True, parents=True)
    path.write_text(text + "\n", encoding="utf-8")


def check(label, passed):
    if not passed:
        raise AssertionError(label)
    print("PASS", label)


def main():
    if sys.platform != "linux":
        raise SystemExit("此项需要 Linux 的 renameat2、flock 和 GNU tar")
    with tempfile.TemporaryDirectory(prefix="companion-switch-") as tmp:
        root = Path(tmp).resolve()
        live = root / "nonebot"
        shared = root / "nonebot-shared"
        versions = root / "nonebot-releases"
        executable = root / "service-stub"
        (root / "qqbot-data").mkdir()
        (shared / "venv/bin").mkdir(parents=True)
        (shared / "venv/bin/python").symlink_to(sys.executable)
        put(shared / "config.yaml", "admin: {user_id: local}")
        put(shared / ".env", "DRIVER=~websockets")
        put(shared / "data/persona.json", '{"system_prompt":"fixture"}')
        put(shared / "data/inbox/assets/sample.txt", "keep")
        put(shared / "data/files/image.png", "transient")
        with closing(sqlite3.connect(shared / "data/chat.db")) as db:
            db.execute("pragma journal_mode=WAL")
            db.execute("create table messages(id integer primary key, session text, role text, content text, ts real)")
            db.execute("insert into messages values (1,'private:user','assistant','unchanged',100)")
            db.commit()
        put(executable, '''#!/usr/bin/env bash
set -eu
cd "$QQBOT_RELEASE_ROOT"
echo "$1" >> calls
case "$1" in
 stop) echo stopped > state ;;
 start) if grep -q broken nonebot/.release_id; then exit 1; fi; echo running > state ;;
 is-active) grep -q running state ;;
 *) exit 1 ;;
esac''')
        executable.chmod(0o700)
        env = dict(os.environ, QQBOT_RELEASE_ROOT=str(root), QQBOT_BACKUP_ROOT=str(root),
                   QQBOT_SYSTEMCTL=str(executable), QQBOT_ROOT=str(root), PYTHONDONTWRITEBYTECODE="1")

        def run(script, *args, success=True):
            assert root.is_dir() and root != Path("/opt") and executable.is_file()
            result = subprocess.run(["bash", str(OPS / script), *map(str, args)], cwd=root, env=env,
                                    capture_output=True, text=True, timeout=30)
            if (result.returncode == 0) != success:
                raise AssertionError((script, args, result.returncode, result.stdout[-400:], result.stderr[-400:]))
            return result

        def prepare(base, name):
            for rel in ("bot.py", "app_core/runtime.py", "companion_core/__init__.py", "extensions/md_memory/__init__.py",
                        "requirements.txt", "config.example.yaml", "personas/test", "ops/tests/harness.py",
                        "ops/verify.py", "ops/restore-drill.py", "ops/chat-health.py", "ops/fake.sh"):
                put(base / rel, "# fixture")
            put(base / "plugins/chat/__init__.py", "from adapters.qq import to_inbound")
            put(base / "plugins/feishu/__init__.py", "from adapters.feishu import to_inbound")
            for adapter in ("qq", "feishu"):
                put(base / f"adapters/{adapter}.py", "def to_inbound(): return None")
            put(base / ".deployed_sha", "abc1234")
            put(base / ".release_id", name)

        prepare(live, "original")
        for key in ("data", "venv", "config.yaml", ".env"):
            (live / key).symlink_to(shared / key)
        switch = "release-switch.sh"
        for key in ("candidate", "broken"):
            prepare(versions / key, key)
            run(switch, "prepare", versions / key)
        run(switch, "activate", versions / "candidate", "candidate", "different", success=False)
        run(switch, "rollback", "../nonebot", success=False)
        check("错误回滚目录和发布期间版本变化不会停服", not (root / "calls").exists())
        run(switch, "activate", versions / "broken", "broken", "original", success=False)
        check("候选启动失败恢复原版", (live / ".release_id").read_text().strip() == "original"
              and (root / "state").read_text().strip() == "running")
        run(switch, "activate", versions / "candidate", "candidate", "original")
        check("切换保留原数据和配置", (live / ".release_id").read_text().strip() == "candidate"
              and all((live / key).samefile(shared / key) for key in ("config.yaml", "data", "venv", ".env")))
        run(switch, "rollback", "original")
        with closing(sqlite3.connect(live / "data/chat.db")) as db:
            check("主动回滚后仍读到同一条消息", db.execute("select content from messages").fetchall() == [("unchanged",)]
                  and (live / ".release_id").read_text().strip() == "original")
        run(switch, "rollback", "broken", success=False)
        check("回滚目标启动失败也能回到可用版本", (live / ".release_id").read_text().strip() == "original"
              and (root / "state").read_text().strip() == "running")
        backup = "cloud-backup.sh"
        archive = Path(run(backup, "--no-rotate").stdout.strip())
        with tarfile.open(archive) as tf:
            names = {Path(n).as_posix() for n in tf.getnames()}
        check("全新安装无旧库也能完整打包并演练", "sqlite/nonebot/data/chat.db" in names and
              "nonebot-data/inbox/assets/sample.txt" in names and "ops/tests/harness.py" in names
              and "nonebot-data/files/image.png" not in names and not any(n.endswith("-wal") for n in names))
        check("临时打包演练不改正式还原状态", not (live / "ops/restore.state").exists())
        archive.rename(archive.parent / "cloud-20000101-000001.tgz")
        legacy = root / "qqbot-data/livingmemory.db"
        with closing(sqlite3.connect(legacy)) as db:
            db.execute("create table documents(id integer)")
            db.execute("create table memory_atoms(id integer)")
        archive = Path(run(backup, "--no-rotate").stdout.strip())
        with tarfile.open(archive) as tf:
            check("已有旧库时同时验证两套 SQLite", "./sqlite/qqbot-data/livingmemory.db" in tf.getnames())
        archive.rename(archive.parent / "cloud-20000101-000002.tgz")
        legacy.rename(legacy.with_suffix(".moved"))
        run(backup, "--no-rotate", success=False)
        check("曾有的旧库丢失则拒绝生成残缺备份", len(list(archive.parent.glob("cloud-*.tgz"))) == 2)
        shutil.copyfile(legacy.with_suffix(".moved"), legacy)
        (live / "bot.py").unlink()
        run(backup, "--no-rotate", success=False)
        check("关键代码缺失不生成伪成功包并清理临时文件", not list(archive.parent.glob(".stage-*"))
              and len(list(archive.parent.glob("cloud-*.tgz"))) == 2)
    print("PASS Linux 临时发布、还原和回滚")
    return 0


if __name__ == "__main__":
    sys.exit(main())
