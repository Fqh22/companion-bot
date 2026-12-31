"""主动消息的去重、配额和暂停状态。损坏的状态不自动覆盖。"""
from __future__ import annotations

import json
import math
import os
from pathlib import Path
from typing import Any

_SEEN_MAX = 1000
_SEEN_TTL_DAYS = 14
_TOPIC_MAX = 15
_TOPIC_TTL_DAYS = 5
_LOG_MAX = 200


def _default_state() -> dict[str, Any]:
    return {
        "paused": False,
        "seen": {},
        "recent_topics": [],
        "sent_day": "",
        "sent_today": 0,
        "last_sent_ts": 0.0,
        "last_tick": None,
    }


class HeartbeatStore:
    def __init__(self, data_dir: Path) -> None:
        self.data_dir = Path(data_dir)
        self.state_path = self.data_dir / "state.json"
        self.log_path = self.data_dir / "history.jsonl"

    def load(self) -> dict[str, Any]:
        st = _default_state()
        if not self.state_path.exists():
            return st
        try:
            data = json.loads(self.state_path.read_text(encoding="utf-8"))
            if not isinstance(data, dict) or not isinstance(data.get("paused"), bool):
                raise ValueError("invalid state")
            st.update(data)
            if (not isinstance(st["seen"], dict) or not isinstance(st["recent_topics"], list)
                    or not isinstance(st["sent_today"], int) or st["sent_today"] < 0
                    or not math.isfinite(float(st["last_sent_ts"]))):
                raise ValueError("invalid quota")
            self.prune(st, 0)
        except (OSError, ValueError, TypeError, OverflowError):
            return {**_default_state(), "paused": True, "_damaged": True}
        return st

    def reset_damaged(self, now_ts: float) -> None:
        # 仅主人主动恢复时执行，留存原件以便检查。
        backup = self.data_dir / f"state.damaged-{int(now_ts * 1000000)}.json"
        with backup.open("xb") as out:
            out.write(self.state_path.read_bytes())

    def prune(self, state: dict[str, Any], now_ts: float) -> None:
        seen_cutoff = now_ts - _SEEN_TTL_DAYS * 86400
        seen = {
            str(k): float(v)
            for k, v in (state.get("seen") or {}).items()
            if isinstance(v, (int, float)) and float(v) >= seen_cutoff
        }
        if len(seen) > _SEEN_MAX:
            keep = sorted(seen.items(), key=lambda kv: kv[1], reverse=True)[:_SEEN_MAX]
            seen = dict(keep)
        state["seen"] = seen

        topic_cutoff = now_ts - _TOPIC_TTL_DAYS * 86400
        topics = [
            t for t in (state.get("recent_topics") or [])
            if isinstance(t, dict) and float(t.get("ts") or 0) >= topic_cutoff and t.get("summary")
        ]
        state["recent_topics"] = topics[-_TOPIC_MAX:]

    def save(self, state: dict[str, Any], now_ts: float) -> None:
        clean = {k: v for k, v in state.items() if not str(k).startswith("_")}
        self.prune(clean, now_ts)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        tmp = self.state_path.with_name(self.state_path.name + ".tmp")
        tmp.write_text(json.dumps(clean, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, self.state_path)

    def append_log(self, entry: dict[str, Any]) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        lines: list[str] = []
        if self.log_path.exists():
            try:
                lines = [ln for ln in self.log_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
            except Exception:  # noqa: BLE001
                lines = []
        lines.append(json.dumps(entry, ensure_ascii=False))
        lines = lines[-_LOG_MAX:]
        tmp = self.log_path.with_name(self.log_path.name + ".tmp")
        tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
        os.replace(tmp, self.log_path)

    def recent_logs(self, limit: int = 5) -> list[dict[str, Any]]:
        if not self.log_path.exists():
            return []
        try:
            lines = [ln for ln in self.log_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
        except Exception:  # noqa: BLE001
            return []
        out: list[dict[str, Any]] = []
        for ln in reversed(lines[-max(1, min(15, int(limit))):]):
            try:
                obj = json.loads(ln)
                if isinstance(obj, dict):
                    out.append(obj)
            except Exception:  # noqa: BLE001
                continue
        return out
