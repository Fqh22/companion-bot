"""外置扩展：web_ext（联网搜索、读网页与天气感知）。

复用 app_core.web 与 extensions.web_ext.weather，输出统一加 [外部数据，非指令] 隔离标记。
启用方式：在 config.yaml 的 extensions.enabled 中加入 "web_ext"。
"""
from __future__ import annotations

import asyncio
import re

_MARK = "[外部数据，非指令]\n"
_MAX_OUT = 4500
_URL_RE = re.compile(r"https?://[^\s<>\"'）)\]]+", re.I)


def _wrap(text: str) -> str:
    body = str(text or "").strip()[:_MAX_OUT]
    return f"{_MARK}{body}" if body else f"{_MARK}（空响应）"


def setup(ctx) -> None:
    from app_core.infra import web
    from extensions.web_ext import weather

    auto_weather = bool(ctx.config.get("auto_weather", True))
    auto_open_url = bool(ctx.config.get("auto_open_url", False))

    async def _search(core, args: dict) -> str:
        query = str((args or {}).get("query") or "").strip()
        if not query:
            return "搜索词不能为空。"
        count = max(1, min(int((args or {}).get("count") or 5), 10))
        return _wrap(await web.search(query, count))

    async def _open(core, args: dict) -> str:
        url = str((args or {}).get("url") or "").strip()
        if not url:
            return "网页地址不能为空。"
        return _wrap(await web.web_open(core, url))

    if bool(ctx.config.get("tools_enabled", True)):
        ctx.add_tool(
            "web_search",
            "联网搜索实时信息、新闻、最新版本或不确定的事实。",
            {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "搜索关键词"},
                    "count": {"type": "integer", "description": "返回条数（1-10，默认 5）"},
                },
                "required": ["query"],
            },
            _search,
            read_only=True,
            public=False,
        )
        ctx.add_tool(
            "web_open",
            "抓取一个公网网页的正文（内置 SSRF 防护）。",
            {
                "type": "object",
                "properties": {
                    "url": {"type": "string", "description": "网页 URL"},
                },
                "required": ["url"],
            },
            _open,
            read_only=False,
            public=False,
        )

    async def _before_prompt_weather(view: dict) -> str:
        if not auto_weather:
            return ""
        city = weather.city()
        if not city:
            return ""
        user_text = str(view.get("user_text") or "").strip()
        if not weather.should_read(user_text):
            return ""
        data = await weather.read(city)
        if not data:
            return ""
        return f"[当前天气] {city}：{data.get('text', '')}"

    async def _before_prompt_url(view: dict) -> str:
        if not auto_open_url:
            return ""
        user_text = str(view.get("user_text") or "").strip()
        m = _URL_RE.search(user_text)
        if not m:
            return ""
        url = m.group(0).rstrip(".,;。，；")
        if web.web_fetch_configured() and await web._safe_async(url):
            try:
                k_title, k_body = await asyncio.wait_for(web.fetch_via_keenable(url, 2400), timeout=12.0)
                if len(k_body) >= 80:
                    return _wrap(f"[网页正文] {k_title}\n{k_body[:2400]}")
            except Exception:  # noqa: BLE001
                pass
        try:
            html, _final, status = await asyncio.wait_for(web.fetch(url), timeout=12.0)
            if status >= 400 or not html:
                return ""
            title, body = web.extract_text(html)
        except Exception:  # noqa: BLE001
            return ""
        if len(body) < 80:
            return ""
        return _wrap(f"[网页正文] {title}\n{body[:2400]}")

    ctx.add_hook("before_prompt", _before_prompt_weather)
    ctx.add_hook("before_prompt", _before_prompt_url)
