#!/usr/bin/env python3
"""[infra] 统一静默飞书告警发送器（供云端巡检与本机 SSH 兜底共用）。

零硬编码凭证：从 keys.json 读取 feishu.app_id/app_secret，从 feishu-chats.json
读取主人私聊 chat_id；支持去重冷却与 --dry-run。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from pathlib import Path

import httpx

TOKEN_URL = "https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal"
SEND_URL = "https://open.feishu.cn/open-apis/im/v1/messages?receive_id_type=chat_id"
MAX_TEXT_CHARS = 1500

_SCRUB_PATTERNS = (
    (re.compile(r"(?i)Bearer\s+[A-Za-z0-9._\-+/=]{8,}"), "Bearer [REDACTED]"),
    (re.compile(r"\bsk-[A-Za-z0-9_\-]{16,}\b"), "[REDACTED_KEY]"),
    (re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"), "[REDACTED_TOKEN]"),
)


def scrub(text: str) -> str:
    out = str(text or "")
    for pat, repl in _SCRUB_PATTERNS:
        out = pat.sub(repl, out)
    return out


def default_keys_file() -> Path:
    qdata = os.getenv("QQBOT_QDATA", "").strip()
    if qdata:
        return Path(qdata) / "keys.json"
    return Path("/opt/qqbot-data/keys.json")


def default_chats_file() -> Path:
    data = os.getenv("QQBOT_DATA", "").strip()
    if data:
        return Path(data) / "feishu-chats.json"
    for cand in (
        Path("/opt/nonebot-shared/data/feishu-chats.json"),
        Path("/opt/nonebot/data/feishu-chats.json"),
    ):
        if cand.is_file():
            return cand
    return Path("/opt/nonebot-shared/data/feishu-chats.json")


def pick_chat_id(chats: dict) -> str:
    if not isinstance(chats, dict):
        return ""
    for prefix in ("private:", "feishu:"):
        for k, v in chats.items():
            cid = str(v or "").strip()
            if str(k).startswith(prefix) and cid.startswith("oc_"):
                return cid
    for v in chats.values():
        cid = str(v or "").strip()
        if cid.startswith("oc_"):
            return cid
    return ""


def load_state(path: Path) -> dict[str, float]:
    try:
        if path.is_file():
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                return {str(k): float(v) for k, v in raw.items() if isinstance(v, (int, float))}
    except Exception:  # noqa: BLE001
        pass
    return {}


def save_state(path: Path, state: dict[str, float]) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(path)
    except Exception:  # noqa: BLE001
        pass


def mask_id(cid: str) -> str:
    if len(cid) <= 8:
        return "***"
    return f"{cid[:5]}...{cid[-4:]}"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--title", default="系统告警")
    parser.add_argument("--body", default=None)
    parser.add_argument("--dedup-key", default="")
    parser.add_argument("--cooldown", type=int, default=0)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--keys-file", type=Path, default=default_keys_file())
    parser.add_argument("--chats-file", type=Path, default=default_chats_file())
    parser.add_argument("--state-file", type=Path, default=Path("/opt/nonebot/ops/.feishu-alert-state.json"))
    args = parser.parse_args()

    body = args.body if args.body is not None else sys.stdin.read()
    title = scrub(str(args.title or "系统告警")).strip()
    clean_body = scrub(str(body or "")).strip()
    msg = f"[{title}]\n{clean_body}" if clean_body else f"[{title}]"
    msg = msg[:MAX_TEXT_CHARS]

    dedup_key = str(args.dedup_key or "").strip()
    cooldown = max(0, int(args.cooldown or 0))
    now = time.time()
    state = load_state(args.state_file) if (dedup_key and cooldown > 0) else {}
    if dedup_key and cooldown > 0:
        last_ts = float(state.get(dedup_key) or 0.0)
        if last_ts > 0 and (now - last_ts) < cooldown:
            print("suppressed (cooldown)")
            return 0

    try:
        keys = json.loads(args.keys_file.read_text(encoding="utf-8"))
        feishu_cfg = keys.get("feishu") or {}
        app_id = str(feishu_cfg.get("app_id") or "").strip()
        app_secret = str(feishu_cfg.get("app_secret") or "").strip()
    except Exception as exc:  # noqa: BLE001
        print(f"error: failed to read keys file ({type(exc).__name__})", file=sys.stderr)
        return 1
    if not app_id or not app_secret:
        print("error: missing feishu credentials in keys file", file=sys.stderr)
        return 1

    try:
        chats = json.loads(args.chats_file.read_text(encoding="utf-8"))
        chat_id = pick_chat_id(chats)
    except Exception as exc:  # noqa: BLE001
        print(f"error: failed to read chats file ({type(exc).__name__})", file=sys.stderr)
        return 1
    if not chat_id:
        print("error: no valid feishu chat_id found", file=sys.stderr)
        return 1

    if args.dry_run:
        print(f"DRY_RUN chat_id={mask_id(chat_id)} len={len(msg)}")
        return 0

    try:
        with httpx.Client(timeout=15.0) as client:
            tr = client.post(TOKEN_URL, json={"app_id": app_id, "app_secret": app_secret})
            tdata = tr.json()
            if tr.status_code != 200 or tdata.get("code", 0) != 0:
                print(f"error: feishu token failed status={tr.status_code} code={tdata.get('code')}", file=sys.stderr)
                return 1
            token = str(tdata.get("tenant_access_token") or "")
            if not token:
                print("error: empty tenant_access_token", file=sys.stderr)
                return 1
            payload = {
                "receive_id": chat_id,
                "msg_type": "text",
                "content": json.dumps({"text": msg}, ensure_ascii=False),
            }
            sr = client.post(
                SEND_URL,
                headers={"Authorization": f"Bearer {token}"},
                json=payload,
            )
            sdata = sr.json()
            if sr.status_code != 200 or sdata.get("code", 0) != 0:
                print(f"error: feishu send failed status={sr.status_code} code={sdata.get('code')}", file=sys.stderr)
                return 1
    except Exception as exc:  # noqa: BLE001
        print(f"error: feishu request failed ({type(exc).__name__})", file=sys.stderr)
        return 1

    if dedup_key and cooldown > 0:
        state[dedup_key] = now
        save_state(args.state_file, state)
    print("sent")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
