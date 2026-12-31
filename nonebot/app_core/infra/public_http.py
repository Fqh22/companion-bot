"""[infra] 匿名公网 HTTP 下载，逐跳校验并在建连时检查实际地址。"""
from __future__ import annotations

import asyncio
import ipaddress
import socket
from urllib.parse import urljoin, urlparse

import httpx

from app_core.infra import http_client

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0 Safari/537.36")
SAFE_PORTS = {80, 443, 8080, 8443}
MAX_REDIRECTS = 3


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
                      follow_redirects=False, trust_env=False, headers={"User-Agent": UA},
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
        if not ip.is_global or ip.is_multicast or ip.is_reserved:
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
        if (u.scheme not in ("http", "https") or not u.hostname or u.username is not None
                or u.port == 0 or "\\" in url or any(ord(c) <= 32 or ord(c) == 127 for c in url)):
            return False
        port = u.port or (443 if u.scheme == "https" else 80)
        if port not in SAFE_PORTS:
            return False
        return bool(_resolve_global_ips(u.hostname, port))
    except Exception:
        return False


async def _safe_async(url: str) -> bool:
    """异步 SSRF 校验：把 DNS 解析放到线程池，避免慢 DNS 阻塞事件循环。"""
    return await asyncio.to_thread(_safe, url)


async def download_media(url: str, *, limit: int, timeout: float = 20.0) -> tuple[bytes, str]:
    """匿名读取公网媒体，逐块限量。不向下载地址转发生成服务的认证头。"""
    for _ in range(MAX_REDIRECTS + 1):
        if not await _safe_async(url):
            raise ValueError("媒体地址不可访问")
        async with _http().stream("GET", url, timeout=timeout) as response:
            if response.is_redirect and response.headers.get("location"):
                url = urljoin(str(response.url), response.headers["location"])
                continue
            response.raise_for_status()
            length = response.headers.get("content-length", "")
            if length.isdecimal() and int(length) > limit:
                raise ValueError("媒体大小超限")
            data = bytearray()
            async for chunk in response.aiter_bytes(65536):
                if len(data) + len(chunk) > limit:
                    raise ValueError("媒体大小超限")
                data.extend(chunk)
            return bytes(data), response.headers.get("content-type", "")
    raise ValueError("媒体地址重定向过多")
