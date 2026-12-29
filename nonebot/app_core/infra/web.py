"""[orchestration] 网页学习：抓正文、清理、LLM 提炼要点。"""
from __future__ import annotations

import asyncio
import ipaddress
import re
import socket

from app_core.infra import http_client
from app_core import paths as _paths
from urllib.parse import urljoin, urlparse

from app_core.infra.provider_routes import service_route
import httpx

from app_core.infra.files import sanitize

# 全家桶能力挂在 chat/completions 上（tools 里声明 deepseek_web_search）
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0 Safari/537.36")
MAX_CHARS = 4000     # 返回给用户的正文上限
MAX_BYTES = 5_000_000  # 单个页面下载上限，防止把 3.7G 内存的机器打满
SAFE_PORTS = {80, 443, 8080, 8443}
MIN_DIGEST = 800     # 正文超过这个长度才值得让模型提炼
# 提炼时给模型的原文上限，比 MAX_CHARS 长，让提炼能多看一点上下文
DIGEST_CHARS = 6000

SYSTEM = (
    "你在帮一个长期陪伴型 AI 助手做「网页学习笔记」。"
    "读一篇网页正文，提炼真正值得长期记住的东西：有用的方法、结论、数据、可复用经验。"
    "跳过广告、导航、客套和时效性太强的内容。"
    "用中文 Markdown 输出，最多 6 条要点，每条一句话，总长 400 字以内。"
    "如果整篇没有值得长期保留的内容，只输出两个字：无。"
)


_client = None
_client_cls = None
_client_loop = None


async def _close_http() -> None:
    global _client, _client_cls, _client_loop
    c = _client
    _client = _client_cls = _client_loop = None
    if c is not None and hasattr(c, "aclose"):
        await c.aclose()


class _SafeBackend:
    """在 TCP 建连前再次解析并直连已校验的公网 IP，消除 DNS Rebinding TOCTOU。"""

    def __init__(self, inner) -> None:
        self._inner = inner

    def __getattr__(self, name: str):
        return getattr(self._inner, name)

    async def connect_tcp(self, host: str, port: int, timeout=None,
                          local_address=None, socket_options=None):
        ips = await asyncio.to_thread(_resolve_global_ips, host, int(port))
        if not ips:
            raise PermissionError(f"SSRF blocked: {host}")
        return await self._inner.connect_tcp(
            ips[0], port, timeout=timeout,
            local_address=local_address, socket_options=socket_options)


def _http() -> httpx.AsyncClient:
    """共享的抓取客户端：省掉每次 web_open 的 TLS 握手（约 100–200ms）。

    「类被替换就重建」是给测试留的口子：测试里 patch 了 httpx.AsyncClient
    之后，缓存必须失效，否则 mock 不生效。
    """
    global _client, _client_cls, _client_loop
    loop = asyncio.get_running_loop()
    cls = httpx.AsyncClient
    closed = getattr(_client, "is_closed", False) if _client is not None else True
    if _client is None or closed or cls is not _client_cls or _client_loop is not loop:
        # 不自动跟随：_safe 只校验了第一个 URL，自动跳转等于把
        # 「公网页面 302 到 127.0.0.1」的 SSRF 直接放行。重定向在 fetch 里逐跳校验。
        _client = cls(timeout=httpx.Timeout(25.0, connect=10.0),
                      follow_redirects=False, headers={"User-Agent": UA},
                      limits=httpx.Limits(max_connections=4,
                                          max_keepalive_connections=2))
        if cls is httpx.AsyncClient:
            pool = getattr(getattr(_client, "_transport", None), "_pool", None)
            backend = getattr(pool, "_network_backend", None) if pool is not None else None
            if backend is not None and not isinstance(backend, _SafeBackend):
                pool._network_backend = _SafeBackend(backend)
        _client_cls, _client_loop = cls, loop
        http_client.register_closer(_close_http)
    return _client


_TAG_RE = re.compile(r"<[^>]{1,80}>")
_SITE_RE = re.compile(
    r"(来源[:：]\s*[^\s|｜]{1,16}\s*|來源[:：]\s*[^\s|｜]{1,16}\s*"
    r"|責任編輯[:：]\s*[^\s|｜]{1,12}\s*|责任编辑[:：]\s*[^\s|｜]{1,12}\s*)")


