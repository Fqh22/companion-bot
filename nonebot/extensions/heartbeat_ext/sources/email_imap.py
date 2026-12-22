"""只读 QQ 邮箱 IMAP 信号源：BODY.PEEK[] 不改未读状态 + 本地隐私过滤与脱敏。"""
from __future__ import annotations

import asyncio
import datetime as dt
import email
import email.header
import email.utils
import html
import imaplib
import re

from ..base import Signal

_DROP_SUBJECT_RE = re.compile(
    r"验证码|动态码|安全码|登录提醒|登录通知|异地登录|新设备登录|重置密码|找回密码|"
    r"verification\s*code|one[- ]?time\s*(?:pass)?code|sign[- ]?in\s*alert|"
    r"login\s*alert|reset\s*your\s*password|security\s*code|2fa\s*code|"
    r"限时特惠|满减|领券|大促|优惠券|抽奖|特价清仓|广告",
    re.I,
)

_DROP_BODY_OTP_RE = re.compile(
    r"(?:验证码|动态码|校验码|安全码|verification\s*code|one[- ]?time\s*code)"
    r".{0,24}\b\d{4,8}\b",
    re.I | re.S,
)

_REDACT_PATTERNS = [
    (re.compile(r"\b(?:sk|ghp|gho|ghu|ghs|github_pat|xoxb|xoxp)-[A-Za-z0-9_\-]{12,}\b"), "[已脱敏密钥]"),
    (re.compile(r"\b\d{16,19}\b"), "[已脱敏卡号/长号]"),
    (re.compile(r"(?<=验证码[：:\s])\d{4,8}"), "[已脱敏]"),
    (re.compile(r"(?<=code[:\s])\d{4,8}", re.I), "[已脱敏]"),
]

_HTML_STYLE_RE = re.compile(r"<(script|style)[^>]*>.*?</\1>", re.I | re.S)
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_SPACE_RE = re.compile(r"\s+")
_UIDVALIDITY_RE = re.compile(rb"UIDVALIDITY\s+(\d+)", re.I)


def _decode_header(raw: str | None) -> str:
    if not raw:
        return ""
    parts: list[str] = []
    for chunk, enc in email.header.decode_header(raw):
        if isinstance(chunk, bytes):
            try:
                parts.append(chunk.decode(enc or "utf-8", errors="replace"))
            except LookupError:
                parts.append(chunk.decode("utf-8", errors="replace"))
        else:
            parts.append(str(chunk))
    return _SPACE_RE.sub(" ", "".join(parts)).strip()


def _html_to_text(raw_html: str) -> str:
    s = _HTML_STYLE_RE.sub(" ", raw_html)
    s = _HTML_TAG_RE.sub(" ", s)
    s = html.unescape(s)
    return _SPACE_RE.sub(" ", s).strip()


def _extract_body(msg: email.message.Message) -> str:
    plain_parts: list[str] = []
    html_parts: list[str] = []
    if msg.is_multipart():
        for part in msg.walk():
            ctype = (part.get_content_type() or "").lower()
            disp = (part.get("Content-Disposition") or "").lower()
            if "attachment" in disp:
                continue
            payload = part.get_payload(decode=True)
            if not payload:
                continue
            charset = part.get_content_charset() or "utf-8"
            try:
                text = payload.decode(charset, errors="replace")
            except LookupError:
                text = payload.decode("utf-8", errors="replace")
            if ctype == "text/plain":
                plain_parts.append(text)
            elif ctype == "text/html":
                html_parts.append(text)
    else:
        payload = msg.get_payload(decode=True)
        if payload:
            charset = msg.get_content_charset() or "utf-8"
            try:
                text = payload.decode(charset, errors="replace")
            except LookupError:
                text = payload.decode("utf-8", errors="replace")
            if (msg.get_content_type() or "").lower() == "text/html":
                html_parts.append(text)
            else:
                plain_parts.append(text)

    if plain_parts:
        return _SPACE_RE.sub(" ", "\n".join(plain_parts)).strip()
    if html_parts:
        return _html_to_text("\n".join(html_parts))
    return ""


def filter_and_sanitize_email(
    subject: str,
    sender: str,
    body: str,
    date_str: str = "",
) -> dict[str, str] | None:
    """本地硬隐私过滤：命中验证码/告警/促销广告返回 None，其余做敏感串脱敏。"""
    subj = (subject or "").strip()
    snd = (sender or "").strip()
    txt = (body or "").strip()

    if _DROP_SUBJECT_RE.search(subj):
        return None
    if len(txt) < 400 and _DROP_BODY_OTP_RE.search(txt):
        return None

    for pat, repl in _REDACT_PATTERNS:
        subj = pat.sub(repl, subj)
        txt = pat.sub(repl, txt)

    return {
        "date": date_str,
        "from": snd[:100],
        "subject": subj[:140],
        "snippet": txt[:450],
    }


def _read_uidvalidity(conn: imaplib.IMAP4_SSL) -> str:
    try:
        typ, vals = conn.response("UIDVALIDITY")
        if typ and vals:
            for v in vals:
                if v is None:
                    continue
                raw = v if isinstance(v, bytes) else str(v).encode("ascii", errors="ignore")
                m = _UIDVALIDITY_RE.search(raw)
                if m:
                    return m.group(1).decode("ascii")
                s = raw.decode("ascii", errors="ignore").strip()
                if s.isdigit():
                    return s
    except Exception:  # noqa: BLE001
        pass
    return "0"


