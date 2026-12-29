"""[infra] 统一外部 HTTP 传输底座：共享连接池、退避重试、错误摘要与模型用量记账。"""
from __future__ import annotations

import asyncio
import logging
import time
from pathlib import Path

import aiosqlite
import httpx

log = logging.getLogger("qqbot.http")

RETRY_STATUS = frozenset({408, 409, 425, 429, 500, 502, 503, 504})

_client = None
_client_cls = None
_client_loop = None
_closers: list = []


def register_closer(fn) -> None:
    """登记外部共享异步客户端的关闭回调，由 close_all() 统一回收。"""
    if fn not in _closers:
        _closers.append(fn)


def _retry_wait(resp: httpx.Response | None, backoff: float, attempt: int) -> float:
    if resp is not None and resp.status_code == 429:
        raw = resp.headers.get("retry-after")
        if raw is not None:
            try:
                return max(0.0, min(15.0, float(str(raw).strip())))
            except (TypeError, ValueError):
                pass
    return backoff * (attempt + 1)


def is_429(err: Exception) -> bool:
    return isinstance(err, httpx.HTTPStatusError) and err.response.status_code == 429


def is_retryable(err: Exception) -> bool:
    if isinstance(err, (httpx.ConnectError, httpx.ConnectTimeout, httpx.ReadTimeout,
                        httpx.WriteError, httpx.PoolTimeout, httpx.RemoteProtocolError)):
        return True
    if isinstance(err, httpx.HTTPStatusError):
        return err.response.status_code in RETRY_STATUS
    return False


def err_text(err: Exception) -> str:
    if isinstance(err, httpx.HTTPStatusError):
        body = (err.response.text or "")[:200].replace("\n", " ")
        return f"HTTP {err.response.status_code}: {body}"
    return f"{type(err).__name__}: {err}"


def client(*, timeout: float = 60.0) -> httpx.AsyncClient:
    """共享 httpx 客户端；检测到测试替换了 httpx.AsyncClient 时自动重建以保证 MockTransport 生效。"""
    global _client, _client_cls, _client_loop
    loop = asyncio.get_running_loop()
    cls = httpx.AsyncClient
    closed = getattr(_client, "is_closed", False) if _client is not None else True
    if _client is None or closed or _client_cls is not cls or _client_loop is not loop:
        _client = cls(
            timeout=httpx.Timeout(timeout, connect=10.0),
            limits=httpx.Limits(max_connections=12, max_keepalive_connections=6),
        )
        _client_cls, _client_loop = cls, loop
    return _client


async def close_all() -> None:
    global _client, _client_cls, _client_loop
    c = _client
    _client = _client_cls = _client_loop = None
    if c is not None and hasattr(c, "aclose"):
        try:
            await c.aclose()
        except Exception:  # noqa: BLE001
            pass
    for fn in list(_closers):
        try:
            res = fn()
            if asyncio.iscoroutine(res):
                await res
        except Exception:  # noqa: BLE001
            pass


async def request(
    method: str,
    url: str,
    *,
    headers: dict | None = None,
    json=None,
    data=None,
    files_fn=None,
    params: dict | None = None,
    timeout: float = 30.0,
    retries: int = 2,
    backoff: float = 1.0,
) -> httpx.Response:
    """统一执行 HTTP 请求并按 RETRY_STATUS/网络异常退避重试；失败后 raise_for_status。"""
    last_err: Exception | None = None
    for attempt in range(max(1, retries + 1)):
        opened = []
        files = None
        if files_fn is not None:
            files, opened = files_fn()
        try:
            c = client(timeout=timeout)
            kw: dict = {"timeout": timeout}
            if headers is not None:
                kw["headers"] = headers
            if json is not None:
                kw["json"] = json
            if data is not None:
                kw["data"] = data
            if files is not None:
                kw["files"] = files
            if params is not None:
                kw["params"] = params
            req_fn = getattr(c, "request", None)
            if req_fn is not None:
                r = await req_fn(method, url, **kw)
            else:
                r = await getattr(c, method.lower())(url, **kw)
            if r.status_code in RETRY_STATUS and attempt < retries:
                await asyncio.sleep(_retry_wait(r, backoff, attempt))
                continue
            r.raise_for_status()
            return r
        except Exception as exc:  # noqa: BLE001
            last_err = exc
            if is_retryable(exc) and attempt < retries:
                resp = getattr(exc, "response", None) if isinstance(exc, httpx.HTTPStatusError) else None
                await asyncio.sleep(_retry_wait(resp, backoff, attempt))
                continue
            raise
        finally:
            for fh in opened:
                try:
                    fh.close()
                except Exception:  # noqa: BLE001
                    pass
    assert last_err is not None
    raise last_err


async def record_usage(
    db: Path,
    model: str,
    usage: dict | None,
    latency_ms: int = 0,
    purpose: str = "",
    retry_429: int = 0,
) -> None:
    """统一写入 chat.db.usage，避免搜索/语音改写等旁路调用漏记账。"""
    if not usage:
        return
    pt = int(usage.get("prompt_tokens") or 0)
    ct = int(usage.get("completion_tokens") or 0)
    if not (pt or ct):
        return
    details = usage.get("prompt_tokens_details")
    cached = details.get("cached_tokens") if isinstance(details, dict) else 0
    hit = int(usage.get("prompt_cache_hit_tokens") or cached or 0)
    raw_miss = usage.get("prompt_cache_miss_tokens")
    miss = int(raw_miss) if raw_miss is not None else max(0, pt - hit)
    try:
        async with aiosqlite.connect(db, timeout=15) as conn:
            await conn.execute(
                "INSERT INTO usage(ts, model, prompt_tokens, completion_tokens, latency_ms,"
                " cache_hit, cache_miss, purpose, retry_429)"
                " VALUES (?,?,?,?,?,?,?,?,?)",
                (time.time(), model, pt, ct, int(latency_ms), hit, miss, purpose, int(retry_429)),
            )
            await conn.commit()
    except Exception as exc:  # noqa: BLE001
        log.debug("usage 记账失败（%s）：%s", purpose, exc)