def clean_summary(text: str, title: str = "") -> str:
    """清掉摘要里的 HTML、标题重复和站点模板。

    这些不是洁癖：模型读的就是这段摘要，标题符和站点名会被它当成正文，
    直接变成幻觉的原料。
    """
    s = _TAG_RE.sub("", text or "")
    s = (s.replace("&nbsp;", " ").replace("&amp;", "&")
         .replace("&quot;", '"').replace("&#39;", "'"))
    s = _SITE_RE.sub("", s)
    s = re.sub(r"\s+", " ", s).strip()
    s = re.sub(r"^[#\s｜|·\-—]+", "", s)
    # 开头的时间戳/作者行（新闻站点常见）：2026年09月28日13:59 | ...
    s = re.sub(r"^\d{4}年\d{1,2}月\d{1,2}日[\d:：\s|｜·\-]*", "", s)
    s = re.sub(r"^\d{4}-\d{2}-\d{2}[\d:：\s|｜·\-]*", "", s)
    t = re.sub(r"\s+", "", title or "")
    if len(t) >= 6 and re.sub(r"\s+", "", s).startswith(t[:6]):
        s = s[len(t):].lstrip(" #：:｜|·-—")
    return s[:240]


async def search_via_model(query: str, timeout: float = 30.0) -> str:
    """全家桶搜索（2026-11-13 上线）：服务端完成检索 + 引用，返回模型消化后的答案。

    和 search() 的区别：那个要自己清 HTML、去站点模板、截 240 字——清理逻辑
    本质是在补偿「拿到的是脏摘要」。这里服务端已经消化过，直接给结论。

    代价：模型会把结果再总结一遍（二手），且不快（10-20 秒）。
    所以只在「预搜索」用，不走每轮。
    """
    q = (query or "").strip()
    if len(q) > 2000:
        q = q[:350] + "\n…\n" + q[-1600:]
    if not q:
        return ""
    try:
        import time as _time
        t0 = _time.perf_counter()
        route = service_route("search_model")
        model = "deepseek-flash"
        r = await http_client.request(
            "POST", route.api,
            headers=route.headers({"Content-Type": "application/json"}),
            json={"model": model,
                  "messages": [{"role": "user", "content": q}],
                  "tools": [{"type": "deepseek_web_search"}]},
            timeout=timeout, retries=1,
        )
        j = r.json()
        await http_client.record_usage(
            _paths.CHAT_DB, model, j.get("usage"),
            int((_time.perf_counter() - t0) * 1000), "search_model")
    except Exception as e:  # noqa: BLE001
        return "搜索失败：" + type(e).__name__
    msg = ((j.get("choices") or [{}])[0].get("message") or {})
    text = (msg.get("content") or "").strip()
    # 引用：annotations 里是服务端抓到的来源，拼在正文后面供模型核对
    anns = msg.get("annotations") or []
    refs = []
    for a in anns[:5]:
        if isinstance(a, dict):
            u = a.get("url") or a.get("source") or ""
            t = a.get("title") or ""
            if u or t:
                refs.append((t or u)[:40] + (" <" + u + ">" if u else ""))
    if refs:
        sources = "\n\n来源：" + "；".join(refs)
        return text[:max(300, 1200 - len(sources))] + sources
    return text[:1200]


