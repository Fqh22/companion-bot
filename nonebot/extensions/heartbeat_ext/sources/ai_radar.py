"""AI 圈动态信号源：零代理海外一手实时源（OpenRouter / 官方 RSS / HN）+ 定时低频国内精搜 + 可选仓库 Release。"""
from __future__ import annotations

import asyncio
import datetime as dt
import email.utils
import hashlib
import json
import re
import xml.etree.ElementTree as ET

import httpx

from ..base import Signal
from .github_source import gh_get

_BAD_SEARCH_PREFIXES = ("搜索失败", "没搜到", "搜索词为空")
_HM_RE = re.compile(r"^(\d{1,2}):(\d{2})$")
_TAG_RE = re.compile(r"<[^>]{1,120}>")
_CST = dt.timezone(dt.timedelta(hours=8))

_OPENROUTER_URL = "https://openrouter.ai/api/v1/models"
_HN_FRONT_URL = "https://hn.algolia.com/api/v1/search?tags=front_page&hitsPerPage=30"
_HN_FRESH_DEAL_URL = (
    "https://hn.algolia.com/api/v1/search_by_date"
    "?tags=story&hitsPerPage=60&numericFilters=points%3E%3D10"
)

_DEFAULT_FEEDS: list[tuple[str, str]] = [
    ("OpenAI", "https://openai.com/news/rss.xml"),
    ("DeepMind", "https://deepmind.google/blog/rss.xml"),
    ("Google AI", "https://blog.google/technology/ai/rss/"),
    ("Simon Willison", "https://simonwillison.net/atom/everything/"),
]

_MAJOR_OR_PREFIXES = (
    "openai/",
    "anthropic/",
    "google/",
    "deepseek/",
    "qwen/",
    "meta-llama/",
    "x-ai/",
    "z-ai/",
    "moonshotai/",
    "minimax/",
    "mistralai/",
    "bytedance-seed/",
)

_AI_TITLE_RE = re.compile(
    r"openai|gpt|claude|anthropic|gemini|deepmind|deepseek|qwen|llm|\bai\b|"
    r"openrouter|cursor|copilot|llama|mistral|kimi|glm|grok|hugging|"
    r"diffusion|agent|weights|benchmark|pricing|free\s*tier|api",
    re.I,
)

_DEAL_TITLE_RE = re.compile(
    r"\bfree\b|credit|credits|promo|coupon|discount|price|pricing|cheaper|"
    r"trial|grant|giveaway|bonus|\$0|zero[- ]cost|subsidy|voucher|quota",
    re.I,
)


def _parse_hm(text: str) -> int | None:
    m = _HM_RE.fullmatch(str(text or "").strip())
    if not m:
        return None
    hh, mm = int(m.group(1)), int(m.group(2))
    if 0 <= hh < 24 and 0 <= mm < 60:
        return hh * 60 + mm
    return None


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


def _is_free_model(model: dict) -> bool:
    mid = str(model.get("id") or "").lower()
    if mid.endswith(":free"):
        return True
    pricing = model.get("pricing")
    if not isinstance(pricing, dict) or not pricing:
        return False
    try:
        prompt_p = float(pricing.get("prompt"))
        comp_p = float(pricing.get("completion"))
        return prompt_p == 0.0 and comp_p == 0.0
    except (TypeError, ValueError):
        return False


def _default_queries(now: dt.datetime) -> list[tuple[str, str]]:
    ym = f"{now.year}年{now.month}月"
    return [
        ("国内大模型发布", f"{ym} 国产大模型 最新发布 升级 DeepSeek Qwen 通义千问 智谱 GLM Kimi 豆包 混元"),
        ("限时免费与降价", f"{ym} AI 大模型 API 限时免费 降价 开发者活动 免费模型 阿里云 火山引擎 腾讯 硅基流动"),
    ]


