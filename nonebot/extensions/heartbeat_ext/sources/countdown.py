"""纯本地日期倒计时信号源（countdown）：零外网请求，支持订阅到期与重要日子提醒。"""
from __future__ import annotations

import datetime as dt
import re

from ..base import Signal

_DEFAULT_REMIND_DAYS = (7, 3, 1, 0)
_SLUG_RE = re.compile(r"[^A-Za-z0-9\u4e00-\u9fff_-]+")


def _parse_date(raw: str) -> dt.date | None:
    s = str(raw or "").strip()[:10]
    try:
        return dt.date.fromisoformat(s)
    except ValueError:
        return None


def _parse_remind_days(raw) -> set[int]:
    if not isinstance(raw, (list, tuple, set)):
        return set(_DEFAULT_REMIND_DAYS)
    out: set[int] = set()
    for x in raw:
        try:
            v = int(x)
            if 0 <= v <= 365:
                out.add(v)
        except (TypeError, ValueError):
            continue
    return out or set(_DEFAULT_REMIND_DAYS)


class CountdownSource:
    name = "countdown"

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
        today = now.date()
        items = self._cfg.get("items") or []
        if not isinstance(items, list):
            return [], ["countdown: items 须为列表"]

        signals: list[Signal] = []
        errors: list[str] = []
        for idx, raw in enumerate(items):
            if not isinstance(raw, dict):
                continue
            name = str(raw.get("name") or "").strip()[:80]
            date_str = str(raw.get("date") or "").strip()[:10]
            target = _parse_date(date_str)
            if not name or target is None:
                errors.append(f"countdown[{idx}]: 缺少合法 name 或 YYYY-MM-DD date")
                continue
            days_left = (target - today).days
            remind_days = _parse_remind_days(raw.get("remind_days"))
            if force:
                if not (0 <= days_left <= 30):
                    continue
            elif days_left not in remind_days:
                continue

            slug = _SLUG_RE.sub("-", name).strip("-")[:32] or f"item{idx}"
            note = str(raw.get("note") or "").strip()[:200]
            when_label = "就是今天" if days_left == 0 else f"还剩 {days_left} 天"
            summary = f"目标日期：{date_str}（{when_label}）"
            if note:
                summary += f"｜备注：{note}"
            signals.append(
                Signal(
                    id=f"countdown:{slug}:{date_str}:d{days_left}",
                    source="countdown",
                    title=f"倒计时：{name}（{when_label}）",
                    summary=summary,
                    ts=date_str,
                    urgency="high" if days_left <= 1 else "normal",
                )
            )
        return signals, errors
