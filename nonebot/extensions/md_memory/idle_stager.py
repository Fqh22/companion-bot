"""对话空闲草稿沉淀器：并发串行化、水位单调推进与异常兜底。"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from pathlib import Path
from typing import Any
from uuid import uuid4

from extensions.md_memory.drafts import _load_pending

log = logging.getLogger("qqbot.md_memory")
_IDLE_STATE_NAME = "idle_digest_state.json"


def _atomic_write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(f".{uuid4().hex}.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def _load_idle_state(data_dir: Path) -> dict[str, Any]:
    p = Path(data_dir) / _IDLE_STATE_NAME
    if not p.exists():
        return {"last_staged_msg_id": 0, "last_staged_ts": 0.0}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return {
                "last_staged_msg_id": int(data.get("last_staged_msg_id") or 0),
                "last_staged_ts": float(data.get("last_staged_ts") or 0.0),
            }
    except Exception:  # noqa: BLE001
        pass
    return {"last_staged_msg_id": 0, "last_staged_ts": 0.0}


def advance_idle_watermark(data_dir: Path, msg_id: int, now_ts: float | None = None) -> None:
    """单调推进空闲沉淀水位，防止已确认或已丢弃的草稿被重新翻出。"""
    mid = int(msg_id or 0)
    if mid <= 0:
        return
    cur = _load_idle_state(data_dir)
    if mid <= int(cur.get("last_staged_msg_id") or 0):
        return
    now = time.time() if now_ts is None else float(now_ts)
    _atomic_write_json(Path(data_dir) / _IDLE_STATE_NAME, {
        "last_staged_msg_id": mid,
        "last_staged_ts": now,
    })


class IdleStager:
    """对话空闲后把新进展静默整理进 /digest 待确认草稿，不写正式笔记也不发消息。"""

    def __init__(self, data_dir: Path, *, idle_minutes: float = 30.0,
                 min_messages: int = 4, days: int = 3) -> None:
        self.data_dir = Path(data_dir)
        self.state_path = self.data_dir / _IDLE_STATE_NAME
        self.idle_seconds = max(0.0, float(idle_minutes) * 60.0)
        self.min_messages = max(2, int(min_messages))
        self.days = max(1, min(30, int(days)))
        self._last_turn_ts: dict[str, float] = {}
        self._tasks: dict[str, asyncio.Task[Any]] = {}
        self._lock = asyncio.Lock()

    def _load_state(self) -> dict[str, Any]:
        return _load_idle_state(self.data_dir)

    def _save_state(self, last_msg_id: int, ts: float) -> None:
        advance_idle_watermark(self.data_dir, last_msg_id, ts)

    def cancel_all(self) -> None:
        for task in list(self._tasks.values()):
            if not task.done():
                task.cancel()
        self._tasks.clear()

    def on_turn(self, core: Any, store: Any, session: str, *, core_port: Any = None,
                now_ts: float | None = None) -> None:
        self._last_turn_ts[session] = time.time() if now_ts is None else float(now_ts)
        old = self._tasks.pop(session, None)
        if old is not None and not old.done():
            old.cancel()
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return

        async def _delayed() -> None:
            try:
                if self.idle_seconds > 0:
                    await asyncio.sleep(self.idle_seconds)
                await self.maybe_stage(core, store, session, core_port=core_port)
            except asyncio.CancelledError:
                return
            except Exception as exc:  # noqa: BLE001
                log.debug("idle_digest 后台整理异常：%s: %s", type(exc).__name__, exc)
            finally:
                if self._tasks.get(session) is task:
                    self._tasks.pop(session, None)

        task = loop.create_task(_delayed())
        self._tasks[session] = task

    async def maybe_stage(self, core: Any, store: Any, session: str, *,
                          core_port: Any = None, now_ts: float | None = None) -> dict[str, Any]:
        from extensions.md_memory import digest as _digest

        async with self._lock:
            if _load_pending(self.data_dir) is not None:
                return {"status": "skip_pending"}
            now = time.time() if now_ts is None else float(now_ts)
            last_turn = self._last_turn_ts.get(session)
            if last_turn is not None and (now - last_turn) < self.idle_seconds:
                return {"status": "skip_idle"}
            if not session or not hasattr(core, "recent_messages_since"):
                return {"status": "unsupported"}
            last_id = int(self._load_state().get("last_staged_msg_id") or 0)
            rows = await core.recent_messages_since(session, now - self.days * 86400, limit=120)
            new_ids = [int(r.get("id") or 0) for r in rows if int(r.get("id") or 0) > last_id]
            if len(new_ids) < self.min_messages:
                return {"status": "skip_few", "new_messages": len(new_ids)}
            max_id = max(new_ids)
            result = await _digest.generate(
                core, store, self.data_dir, session,
                days=self.days, core_port=core_port,
                after_id=last_id, preserve_pending=True,
            )
            text = str(result or "")
            if text.startswith("生成记忆候选失败"):
                return {"status": "error"}
            if text.startswith("已有待确认草稿"):
                return {"status": "skip_pending"}
            advance_idle_watermark(self.data_dir, max_id, now)
            staged = _load_pending(self.data_dir) is not None
            return {"status": "staged" if staged else "noop", "last_msg_id": max_id}