async def _collect_openrouter(
    now_utc: dt.datetime,
    *,
    max_age_hours: int = 48,
    free_age_hours: int = 72,
) -> tuple[list[Signal], list[str]]:
    from app_core import web

    try:
        body, _, status = await web.fetch(_OPENROUTER_URL)
        if status != 200 or not body:
            return [], [f"ai_radar.openrouter: HTTP{status}"]
        payload = json.loads(body)
        models = payload.get("data") or []
    except Exception as exc:  # noqa: BLE001
        return [], [f"ai_radar.openrouter: {type(exc).__name__}"]

    now_ts = now_utc.timestamp()
    free_cutoff = now_ts - free_age_hours * 3600
    new_cutoff = now_ts - max_age_hours * 3600

    free_hits: list[tuple[float, Signal]] = []
    frontier_hits: list[tuple[float, Signal]] = []
    seen_ids: set[str] = set()

    for m in models:
        if not isinstance(m, dict):
            continue
        mid = str(m.get("id") or "").strip()
        if not mid or mid in seen_ids:
            continue
        created_raw = m.get("created")
        try:
            created_ts = float(created_raw)
        except (TypeError, ValueError):
            continue
        name = str(m.get("name") or mid).strip()
        ctx_len = m.get("context_length") or "?"
        created_label = dt.datetime.fromtimestamp(created_ts, tz=_CST).strftime("%m-%d %H:%M")
        url = f"https://openrouter.ai/{mid}"

        if _is_free_model(m) and created_ts >= free_cutoff:
            seen_ids.add(mid)
            free_hits.append((
                created_ts,
                Signal(
                    id=f"ai_radar:or_free:{mid}",
                    source="ai_radar",
                    title=f"[免费模型] {name}",
                    summary=f"OpenRouter 新上架免费模型 {mid}，上下文 {ctx_len}，prompt/completion=$0",
                    ts=created_label,
                    url=url,
                    urgency="high",
                ),
            ))
        elif mid.lower().startswith(_MAJOR_OR_PREFIXES) and created_ts >= new_cutoff:
            seen_ids.add(mid)
            pricing = m.get("pricing") or {}
            prompt_p = pricing.get("prompt", "?")
            comp_p = pricing.get("completion", "?")
            frontier_hits.append((
                created_ts,
                Signal(
                    id=f"ai_radar:or_new:{mid}",
                    source="ai_radar",
                    title=f"[新模型上架] {name}",
                    summary=f"OpenRouter 新上架 {mid}，上下文 {ctx_len}，价格 prompt={prompt_p}/completion={comp_p}",
                    ts=created_label,
                    url=url,
                ),
            ))

    free_hits.sort(key=lambda pair: pair[0], reverse=True)
    frontier_hits.sort(key=lambda pair: pair[0], reverse=True)
    picked = [s for _, s in free_hits[:4]] + [s for _, s in frontier_hits[:4]]
    return picked[:6], []


def _hn_created_ts(hit: dict) -> float:
    created_i = hit.get("created_at_i")
    try:
        return float(created_i)
    except (TypeError, ValueError):
        parsed = _parse_pub_dt(hit.get("created_at"))
        return parsed.timestamp() if parsed else 0.0


