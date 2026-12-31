"""[orchestration] 副作用审计和可选的逐次授权。
审批请求绑定来源消息与会话。执行中断记作结果未知，重启不会重放。
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit

from app_core import paths as _paths
from app_core.host.tool_policy import IRREVERSIBLE, SIDE_EFFECT_TOOLS

log = logging.getLogger("qqbot.audit")

AUDIT_LOG = _paths.DATA / "audit.jsonl"
PENDING_FILE = _paths.DATA / "audit-pending.json"
EXECUTING_FILE = _paths.DATA / "audit-executing.json"
PENDING_TTL = 600.0            # 10 分钟：没人批准就作废
MAX_PENDING = 50


def _dump(rec: dict) -> str:
    return json.dumps(rec, ensure_ascii=False, sort_keys=True)


def _line_hash(rec: dict) -> str:
    return hashlib.sha256(_dump(rec).encode("utf-8")).hexdigest()[:16]


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)
    try:
        os.chmod(path, 0o600)
    except Exception:  # noqa: BLE001  Windows 上不起作用，忽略
        pass


def _rows(path: Path) -> list[dict]:
    if not path.exists():
        return []
    out = []
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            r = json.loads(raw)
        except Exception:  # noqa: BLE001
            continue
        if isinstance(r, dict):
            out.append(r)
    return out


_LOG_LOCK = threading.Lock()


def _last_row(path: Path) -> dict | None:
    """从文件末尾读取最后一条合法 JSON 行，避免每次写入全表扫描。"""
    if not path.exists():
        return None
    try:
        with path.open("rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            if size <= 0:
                return None
            f.seek(max(0, size - 16384))
            chunk = f.read().decode("utf-8", errors="replace")
        for raw in reversed(chunk.splitlines()):
            raw = raw.strip()
            if not raw:
                continue
            try:
                r = json.loads(raw)
                if isinstance(r, dict):
                    return r
            except Exception:  # noqa: BLE001
                continue
    except Exception:  # noqa: BLE001
        pass
    rows = _rows(path)
    return rows[-1] if rows else None


def record(action: str, *, target: str = "", actor: str = "model",
           status: str = "done", before: str = "", after: str = "",
           request_id: str = "", session: str = "", note: str = "",
           path: Path | None = None, irreversible: bool | None = None) -> dict:
    """追加一条审计记录。`status`: pending / done / approved / denied / expired / failed。"""
    log_path = Path(path) if path else AUDIT_LOG
    with _LOG_LOCK:
        prev = _last_row(log_path)
        if irreversible is None:
            irreversible = action in IRREVERSIBLE
            if not irreversible:
                try:
                    from app_core.host import extensions as ext_mod
                    irreversible = action in ext_mod.manager.irreversible_tools()
                except Exception:  # noqa: BLE001
                    irreversible = False
        rec = {
            "ts": time.time(),
            "request_id": request_id or uuid.uuid4().hex[:12],
            "action": action,
            "target": str(target)[:120],
            "actor": actor,
            "status": status,
            "before": str(before)[:200],
            "after": str(after)[:200],
            "note": str(note)[:120],
            "session": str(session)[:60],
            "revertible": not irreversible,
            "prev_hash": _line_hash(prev) if prev else "",
        }
        try:
            log_path.parent.mkdir(parents=True, exist_ok=True)
            with log_path.open("a", encoding="utf-8") as f:
                f.write(_dump(rec) + "\n")
        except OSError as exc:
            log.error("审计写入失败：%s", type(exc).__name__)
    return rec


def recent(n: int = 8, path: Path | None = None) -> list[dict]:
    return _rows(Path(path) if path else AUDIT_LOG)[-max(0, int(n)):]


def verify_chain(rows: list[dict]) -> tuple[bool, list[str]]:
    """校验相邻两行的哈希链；被篡改 / 被删行会在这里露出来。"""
    errors = []
    for i in range(1, len(rows)):
        want = _line_hash(rows[i - 1])
        if rows[i].get("prev_hash") != want:
            errors.append(f"第 {i} 行 prev_hash 对不上（前一行可能被改过）")
    return (not errors), errors


class ApprovalPolicyError(RuntimeError):
    """审批策略读不到。不能当成「已关闭」，否则写操作会绕过授权门。"""


def requires_approval(name: str, cfg: dict | None = None, *, extension_tool=None) -> bool:
    """默认 False：不改现有行为。开启后内置与扩展写类工具需要授权。

    「明确关闭」和「读不到策略」不是一回事。配置损坏或读取抛错时抛
    ApprovalPolicyError，调用方必须暂停受控写操作，不能按关闭处理。
    调用方自己传入 cfg 时，以这份为准（测试和重放）。
    """
    is_side = name in SIDE_EFFECT_TOOLS
    ext_tool = None
    try:
        from app_core.host import extensions as ext_mod
        cand = extension_tool if extension_tool is not None else ext_mod.manager.get_tool(name)
        if cand is not None and not cand.policy.read_only:
            ext_tool = cand
            is_side = True
    except Exception:  # noqa: BLE001
        ext_tool = None
    if not is_side:
        return False
    if ext_tool is not None:
        if ext_tool.require_approval is False:
            return False
        if ext_tool.require_approval is True:
            return True
    return write_needs_approval(name, cfg)


def write_needs_approval(name: str, cfg: dict | None = None) -> bool:
    """显式工具和自动触发的同类操作共用运行中的授权策略。"""
    from app_core import config
    if cfg is None:
        try:
            cfg = config.load()
        except Exception as e:
            raise ApprovalPolicyError("无法读取审批策略") from e
    if config.load_error():
        raise ApprovalPolicyError("审批策略无法读取（配置损坏）")
    tools_cfg = cfg.get("tools") or {}
    if not tools_cfg.get("require_approval", False):
        return False
    exempt = {str(x).strip() for x in (tools_cfg.get("approval_exempt") or ())}
    return name not in exempt


def _load_pending(path: Path, *, strict: bool = False) -> dict:
    if not path.exists():
        return {}
    try:
        d = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(d, dict):
            raise ValueError
        valid = {
            k: v for k, v in d.items() if isinstance(v, dict) and isinstance(v.get("ts"), (int, float))
            and isinstance(v.get("name"), str) and isinstance(v.get("args"), dict)
            and isinstance(v.get("source_msg_id", 0), int)
        }
        if len(valid) != len(d):
            raise ValueError("invalid item")
        return valid
    except (OSError, ValueError):
        if strict:
            raise ApprovalPolicyError("审批账本不可读，已保留原文件") from None
        log.error("审批账本不可读，暂停处理该账本")
        return {}


def _executing_path(pending_path: Path | None = None) -> Path:
    p = Path(pending_path) if pending_path else PENDING_FILE
    return p.with_name(p.stem + "-executing.json")


def propose(name: str, args: dict, session: str = "",
            pending_path: Path | None = None,
            log_path: Path | None = None, *, turn_id: str = "", source_msg_id: int = 0) -> str:
    """登记一个待授权请求，返回 `/approve` 用的 id，并记录发起回合与参数摘要。"""
    p = Path(pending_path) if pending_path else PENDING_FILE
    lp = Path(log_path) if log_path else AUDIT_LOG
    now = time.time()
    expired_items: list[tuple[str, dict]] = []
    # 与 decide 共用一把锁：并发 propose 会互相覆盖待授权条目。
    with _DECIDE_LOCK:
        loaded = _load_pending(p, strict=True)
        items = {}
        for k, v in loaded.items():
            if now - float(v.get("ts") or 0) < PENDING_TTL:
                items[k] = v
            else:
                expired_items.append((k, v))
        rid = uuid.uuid4().hex[:8]
        items[rid] = {"ts": now, "name": name,
                      "args": dict(args or {}), "session": session,
                      "turn_id": str(turn_id or ""), "source_msg_id": source_msg_id}
        # 只留最近 MAX_PENDING 条，别让没人管的请求一直堆着
        items = dict(sorted(items.items(), key=lambda kv: -float(kv[1].get("ts") or 0))
                     [:MAX_PENDING])
        # 登记必须落盘成功才算数：落盘失败还返回 id，主人会拿到一个不存在的
        # 授权号。让异常上抛，由 tools.execute 拒绝本次写操作。
        _write(p, json.dumps(items, ensure_ascii=False, indent=1))
    for exp_id, exp in expired_items:
        record(str(exp.get("name") or ""), target=target_of(str(exp.get("name") or ""), exp.get("args") or {}),
               actor="system", status="expired", request_id=exp_id,
               session=str(exp.get("session") or ""), note=f"turn={exp.get('turn_id', '')}", path=lp)
    record(name, target=target_of(name, args), actor="model", status="pending",
           request_id=rid, session=session, note=(f"turn={turn_id}" if turn_id else ""), path=lp)
    return rid


# 同一进程内的批准串行：两个 /approve 同时读同一份 pending 再各自写回，
# 后写的会覆盖先写的，两边都拿到可执行请求 → 同一 ID 执行两次。
# 只支持单个运行进程持有同一数据目录，不能用两套 bot 同时领取。
_DECIDE_LOCK = threading.Lock()


def decide(request_id: str, approved: bool, by: str = "",
           pending_path: Path | None = None,
           log_path: Path | None = None, *, session: str | None = None) -> dict | None:
    """只有批准才交付可执行参数。通道必须传入发起请求的会话。"""
    item = _resolve(request_id, approved, by, pending_path, log_path, session)
    return item if approved else None


def deny(request_id: str, *, session: str) -> bool:
    return _resolve(request_id, False, "owner", None, None, session) is not None


def _resolve(request_id, approved, by, pending_path, log_path, session) -> dict | None:
    p = Path(pending_path) if pending_path else PENDING_FILE
    lp = Path(log_path) if log_path else AUDIT_LOG
    ep = _executing_path(pending_path)
    rid = str(request_id or "").strip()
    with _DECIDE_LOCK:
        items = _load_pending(p)
        item = items.pop(rid, None)
        if item is None or (session is not None and item.get("session") != session):
            return None
        status = "approved" if approved else "denied"
        if time.time() - float(item.get("ts") or 0) >= PENDING_TTL:
            status = "expired"
        try:
            exec_items = _load_pending(ep, strict=True) if status == "approved" else {}
            _write(p, json.dumps(items, ensure_ascii=False, indent=1))
            if status == "approved":
                exec_items[rid] = {**item, "approved_at": time.time(), "approved_by": by or "owner"}
                _write(ep, json.dumps(exec_items, ensure_ascii=False, indent=1))
        except Exception as e:  # noqa: BLE001
            # 没删掉就不能执行：否则下次批准还能再执行一遍。
            log.error("待授权记录落盘失败，拒绝执行 %s：%s", rid, e)
            return None
        turn_note = f"turn={item.get('turn_id')}" if item.get("turn_id") else ""
        record(str(item.get("name") or ""), target=target_of(
            str(item.get("name") or ""), item.get("args") or {}),
            actor=by or "owner", status=status, request_id=rid,
            session=str(item.get("session") or ""), note=turn_note, path=lp)
    return {**item, "request_id": rid} if status != "expired" else None


def finish_execution(request_id: str, status: str, *, before: str = "", after: str = "",
                     note: str = "", target: str = "", pending_path: Path | None = None,
                     log_path: Path | None = None, irreversible: bool | None = None) -> None:
    """结束已批准操作的执行期追踪，把确认结果关联回同一 request_id 与发起回合。"""
    rid = str(request_id or "").strip()
    if not rid:
        return
    ep = _executing_path(pending_path)
    lp = Path(log_path) if log_path else AUDIT_LOG
    with _DECIDE_LOCK:
        exec_items = _load_pending(ep)
        item = exec_items.pop(rid, None)
        if item is not None:
            try:
                _write(ep, json.dumps(exec_items, ensure_ascii=False, indent=1))
            except Exception as exc:  # noqa: BLE001
                log.warning("清理 executing 审批账本失败 %s：%s", rid, exc)
    if item is not None:
        t_note = f"turn={item.get('turn_id')}" if item.get("turn_id") else ""
        merged_note = " ".join(x for x in (t_note, note) if x)
        record(str(item.get("name") or ""), target=target or target_of(str(item.get("name") or ""), item.get("args") or {}),
               actor=str(item.get("approved_by") or "owner"), status=status,
               before=before, after=after, request_id=rid,
               session=str(item.get("session") or ""), note=merged_note, path=lp,
               irreversible=irreversible)


def recover(pending_path: Path | None = None, log_path: Path | None = None) -> int:
    """进程重启恢复：将批准后执行到一半中断的操作标记为 unknown，绝不盲目重放写副作用。"""
    p = Path(pending_path) if pending_path else PENDING_FILE
    lp = Path(log_path) if log_path else AUDIT_LOG
    ep = _executing_path(pending_path)
    now = time.time()
    interrupted: list[tuple[str, dict]] = []
    expired_items: list[tuple[str, dict]] = []
    with _DECIDE_LOCK:
        if ep.exists():
            exec_items = _load_pending(ep)
            for rid, item in exec_items.items():
                interrupted.append((rid, item))
            if exec_items:
                try:
                    _write(ep, "{}")
                except Exception as exc:  # noqa: BLE001
                    log.warning("清空中断审批账本失败：%s", exc)
        if p.exists():
            pend = _load_pending(p)
            kept = {}
            for rid, item in pend.items():
                if now - float(item.get("ts") or 0) < PENDING_TTL:
                    kept[rid] = item
                else:
                    expired_items.append((rid, item))
            if expired_items:
                try:
                    _write(p, json.dumps(kept, ensure_ascii=False, indent=1))
                except Exception:  # noqa: BLE001
                    pass
    for rid, item in interrupted:
        t_note = f"turn={item.get('turn_id')} interrupted_during_execution".strip()
        record(str(item.get("name") or ""), target=target_of(str(item.get("name") or ""), item.get("args") or {}),
               actor=str(item.get("approved_by") or "owner"), status="unknown",
               request_id=rid, session=str(item.get("session") or ""), note=t_note, path=lp)
    for rid, item in expired_items:
        record(str(item.get("name") or ""), target=target_of(str(item.get("name") or ""), item.get("args") or {}),
               actor="system", status="expired", request_id=rid,
               session=str(item.get("session") or ""), path=lp)
    return len(interrupted)


_SENSITIVE_KEY_PARTS = ("key", "token", "secret", "password", "passwd", "auth", "cookie")


def target_of(name: str, args: dict) -> str:
    """审计里的「动了哪个对象」：只取标识性字段，不把整段正文塞进日志。"""
    for key in ("block", "id", "url"):
        v = (args or {}).get(key)
        if not v:
            continue
        if key == "url":
            try:
                return (urlsplit(str(v)).hostname or "")[:120]
            except ValueError:
                return ""
        if str(v).isascii() and str(v).replace("-", "").replace("_", "").isalnum():
            return str(v)[:64]
    return ""


def summarize_args(args: dict, max_chars: int = 120) -> str:
    """正文只记长度，网址只记主机。敏感参数值与嵌套参数不进入长期日志。"""
    if not isinstance(args, dict):
        return ""
    parts = []
    for key, value in args.items():
        name = str(key).strip()
        if not name or value is None:
            continue
        if any(tok in name.lower() for tok in _SENSITIVE_KEY_PARTS):
            val = "***"
        else:
            val = target_of("", {name: value}) or f"({len(str(value))}字)"
        parts.append(f"{name[:32]}={val}")
    return "; ".join(parts)[:max_chars]


def pending_ids(pending_path: Path | None = None) -> list[str]:
    p = Path(pending_path) if pending_path else PENDING_FILE
    now = time.time()
    return [k for k, v in _load_pending(p).items()
            if now - float(v.get("ts") or 0) < PENDING_TTL]

def status_text(session: str) -> str:
    rows = recent(8)
    ok, errors = verify_chain(rows)
    lines = [f"最近 {len(rows)} 条操作："] if rows else ["还没有审计记录。"]
    for row in rows:
        try:
            stamp = datetime.fromtimestamp(float(row.get("ts") or 0)).strftime("%m-%d %H:%M")
        except (TypeError, ValueError, OSError, OverflowError):
            stamp = "—"
        lines.append(f"{stamp} {row.get('status', '')} {row.get('action', '')} #{row.get('request_id', '')}")
    if rows:
        lines.append("哈希链：" + ("完整（仅最近相邻记录）" if ok else "异常 " + "，".join(errors)[:80]))
    try:
        pending = _load_pending(PENDING_FILE, strict=True)
        _load_pending(_executing_path(), strict=True)
    except ApprovalPolicyError as exc:
        return "\n".join([*lines, str(exc)])
    now = time.time()
    for rid, item in pending.items():
        if item.get("session") == session and now - item["ts"] < PENDING_TTL:
            name = item["name"]
            target = target_of(name, item["args"])
            lines.append(f"待授权：{name} {target}  /approve {rid} 或 /deny {rid}")
    return "\n".join(lines)
