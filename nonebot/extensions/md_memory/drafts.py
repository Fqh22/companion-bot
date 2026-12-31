"""待确认的记忆草稿。遗忘后保留编号，禁止展示旧内容或误选其他条目。"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any
from uuid import uuid4

from app_core.storage import forget_policy

_PENDING_NAME = "digest_pending.json"


def _pending_path(data_dir: Path) -> Path:
    return Path(data_dir) / _PENDING_NAME


def sources(item: dict, allowed: set[int]) -> list[int]:
    ids = item.get("source_msg_ids")
    if not isinstance(ids, list):
        return []
    return list(dict.fromkeys(i for i in ids if type(i) is int and i in allowed))[:8]


def visible(item: dict) -> bool:
    if not isinstance(item, dict) or item.get("kind") == "blocked":
        return False
    text = "\n".join(str(item.get(k) or "") for k in ("title", "content", "reason", "tags"))
    source = item.get("source_msg_ids") or []
    return isinstance(source, list) and not forget_policy.is_suppressed(
        doc_id=str(item.get("target_id") or item.get("supersedes") or ""),
        msg_ids=source, text=text)


def redact(data_dir: Path) -> None:
    pending = _load_pending(data_dir)
    if not pending:
        return
    revised = [item if visible(item) else {"kind": "blocked"} for item in pending["candidates"]]
    if revised != pending["candidates"]:
        _save_pending(data_dir, {**pending, "candidates": revised})


def _save_pending(data_dir: Path, payload: dict[str, Any]) -> None:
    p = _pending_path(data_dir)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(f".{uuid4().hex}.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, p)


def _load_pending(data_dir: Path) -> dict[str, Any] | None:
    p = _pending_path(data_dir)
    if not p.exists():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("candidates"), list) and data["candidates"]:
            return data
    except Exception:  # noqa: BLE001
        return None
    return None


def _clear_pending(data_dir: Path) -> None:
    p = _pending_path(data_dir)
    try:
        p.unlink(missing_ok=True)
    except OSError:
        pass