async def _collect_hn(
    now_utc: dt.datetime,
    *,
    max_age_hours: int = 48,
    min_points: int = 150,
    deal_min_points: int = 10,
    deal_max_age_hours: int = 24,
) -> tuple[list[Signal], list[str]]:
    from app_core import web

    async def _fetch_hits(label: str, url: str) -> tuple[list[dict], str]:
        try:
            body, _, status = await web.fetch(url)
            if status != 200 or not body:
                return [], f"ai_radar.hn({label}): HTTP{status}"
            payload = json.loads(body)
            return list(payload.get("hits") or []), ""
        except Exception as exc:  # noqa: BLE001
            return [], f"ai_radar.hn({label}): {type(exc).__name__}"

    (front_hits, err_front), (deal_hits, err_deal) = await asyncio.gather(
        _fetch_hits("front", _HN_FRONT_URL),
        _fetch_hits("deal", _HN_FRESH_DEAL_URL),
    )
    errors = [e for e in (err_front, err_deal) if e]

    now_ts = now_utc.timestamp()
    deal_cutoff = now_ts - deal_max_age_hours * 3600
    hot_cutoff = now_ts - max_age_hours * 3600
    seen_oids: set[str] = set()

    # 通道 2：低赞鲜羊毛（趁还没被刷上热榜/修复前早发现）
    deal_matched: list[tuple[float, Signal]] = []
    for h in deal_hits:
        if not isinstance(h, dict):
            continue
        title = str(h.get("title") or "").strip()
        if not title or not (_AI_TITLE_RE.search(title) and _DEAL_TITLE_RE.search(title)):
            continue
        pts = int(h.get("points") or 0)
        if pts < deal_min_points:
            continue
        created_ts = _hn_created_ts(h)
        if created_ts and created_ts < deal_cutoff:
            continue
        oid = str(h.get("objectID") or "").strip()
        if not oid or oid in seen_oids:
            continue
        seen_oids.add(oid)
        num_comments = int(h.get("num_comments") or 0)
        url = str(h.get("url") or f"https://news.ycombinator.com/item?id={oid}").strip()
        created_label = (
            dt.datetime.fromtimestamp(created_ts, tz=_CST).strftime("%m-%d %H:%M")
            if created_ts
            else ""
        )
        deal_matched.append((
            created_ts,
            Signal(
                id=f"ai_radar:hn:{oid}",
                source="ai_radar",
                title=f"[HN 鲜羊毛 {pts}赞] {title}",
                summary=f"Hacker News 近期低赞AI优惠/免费线索（{pts} 赞 / {num_comments} 评，趁早核实）",
                ts=created_label,
                url=url,
                urgency="high",
            ),
        ))
    deal_matched.sort(key=lambda pair: pair[0], reverse=True)

    # 通道 1：首页高赞 AI 热帖（重磅发布与行业大新闻）
    hot_matched: list[tuple[int, Signal]] = []
    for h in front_hits:
        if not isinstance(h, dict):
            continue
        title = str(h.get("title") or "").strip()
        if not title or not _AI_TITLE_RE.search(title):
            continue
        pts = int(h.get("points") or 0)
        if pts < min_points:
            continue
        created_ts = _hn_created_ts(h)
        if created_ts and created_ts < hot_cutoff:
            continue
        oid = str(h.get("objectID") or "").strip()
        if not oid or oid in seen_oids:
            continue
        seen_oids.add(oid)
        num_comments = int(h.get("num_comments") or 0)
        url = str(h.get("url") or f"https://news.ycombinator.com/item?id={oid}").strip()
        created_label = (
            dt.datetime.fromtimestamp(created_ts, tz=_CST).strftime("%m-%d %H:%M")
            if created_ts
            else ""
        )
        hot_matched.append((
            pts,
            Signal(
                id=f"ai_radar:hn:{oid}",
                source="ai_radar",
                title=f"[HN {pts}赞] {title}",
                summary=f"Hacker News 首页热帖（{pts} 赞 / {num_comments} 评）",
                ts=created_label,
                url=url,
            ),
        ))
    hot_matched.sort(key=lambda pair: pair[0], reverse=True)

    combined = [s for _, s in deal_matched[:4]] + [s for _, s in hot_matched[:4]]
    return combined[:6], errors


async def _collect_feeds(
    feed_specs: list[tuple[str, str]],
    now_utc: dt.datetime,
    *,
    max_age_hours: int = 48,
) -> tuple[list[Signal], list[str]]:
    from app_core import web

    cutoff = now_utc - dt.timedelta(hours=max_age_hours)

    async def _one(label: str, url: str) -> tuple[list[Signal], list[str]]:
        try:
            body, _, status = await web.fetch(url)
            if status != 200 or not body:
                return [], [f"ai_radar.feed({label or 'rss'}): HTTP{status}"]
        except Exception as exc:  # noqa: BLE001
            return [], [f"ai_radar.feed({label or 'rss'}): {type(exc).__name__}"]

        entries = parse_feed_xml(body, limit=6)
        if not entries:
            return [], []

        has_any_date = any(_parse_pub_dt(e["pub"]) is not None for e in entries)
        kept: list[tuple[float, Signal]] = []
        for entry in entries:
            pub_dt = _parse_pub_dt(entry["pub"])
            if has_any_date:
                if pub_dt is None or pub_dt < cutoff:
                    continue
                sort_ts = pub_dt.timestamp()
                ts_label = pub_dt.astimezone(_CST).strftime("%m-%d %H:%M")
            else:
                sort_ts = 0.0
                ts_label = entry["pub"]
            key = hashlib.sha1((entry["link"] or entry["title"]).encode("utf-8")).hexdigest()[:12]
            title = f"[{label}] {entry['title']}" if label else entry["title"]
            kept.append((
                sort_ts,
                Signal(
                    id=f"ai_radar:feed:{key}",
                    source="ai_radar",
                    title=title,
                    summary=entry["summary"] or "官方博客更新",
                    ts=ts_label,
                    url=entry["link"],
                ),
            ))
            if not has_any_date and len(kept) >= 2:
                break

        kept.sort(key=lambda pair: pair[0], reverse=True)
        return [s for _, s in kept[:3]], []

    results = await asyncio.gather(*(_one(lbl, u) for lbl, u in feed_specs))
    sigs: list[Signal] = []
    errs: list[str] = []
    for s_list, e_list in results:
        sigs.extend(s_list)
        errs.extend(e_list)
    return sigs, errs