async def search(query: str, count: int = 5) -> str:
    """联网搜索：支持 Keenable /v1/search、百炼 enable_search 与 DeepSeek /v1/tools/search。"""
    q = (query or "").strip()[:128]
    if not q:
        return "搜索词为空"
    count = max(1, min(int(count or 5), 10))
    try:
        route = service_route("search")
        if "keenable.ai" in route.api.lower():
            r = await http_client.request(
                "POST", route.api,
                headers=route.headers({"Content-Type": "application/json"}),
                json={"query": q, "max_results": count},
                timeout=25.0, retries=1,
            )
            data = r.json() or {}
        elif route.api.rstrip("/").endswith("/chat/completions") or route.model:
            r = await http_client.request(
                "POST", route.api,
                headers=route.headers({"Content-Type": "application/json"}),
                json={
                    "model": route.model or "qwen3.8-flash",
                    "messages": [
                        {"role": "system", "content": "基于联网搜索结果，直接用中文短句列出最关键的事实要点（尽量附出处或日期）。不写开场白和总结，不要编造。"},
                        {"role": "user", "content": f"检索：{q}（最多 {count} 条精炼要点）"},
                    ],
                    "max_tokens": 400,
                    "enable_search": True,
                    "search_options": {"forced_search": True, "search_strategy": "turbo"},
                    "enable_thinking": False,
                },
                timeout=25.0, retries=1,
            )
            data = r.json() or {}
            text = str((((data.get("choices") or [{}])[0].get("message") or {}).get("content") or "")).strip()
            if not text:
                return f"没搜到「{q}」的结果"
            return "搜索结果：\n" + text[:2500]
        else:
            r = await http_client.request(
                "POST", route.api,
                headers=route.headers({"Content-Type": "application/json"}),
                json={"query": q, "count": count, "need_content": False},
                timeout=25.0, retries=1,
            )
            data = r.json()
    except Exception as e:  # noqa: BLE001
        return f"搜索失败（{type(e).__name__}）"

    results = data.get("results") or []
    if not results:
        return f"没搜到「{q}」的结果"
    lines = []
    for i, it in enumerate(results[:count], 1):
        title = (it.get("title") or "").strip()
        url = it.get("url") or ""
        summary = clean_summary(
            it.get("summary") or it.get("snippet") or "", title)
        date = (it.get("date") or it.get("published_at") or "")[:10]
        tail = f"（{date}）" if date else ""
        lines.append(f"{i}. {title}{tail}\n   {summary}\n   {url}")
    return "搜索结果：\n" + "\n\n".join(lines)


def web_fetch_configured() -> bool:
    """仅在配置显式填写 provider_routes.web_fetch 时启用云端抓取。"""
    from app_core import config

    opt = ((config.load().get("provider_routes") or {}).get("web_fetch") or {})
    return bool(str(opt.get("api") or "").strip() or str(opt.get("key_ref") or "").strip())


async def fetch_via_keenable(url: str, max_chars: int = MAX_CHARS) -> tuple[str, str]:
    """调用 Keenable POST /v1/fetch 提取干净 Markdown 正文；失败返回 ('', '')。"""
    try:
        route = service_route("web_fetch")
        if not route.key() or "keenable.ai" not in route.api.lower():
            return "", ""
        r = await http_client.request(
            "POST", route.api,
            headers=route.headers({"Content-Type": "application/json"}),
            json={"urls": [url], "content": {"max_chars": int(max_chars)}},
            timeout=25.0, retries=1,
        )
        data = r.json() or {}
        results = data.get("results") or []
        it = results[0] if results and isinstance(results[0], dict) else {}
        if it.get("status") != "ok":
            return "", ""
        title = sanitize(str(it.get("title") or "")[:100])
        body = sanitize(str(it.get("content") or "").strip())
        return title, body
    except Exception:  # noqa: BLE001
        return "", ""


def _resolve_global_ips(hostname: str, port: int) -> list[str]:
    """解析域名并校验全部返回 IP 均为公网地址；任一不合法或异常返回空列表。"""
    try:
        infos = socket.getaddrinfo(hostname, port, proto=socket.IPPROTO_TCP)
    except Exception:
        return []
    if not infos:
        return []
    out: list[str] = []
    seen: set[str] = set()
    for info in infos:
        addr = str(info[4][0]).split("%")[0]
        try:
            ip = ipaddress.ip_address(addr)
        except ValueError:
            return []
        if not ip.is_global:
            return []
        if addr not in seen:
            seen.add(addr)
            out.append(addr)
    return out


def _safe(url: str) -> bool:
    """SSRF 防护：只允许公网 http(s)。

    光挡 localhost/127.0.0.1 不够——云主机上的 169.254.169.254 是元数据接口，
    10./192.168./172.16. 是内网。这里把域名解析出的**所有**地址都检查一遍，
    顺带挡掉 DNS rebinding（解析到内网就拒绝）。
    """
    try:
        u = urlparse(url)
        if u.scheme not in ("http", "https") or not u.hostname:
            return False
        port = u.port or (443 if u.scheme == "https" else 80)
        if port not in SAFE_PORTS:
            return False
        return bool(_resolve_global_ips(u.hostname, port))
    except Exception:
        return False


