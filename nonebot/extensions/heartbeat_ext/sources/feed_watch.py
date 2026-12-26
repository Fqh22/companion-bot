"""精选博客 / RSS 订阅信号源（feed_watch）：轻量并发抓取 RSS/Atom，共享阅读切面。"""
from __future__ import annotations

import asyncio
import datetime as dt
import email.utils
import ipaddress
import re
import urllib.parse
import xml.etree.ElementTree as ET

import httpx

from ..base import Signal

_BLOCKED_HOSTS = frozenset({"localhost", "localhost.localdomain"})
_TAG_RE = re.compile(r"<[^>]{1,120}>")


def _parse_pub_dt(raw: str | None) -> dt.datetime | None:
    s = str(raw or "").strip()
    if not s:
        return None
    try:
        parsed = email.utils.parsedate_to_datetime(s)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=dt.timezone.utc)
        return parsed.astimezone(dt.timezone.utc)
    except Exception:  # noqa: BLE001
        pass
    try:
        iso = s[:-1] + "+00:00" if s.endswith("Z") else s
        parsed = dt.datetime.fromisoformat(iso)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=dt.timezone.utc)
        return parsed.astimezone(dt.timezone.utc)
    except Exception:  # noqa: BLE001
        return None


def _local_tag(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].lower() if "}" in tag else tag.lower()


def _clean_xml_text(raw: str | None) -> str:
    if not raw:
        return ""
    s = _TAG_RE.sub(" ", raw)
    return re.sub(r"\s+", " ", s).strip()


def parse_feed_xml(xml_text: str, *, limit: int = 8) -> list[dict[str, str]]:
    """最小 RSS/Atom 解析器（标准库实现，零额外依赖）。"""
    items: list[dict[str, str]] = []
    try:
        root = ET.fromstring((xml_text or "").strip())
    except ET.ParseError:
        return items

    for elem in root.iter():
        kind = _local_tag(elem.tag)
        if kind not in ("item", "entry"):
            continue
        title = ""
        link = ""
        summary = ""
        pub = ""
        for child in list(elem):
            ctag = _local_tag(child.tag)
            if ctag == "title" and not title:
                title = _clean_xml_text(child.text)
            elif ctag == "link" and not link:
                link = str(child.attrib.get("href") or child.text or "").strip()
            elif ctag in ("description", "summary", "content") and not summary:
                summary = _clean_xml_text(child.text)
            elif ctag in ("pubdate", "published", "updated") and not pub:
                pub = str(child.text or "").strip()[:40]
        if title or link:
            items.append({
                "title": title[:140] or link[:120],
                "link": link[:300],
                "summary": summary[:400],
                "pub": pub,
            })
        if len(items) >= limit:
            break
    return items


def _is_safe_feed_url(url: str) -> bool:
    raw = str(url or "").strip()
    try:
        parsed = urllib.parse.urlsplit(raw)
    except ValueError:
        return False
    if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname:
        return False
    if parsed.username is not None or parsed.password is not None:
        return False
    host = parsed.hostname.strip().lower().strip("[]")
    if host in _BLOCKED_HOSTS or host.endswith(".localhost"):
        return False
    try:
        ip = ipaddress.ip_address(host)
        if ip.is_loopback or ip.is_private or ip.is_link_local or ip.is_reserved or ip.is_unspecified:
            return False
    except ValueError:
        pass
    return True


def _normalize_feeds(raw_feeds) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    if not isinstance(raw_feeds, list):
        return out
    for item in raw_feeds:
        if isinstance(item, dict):
            url = str(item.get("url") or "").strip()
            name = str(item.get("name") or "").strip()
        else:
            url = str(item or "").strip()
            name = ""
        if not url:
            continue
        if not name:
            name = (urllib.parse.urlsplit(url).hostname or url)[:40]
        out.append((name[:40], url))
    return out


class FeedWatchSource:
    name = "feed_watch"

    def __init__(self, cfg: dict, full_cfg: dict) -> None:
        del full_cfg
        self._cfg = dict(cfg or {})

    async def collect(
        self,
        state: dict,
        *,
        now: dt.datetime,
        force: bool = False,
    ) -> tuple[list[Signal], list[str]]:
        del state
        feeds = _normalize_feeds(self._cfg.get("feeds"))
        if not feeds:
            return [], []

        max_age_hours = max(1, int(self._cfg.get("max_age_hours", 72) or 72))
        per_feed_limit = max(1, min(10, int(self._cfg.get("per_feed_limit", 3) or 3)))
        timeout = float(self._cfg.get("timeout_seconds", 8.0) or 8.0)
        now_utc = now.astimezone(dt.timezone.utc) if now.tzinfo else now.replace(tzinfo=dt.timezone.utc)
        cutoff = now_utc - dt.timedelta(hours=max_age_hours)

        signals: list[Signal] = []
        errors: list[str] = []

        async with httpx.AsyncClient(timeout=timeout, follow_redirects=False) as client:
            async def _fetch_one(fname: str, furl: str) -> None:
                if not _is_safe_feed_url(furl):
                    errors.append(f"feed_watch({fname}): 不安全的订阅地址已拒绝")
                    return
                try:
                    resp = await client.get(
                        furl,
                        headers={"User-Agent": "companion-bot-heartbeat/1.0"},
                    )
                    resp.raise_for_status()
                except Exception as exc:  # noqa: BLE001
                    errors.append(f"feed_watch({fname}): {type(exc).__name__}")
                    return

                entries = parse_feed_xml(resp.text, limit=per_feed_limit * 2)
                added = 0
                for ent in entries:
                    pub_raw = ent.get("pub") or ""
                    pub_dt = _parse_pub_dt(pub_raw)
                    if not force and pub_dt is not None and pub_dt < cutoff:
                        continue
                    title = ent.get("title") or ""
                    link = ent.get("link") or ""
                    summary = ent.get("summary") or ""
                    ts_disp = pub_dt.astimezone(now.tzinfo).strftime("%Y-%m-%d %H:%M") if (pub_dt and now.tzinfo) else (
                        pub_dt.strftime("%Y-%m-%d %H:%M") if pub_dt else pub_raw[:16]
                    )
                    signals.append(
                        Signal(
                            id=f"feed:{fname}:{link or title}",
                            source="feed_watch",
                            title=f"[{fname}] {title}",
                            summary=summary,
                            ts=ts_disp,
                            url=link,
                            urgency="low",
                        )
                    )
                    added += 1
                    if added >= per_feed_limit:
                        break

            await asyncio.gather(*[_fetch_one(n, u) for n, u in feeds])
        return signals, errors