class AiRadarSource:
    name = "ai_radar"

    def __init__(self, cfg: dict, full_cfg: dict) -> None:
        del full_cfg
        self._cfg = dict(cfg or {})

    async def _collect_web(
        self,
        state: dict,
        now: dt.datetime,
        force: bool,
    ) -> tuple[list[Signal], list[str]]:
        slots = [str(s).strip() for s in (self._cfg.get("slots") or ["12:30", "19:30"]) if str(s).strip()]
        window_min = max(10, int(self._cfg.get("slot_window_minutes", 90) or 90))
        done_keys = set(state.get("ai_radar_slots_done") or [])

        active = _find_active_slot(now, slots, window_min, done_keys)
        if not (force or active is not None):
            return [], []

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

        signals: list[Signal] = []
        errors: list[str] = []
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
        return signals, errors

    async def _collect_repos(self, now_utc: dt.datetime) -> tuple[list[Signal], list[str]]:
        watch_repos = [
            str(r).strip().strip("/")
            for r in (self._cfg.get("watch_repos") or [])
            if "/" in str(r or "")
        ]
        if not watch_repos:
            return [], []

        from app_core.kernel import keys

        token = str(keys.get("github") or "").strip()
        bases = [str(b).strip() for b in (self._cfg.get("api_bases") or ["https://api.github.com"]) if str(b).strip()]
        rel_since = (now_utc - dt.timedelta(hours=48)).strftime("%Y-%m-%dT%H:%M:%SZ")
        signals: list[Signal] = []
        errors: list[str] = []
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

    async def collect(
        self,
        state: dict,
        *,
        now: dt.datetime,
        force: bool = False,
    ) -> tuple[list[Signal], list[str]]:
        now_utc = now.astimezone(dt.timezone.utc) if now.tzinfo else now.replace(tzinfo=_CST).astimezone(dt.timezone.utc)
        max_age_hours = max(6, int(self._cfg.get("max_age_hours", 48) or 48))
        free_age_hours = max(12, int(self._cfg.get("free_age_hours", 72) or 72))
        hn_min_points = max(20, int(self._cfg.get("hn_min_points", 150) or 150))

        tasks = [self._collect_web(state, now, force)]
        if bool(self._cfg.get("openrouter_enabled", True)):
            tasks.append(
                _collect_openrouter(now_utc, max_age_hours=max_age_hours, free_age_hours=free_age_hours)
            )
        if bool(self._cfg.get("hn_enabled", True)):
            deal_min = max(3, int(self._cfg.get("hn_deal_min_points", 10) or 10))
            tasks.append(
                _collect_hn(
                    now_utc,
                    max_age_hours=max_age_hours,
                    min_points=hn_min_points,
                    deal_min_points=deal_min,
                )
            )

        feed_specs: list[tuple[str, str]] = []
        seen_urls: set[str] = set()
        if bool(self._cfg.get("builtin_feeds", True)):
            for lbl, u in _DEFAULT_FEEDS:
                feed_specs.append((lbl, u))
                seen_urls.add(u)
        for raw_u in (self._cfg.get("feeds") or [])[:8]:
            u = str(raw_u).strip()
            if u and u not in seen_urls:
                feed_specs.append(("", u))
                seen_urls.add(u)
        if feed_specs:
            tasks.append(_collect_feeds(feed_specs, now_utc, max_age_hours=max_age_hours))

        if self._cfg.get("watch_repos"):
            tasks.append(self._collect_repos(now_utc))

        results = await asyncio.gather(*tasks)
        signals: list[Signal] = []
        errors: list[str] = []
        for s_list, e_list in results:
            signals.extend(s_list)
            errors.extend(e_list)
        return signals, errors