def _fetch_sync(
    email_addr: str,
    auth_code: str,
    *,
    imap_host: str,
    imap_port: int,
    cutoff_utc: dt.datetime,
    max_emails: int,
) -> tuple[list[Signal], list[str]]:
    signals: list[Signal] = []
    errors: list[str] = []
    since_imap = (cutoff_utc - dt.timedelta(days=1)).strftime("%d-%b-%Y")
    conn: imaplib.IMAP4_SSL | None = None
    try:
        conn = imaplib.IMAP4_SSL(imap_host, imap_port, timeout=12)
        conn.login(email_addr, auth_code)
        status, _ = conn.select("INBOX", readonly=True)
        if status != "OK":
            return [], ["email: 无法只读打开 INBOX"]

        uid_validity = _read_uidvalidity(conn)
        status, data = conn.uid("SEARCH", None, f'(SINCE "{since_imap}")')
        if status != "OK" or not data or not data[0]:
            return [], []

        uids = data[0].split()
        for uid_bytes in reversed(uids[-(max_emails * 3):]):
            if len(signals) >= max_emails:
                break
            status, fetched = conn.uid("FETCH", uid_bytes, "(BODY.PEEK[])")
            if status != "OK" or not fetched:
                continue
            raw_bytes = None
            for part in fetched:
                if isinstance(part, tuple) and len(part) >= 2 and isinstance(part[1], (bytes, bytearray)):
                    raw_bytes = bytes(part[1])
                    break
            if not raw_bytes:
                continue

            msg = email.message_from_bytes(raw_bytes)
            raw_date = msg.get("Date") or ""
            parsed_dt: dt.datetime | None = None
            try:
                parsed_dt = email.utils.parsedate_to_datetime(raw_date)
                if parsed_dt.tzinfo is None:
                    parsed_dt = parsed_dt.replace(tzinfo=dt.timezone.utc)
            except Exception:  # noqa: BLE001
                parsed_dt = None

            if parsed_dt and parsed_dt < cutoff_utc:
                continue

            subject = _decode_header(msg.get("Subject"))
            sender = _decode_header(msg.get("From"))
            body = _extract_body(msg)
            date_label = (
                parsed_dt.astimezone(dt.timezone(dt.timedelta(hours=8))).strftime("%m-%d %H:%M")
                if parsed_dt
                else raw_date[:20]
            )
            item = filter_and_sanitize_email(subject, sender, body, date_label)
            if item is None:
                continue

            uid_str = uid_bytes.decode("ascii", errors="ignore").strip() or "0"
            signals.append(
                Signal(
                    id=f"email:{uid_validity}:{uid_str}",
                    source="email",
                    title=item["subject"] or "(无主题)",
                    summary=f"发件人: {item['from']} | {item['snippet']}",
                    ts=item["date"],
                )
            )
    except Exception as exc:  # noqa: BLE001
        errors.append(f"email: {type(exc).__name__}")
    finally:
        if conn is not None:
            try:
                conn.logout()
            except Exception:  # noqa: BLE001
                pass
    return signals, errors


class EmailSource:
    name = "email"

    def __init__(self, cfg: dict, full_cfg: dict) -> None:
        self._cfg = dict(cfg or {})
        self._full_cfg = dict(full_cfg or {})

    def _resolve_creds(self) -> tuple[str, str]:
        from app_core.kernel import keys

        key_ref = str(self._cfg.get("key_ref") or "qqmail_imap").strip()
        auth_code = str(keys.get(key_ref) or "").strip()
        email_addr = str(self._cfg.get("email") or "").strip()
        if not email_addr:
            admin_uid = str((self._full_cfg.get("admin") or {}).get("user_id") or "").strip()
            if admin_uid and admin_uid.isdigit() and admin_uid != "0":
                email_addr = f"{admin_uid}@qq.com"
        return email_addr, auth_code

    async def collect(
        self,
        state: dict,
        *,
        now: dt.datetime,
        force: bool = False,
    ) -> tuple[list[Signal], list[str]]:
        del state
        email_addr, auth_code = self._resolve_creds()
        if not email_addr or not auth_code:
            return [], ["email: 未配置邮箱地址或 IMAP 授权码"]

        imap_host = str(self._cfg.get("imap_host") or "imap.qq.com").strip()
        imap_port = int(self._cfg.get("imap_port", 993) or 993)
        lookback = max(1, int(self._cfg.get("lookback_hours", 12) or 12))
        if force:
            lookback = max(lookback, 24)
        max_emails = max(1, min(30, int(self._cfg.get("max_emails", 15) or 15)))
        now_utc = now.astimezone(dt.timezone.utc) if now.tzinfo else now.replace(tzinfo=dt.timezone.utc)
        cutoff = now_utc - dt.timedelta(hours=lookback)
        return await asyncio.to_thread(
            _fetch_sync,
            email_addr,
            auth_code,
            imap_host=imap_host,
            imap_port=imap_port,
            cutoff_utc=cutoff,
            max_emails=max_emails,
        )
