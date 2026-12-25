"""精选博客 / RSS 订阅信号源（feed_watch）：轻量并发抓取 RSS/Atom，共享阅读切面。"""
from __future__ import annotations

import asyncio
import datetime as dt
import ipaddress
import urllib.parse

import httpx

from ..base import Signal
from .ai_radar import _parse_pub_dt, parse_feed_xml

_BLOCKED_HOSTS = frozenset({"localhost", "localhost.localdomain"})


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
