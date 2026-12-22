"""AI 圈动态信号源：定时低频联网搜大模型发布与优惠白嫖 + 可选 RSS/Atom 与关注仓库 Release。"""
from __future__ import annotations

import datetime as dt
import hashlib
import re
import xml.etree.ElementTree as ET

import httpx

from ..base import Signal
from .github_source import gh_get

_BAD_SEARCH_PREFIXES = ("搜索失败", "没搜到", "搜索词为空")
_HM_RE = re.compile(r"^(\d{1,2}):(\d{2})$")
_TAG_RE = re.compile(r"<[^>]{1,120}>")


def _parse_hm(text: str) -> int | None:
    m = _HM_RE.fullmatch(str(text or "").strip())
    if not m:
        return None
    hh, mm = int(m.group(1)), int(m.group(2))
    if 0 <= hh < 24 and 0 <= mm < 60:
        return hh * 60 + mm
    return None


def _find_active_slot(
    now: dt.datetime,
    slots: list[str],
    window_minutes: int,
    done_keys: set[str],
) -> tuple[str, str] | None:
    """返回 (slot_key, slot_label) 若当前落在未执行过的巡检窗口内，否则返回 None。"""
    day = now.strftime("%Y-%m-%d")
    now_min = now.hour * 60 + now.minute
    for raw in slots:
        slot = str(raw or "").strip()
        target = _parse_hm(slot)
        if target is None:
            continue
        elapsed = now_min - target
        if 0 <= elapsed < window_minutes:
            key = f"{day}@{slot}"
            if key not in done_keys:
                return key, slot
    return None


def _local_tag(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].lower() if "}" in tag else tag.lower()


def _clean_xml_text(raw: str | None) -> str:
    if not raw:
        return ""
    s = _TAG_RE.sub(" ", raw)
    return re.sub(r"\s+", " ", s).strip()


def parse_feed_xml(xml_text: str, *, limit: int = 5) -> list[dict[str, str]]:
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
                pub = str(child.text or "").strip()[:32]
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


def _default_queries(now: dt.datetime) -> list[tuple[str, str]]:
    ym = f"{now.year}年{now.month}月"
    return [
        ("大模型发布", f"{ym} 大模型 最新发布 新版本 OpenAI Gemini Claude DeepSeek Qwen 智谱 Kimi"),
        ("优惠与免费额度", f"{ym} AI 大模型 免费额度 优惠 降价 白嫖 活动 阿里云 火山引擎 腾讯 Google OpenRouter"),
    ]


class AiRadarSource:
    name = "ai_radar"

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
        signals: list[Signal] = []
        errors: list[str] = []

        # 1. 定时低频联网搜索（只在固定窗口或 force 预览时触发，避免烧额度）
        slots = [str(s).strip() for s in (self._cfg.get("slots") or ["12:30", "19:30"]) if str(s).strip()]
        window_min = max(10, int(self._cfg.get("slot_window_minutes", 90) or 90))
        done_keys = set(state.get("ai_radar_slots_done") or [])

        active = _find_active_slot(now, slots, window_min, done_keys)
        if force or active is not None:
            from app_core import web

            raw_queries = self._cfg.get("queries")
            if isinstance(raw_queries, list) and raw_queries:
                queries = [(f"主题{i}", str(q).strip()) for i, q in enumerate(raw_queries, 1) if str(q).strip()]
            else:
                queries = _default_queries(now)

            day = now.strftime("%Y-%m-%d")
            slot_tag = active[1].replace(":", "") if active is not None else "manual"
            if active is not None and not force:
                state.setdefault("_pending_ai_slots", []).append(active[0])

            for idx, (label, query) in enumerate(queries[:4], 1):
                try:
                    text = str(await web.search(query, count=5) or "").strip()
                except Exception as exc:  # noqa: BLE001
                    errors.append(f"ai_radar.web({label}): {type(exc).__name__}")
                    continue
                if not text or text.startswith(_BAD_SEARCH_PREFIXES):
                    continue
                signals.append(
                    Signal(
                        id=f"ai_radar:web:{day}:{slot_tag}:{idx}",
                        source="ai_radar",
                        title=f"AI圈动态（{label}）",
                        summary=text[:900],
                        ts=now.strftime("%m-%d %H:%M"),
                    )
                )

        # 2. 可选零 Token RSS/Atom 订阅（复用 app_core.web.fetch 保证 SSRF 防护）
        feeds = [str(u).strip() for u in (self._cfg.get("feeds") or []) if str(u).strip()]
        if feeds:
            from app_core import web

            for feed_url in feeds[:8]:
                try:
                    body, _, status = await web.fetch(feed_url)
                    if status != 200 or not body:
                        errors.append(f"ai_radar.feed: HTTP{status}")
                        continue
                    for entry in parse_feed_xml(body, limit=4):
                        key = hashlib.sha1((entry["link"] or entry["title"]).encode("utf-8")).hexdigest()[:12]
                        signals.append(
                            Signal(
                                id=f"ai_radar:feed:{key}",
                                source="ai_radar",
                                title=entry["title"],
                                summary=entry["summary"] or "RSS 更新",
                                ts=entry["pub"],
                                url=entry["link"],
                            )
                        )
                except Exception as exc:  # noqa: BLE001
                    errors.append(f"ai_radar.feed: {type(exc).__name__}")

        # 3. 可选重点 GitHub 仓库 Release（复用 github token，无 token 则匿名只读）
        watch_repos = [
            str(r).strip().strip("/")
            for r in (self._cfg.get("watch_repos") or [])
            if "/" in str(r or "")
        ]
        if watch_repos:
            from app_core.kernel import keys

            token = str(keys.get("github") or "").strip()
            bases = [str(b).strip() for b in (self._cfg.get("api_bases") or ["https://api.github.com"]) if str(b).strip()]
            now_utc = now.astimezone(dt.timezone.utc) if now.tzinfo else now.replace(tzinfo=dt.timezone.utc)
            rel_since = (now_utc - dt.timedelta(hours=48)).strftime("%Y-%m-%dT%H:%M:%SZ")
            async with httpx.AsyncClient(timeout=8.0) as client:
                for repo in watch_repos[:8]:
                    try:
                        rel = await gh_get(client, f"/repos/{repo}/releases/latest", token, bases)
                    except httpx.HTTPStatusError as exc:
                        if exc.response.status_code == 404:
                            continue
                        errors.append(f"ai_radar.repo({repo}): HTTP{exc.response.status_code}")
                        continue
                    except Exception:  # noqa: BLE001
                        continue
                    if not isinstance(rel, dict):
                        continue
                    pub = str(rel.get("published_at") or "").strip()
                    tag = str(rel.get("tag_name") or "").strip()
                    if not pub or pub < rel_since or not tag:
                        continue
                    signals.append(
                        Signal(
                            id=f"ai_radar:release:{repo}:{tag}",
                            source="ai_radar",
                            title=f"{repo} 发布 {tag}",
                            summary=str(rel.get("body") or "").strip()[:300] or "新版本发布",
                            ts=pub[:16].replace("T", " "),
                            url=str(rel.get("html_url") or f"https://github.com/{repo}/releases"),
                        )
                    )

        return signals, errors