async def _safe_async(url: str) -> bool:
    """异步 SSRF 校验：把 DNS 解析放到线程池，避免慢 DNS 阻塞事件循环。"""
    try:
        u = urlparse(url)
        if u.scheme not in ("http", "https") or not u.hostname:
            return False
        port = u.port or (443 if u.scheme == "https" else 80)
        if port not in SAFE_PORTS:
            return False
        return bool(await asyncio.to_thread(_resolve_global_ips, u.hostname, port))
    except Exception:
        return False


def extract_text(html: str) -> tuple[str, str]:
    title = ""
    m = re.search(r"<title[^>]*>(.*?)</title>", html, re.I | re.S)
    if m:
        title = re.sub(r"\s+", " ", m.group(1)).strip()[:100]
    body = re.sub(r"(?is)<(script|style|nav|footer|header|aside)[^>]*>.*?</\1>", " ", html)
    body = re.sub(r"(?is)<br\s*/?>", "\n", body)
    body = re.sub(r"(?is)</p>", "\n", body)
    body = re.sub(r"(?s)<[^>]+>", " ", body)
    body = re.sub(r"&nbsp;", " ", body)
    body = re.sub(r"&amp;", "&", body)
    body = re.sub(r"&lt;", "<", body)
    body = re.sub(r"&gt;", ">", body)
    body = re.sub(r"[ \t]+", " ", body)
    body = re.sub(r"\n\s*\n+", "\n", body)
    # 网页同样可能藏隐形指令，进上下文前先剥掉
    return sanitize(title), sanitize(body.strip())


MAX_REDIRECTS = 3


async def fetch(url: str) -> tuple[str, str, int]:
    """抓一页。重定向逐跳校验，不把「跳到内网」交给 httpx 自动跟。

    之前 follow_redirects=True + 只校验首跳，公网页面 302 到
    127.0.0.1 / 169.254.169.254 就能绕过 SSRF 防护；这里做逐跳校验。
    """
    c = _http()
    cur = url
    for hop in range(MAX_REDIRECTS + 1):
        if not await _safe_async(cur):
            return "", cur, 403
        try:
            async with c.stream("GET", cur) as r:
                if r.status_code in (301, 302, 303, 307, 308):
                    if hop >= MAX_REDIRECTS:
                        return "", str(r.url), 403
                    loc = r.headers.get("location") or ""
                    if not loc:
                        return "", str(r.url), r.status_code
                    cur = urljoin(str(r.url), loc)
                    continue                      # 下一跳重新 _safe 后再发请求
                buf = bytearray()
                async for chunk in r.aiter_bytes():
                    buf.extend(chunk)
                    if len(buf) > MAX_BYTES:
                        return "", str(r.url), 413
                enc = r.encoding or "utf-8"
                return bytes(buf).decode(enc, "replace"), str(r.url), r.status_code
        except PermissionError:
            return "", cur, 403
    return "", cur, 403


async def web_open(core, url: str) -> str:
    url = (url or "").strip()
    if not re.match(r"^https?://", url, re.I):
        url = "https://" + url.lstrip("/")
    if not await _safe_async(url):
        return f"这个地址看起来不合法：{url[:80]}"
    if web_fetch_configured():
        k_title, k_text = await fetch_via_keenable(url, MAX_CHARS)
        if len(k_text) >= 80:
            return f"[标题] {k_title}\n[正文]\n{k_text[:MAX_CHARS]}"
    try:
        html, final, status = await fetch(url)
    except Exception as e:  # noqa: BLE001
        return f"打不开（{type(e).__name__}）"
    title, text = extract_text(html)
    if len(text) < 200:
        return f"页面几乎没抓到正文（{len(text)} 字，HTTP {status}），可能需要 JS 渲染"
    body = text[:MAX_CHARS]
    return f"[标题] {title}\n[正文]\n{body}"
