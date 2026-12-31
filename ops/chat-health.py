"""离线检查未答消息、入站暂存和投递状态。只返回时长，不输出聊天内容。"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import time
from contextlib import closing
from pathlib import Path


def inflight(path: Path, now: float) -> bool:
    if not path.is_file():
        return False
    markers = json.loads(path.read_text(encoding="utf-8"))
    for session, record in markers.items():
        if session.startswith("group:") or not isinstance(record, dict):
            continue
        pid = int(record.get("pid") or 0)
        if pid <= 0 or now - float(record.get("ts") or 0) >= 900:
            continue
        if os.name == "nt":
            return True
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            continue
        except PermissionError:
            pass
        return True
    return False


def waiting(data: Path, now: float, *, deploy: bool) -> int | None:
    """检查每个私聊的最新一轮。部署只等最近活动，巡检关注一天内仍未处理的来信。"""
    if deploy and inflight(data / "inflight.json", now):
        return 0
    cutoff = now - (180 if deploy else 86400)
    with closing(sqlite3.connect((data / "chat.db").resolve().as_uri() + "?mode=ro", uri=True, timeout=4)) as db:
        ts = db.execute("""
            SELECT MIN(ts) FROM messages WHERE id IN (
                SELECT MAX(id) FROM messages WHERE ts >= ? AND session NOT LIKE 'group:%'
                  AND role IN ('assistant','user') GROUP BY session
            ) AND role='user' AND content NOT LIKE '%[文件未读取]'""", (cutoff,)).fetchone()[0]
        times = [ts] if ts is not None else []
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "staged_inbound" in tables:
            staged = db.execute("SELECT MIN(received_at) FROM staged_inbound WHERE received_at>=?", (cutoff,)).fetchone()[0]
            if staged is not None:
                times.append(staged)
    return max(0, int(now - min(times))) if times else None


def accepted(response: dict) -> bool:
    return (isinstance(response, dict) and type(response.get("retcode")) is int
            and response["retcode"] == 0 and response.get("status", "ok") == "ok")


def main() -> int:
    mode = sys.argv[1]
    try:
        if mode == "onebot":
            return 0 if accepted(json.load(sys.stdin)) else 1
        deploy = mode == "idle"
        age = waiting(Path(sys.argv[2]), time.time(), deploy=deploy)
        print(("idle" if age is None else "busy") if deploy else age or 0)
        return 0
    except (OSError, sqlite3.Error, ValueError, TypeError, AttributeError, OverflowError):
        print("unavailable")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
