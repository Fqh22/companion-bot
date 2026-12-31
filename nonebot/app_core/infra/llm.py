"""[infra] LLM 客户端：模型调用、重试、流式、用量记账。

从 chat.py 抽出来的原因：这是唯一和"编排"无关、且规则最独立的一块
（超时/重试/截断扩容/缓存计价/流式）。抽出来以后 chat.py 只剩编排。

不依赖 nonebot，也不依赖 ChatCore；DB 路径由构造参数传入，方便测试。
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from pathlib import Path

from app_core.infra import http_client
from app_core.kernel import keys
from app_core.infra.provider_routes import ModelRoute

import httpx

log = logging.getLogger("qqbot.llm")

RETRY_STATUS = set(http_client.RETRY_STATUS)
LLM_RETRIES = 2

_HTTP_TIMEOUT = None
_http_client = None
_http_cls = None
_http_loop = None


def deepseek_key() -> str:
    """旧运维探针的凭证入口。"""
    return keys.get("deepseek")


async def _close_http() -> None:
    global _http_client, _http_cls, _http_loop
    c = _http_client
    _http_client = _http_cls = _http_loop = None
    if c is not None and hasattr(c, "aclose"):
        await c.aclose()


def _http():
    """共享的 httpx 客户端：保留模块级接口供 MockTransport 测试直接 patch。"""
    global _http_client, _http_cls, _http_loop, _HTTP_TIMEOUT
    if _HTTP_TIMEOUT is None:
        _HTTP_TIMEOUT = httpx.Timeout(90.0, connect=10.0)
    loop = asyncio.get_running_loop()
    cls = httpx.AsyncClient
    closed = getattr(_http_client, "is_closed", False) if _http_client is not None else True
    if _http_client is None or closed or cls is not _http_cls or _http_loop is not loop:
        _http_client = cls(timeout=_HTTP_TIMEOUT,
                           limits=httpx.Limits(max_connections=8,
                                               max_keepalive_connections=4))
        _http_cls, _http_loop = cls, loop
        http_client.register_closer(_close_http)
    return _http_client


_is_429 = http_client.is_429
_retryable = http_client.is_retryable
_err_text = http_client.err_text


def _retry_delay(err: Exception, attempt: int) -> float:
    if _is_429(err):
        raw = getattr(getattr(err, "response", None), "headers", {}).get("retry-after")
        if raw is not None:
            try:
                return max(1.0, min(25.0, float(str(raw).strip())))
            except (TypeError, ValueError):
                pass
        return min(22.0, 6.0 * (attempt + 1))
    return 0.8 * (attempt + 1)


class LLM:
    def __init__(self, db: Path, *, api: str, model: str, temperature: float,
                 max_tokens: int, thinking: bool, summary_model: str,
                 summary_max: int, summary_retry: str, summary_thinking: bool,
                 route: ModelRoute | None = None, summary_route: ModelRoute | None = None,
                 native_search: bool = False, thinking_budget: int = 0,
                 reasoning_effort: str = ""):
        self.db = db
        self.route = route or ModelRoute(api)
        self.summary_route = summary_route
        self.api = self.route.api
        self.model = model
        self.temperature = temperature
        self.max_tokens = max_tokens
        self.thinking = thinking
        self.native_search = bool(native_search)
        self.thinking_budget = max(0, int(thinking_budget or 0))
        self.reasoning_effort = str(reasoning_effort or "").strip().lower()
        self.summary_model = summary_model
        self.summary_max = summary_max
        self.summary_retry = summary_retry
        self.summary_thinking = summary_thinking
        # 可替换，测试里不必真读 /opt 下的 keys.json
        self.key_fn = lambda: keys.get(self.route.key_ref)

    def credential_issue(self) -> str:
        """仅检查本地主凭证是否可读，不调用模型、不打印凭证值。"""
        if not self.route.key_ref:
            return "自定义模型地址必须显式配置 llm.key_ref。"
        if not self.key_fn().strip():
            return "主模型凭证未配置，请检查 llm.key_ref 对应的环境变量或 keys.json。"
        return ""

    def _key_for(self, route: ModelRoute) -> str:
        if not route.key_ref:
            raise RuntimeError("自定义模型地址必须显式配置 key_ref")
        key = self.key_fn() if route.key_ref == self.route.key_ref else keys.get(route.key_ref)
        if not key:
            raise RuntimeError("模型凭证未配置，请检查对应的 key_ref")
        return key

    # ---------- 非流式 ----------
    async def complete(self, messages: list[dict], tools_arg=None,
                       max_tokens: int | None = None, model: str | None = None,
                       retries: int = LLM_RETRIES, thinking: bool | None = None,
                       purpose: str = "chat",
                       temperature: float | None = None,
                       response_format: dict | None = None,
                       route: ModelRoute | None = None) -> dict:
        """temperature=None 用客户端默认（聊天档）；只有批处理类脚本会显式压低，
        用来让「同一段输入重跑两次结果一致」——线上路径一律不传。"""
        think = self.thinking if thinking is None else thinking
        active = route or self.route
        active_model = model or self.model
        is_chat = purpose == "chat"
        has_tool_msg = any(m.get("role") == "tool" for m in messages)
        rf = (active.request_fields(messages, thinking=think, model=active_model,
                                    native_search=self.native_search and is_chat and not has_tool_msg,
                                    thinking_budget=self.thinking_budget if is_chat else 0,
                                    reasoning_effort=(self.reasoning_effort if is_chat else ""))
              if "reasoner" in active_model
              else active.request_fields(messages, thinking=think,
                                         native_search=self.native_search and is_chat and not has_tool_msg,
                                         thinking_budget=self.thinking_budget if is_chat else 0,
                                         reasoning_effort=(self.reasoning_effort if is_chat else "")))
        payload = {"model": active_model,
                   "temperature": self.temperature if temperature is None else temperature,
                   "max_tokens": max_tokens or self.max_tokens,
                   **rf}
        if tools_arg:
            payload["tools"] = tools_arg
        if response_format:
            # 结构化输出：服务端约束成合法 JSON，减少「长 JSON 半截截断」
            payload["response_format"] = response_format
        key = self._key_for(active)
        headers = {"Authorization": f"Bearer {key}"}
        last_err: Exception | None = None
        n429 = 0
        for attempt in range(retries + 1):
            try:
                t0 = time.perf_counter()
                r = await _http().post(active.api, headers=headers, json=payload)
                r.raise_for_status()
                data = r.json()
                latency = int((time.perf_counter() - t0) * 1000)
                try:
                    u = data.get("usage") or {}
                    await self.record_usage(payload["model"], u, latency, purpose,
                                            retry_429=n429)
                except Exception:
                    pass
                choices = data.get("choices")
                if data.get("error") or not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
                    return {"content": "", "stream_finished": False}
                ch = choices[0]
                msg = ch.get("message")
                if not isinstance(msg, dict) or not isinstance(msg.get("content") or "", str):
                    return {"content": "", "stream_finished": False}
                content = (msg.get("content") or "").strip()
                # finish_reason=length 就是被 max_tokens 截断。两种情形都要处理：
                #   a) 思考吃光预算，content 为空（会变成兜底「在」）
                #   b) 正文说到一半被切断（更隐蔽，用户看到半句话）
                if ch.get("finish_reason") == "length" and attempt == 0 and attempt < retries and int(payload["max_tokens"]) < 16384:
                    log.warning("输出被 max_tokens=%s 截断，加倍重试（已有正文 %d 字，tools=%d）",
                                payload["max_tokens"], len(content),
                                len(msg.get("tool_calls") or []))
                    payload["max_tokens"] = min(16384, int(payload["max_tokens"]) * 2)
                    continue
                fr = ch.get("finish_reason")
                if fr == "length":
                    log.warning("输出截断，不执行未完成的工具调用（%d 字）", len(content))
                    if msg.get("tool_calls"):
                        return {"content": "", "stream_finished": False}
                elif fr not in (None, "stop", "tool_calls"):
                    log.warning("finish_reason=%s，忽略未确认的输出（%d 字）", fr, len(content))
                    return {"content": "", "stream_finished": False}
                return msg
            except Exception as e:  # noqa: BLE001
                last_err = e
                if _is_429(e):
                    n429 += 1
                if not _retryable(e):
                    # 400 参数错 / 401 key 失效 / 402 余额不足：重试只是把同样的
                    # 错误再犯三次，还会把「今天只会说在」的真实原因埋掉。
                    log.error("[llm] 不可重试的错误（%s）：%s", payload["model"], _err_text(e))
                    raise
                if attempt < retries:
                    delay = _retry_delay(e, attempt)
                    log.warning("[llm] 第 %d 次失败，%.1fs 后重试：%s", attempt + 1, delay, _err_text(e))
                    await asyncio.sleep(delay)
        log.error("[llm] 重试耗尽：%s", _err_text(last_err))
        raise last_err  # type: ignore[misc]

    # ---------- 流式 ----------
    async def stream(self, messages: list[dict], tools_arg=None, on_text=None,
                     max_tokens: int | None = None,
                     thinking: bool | None = None,
                     model: str | None = None,
                     route: ModelRoute | None = None) -> dict:
        """流式调用。边收边把文本增量交给 on_text，结束时返回完整 message。

        只在首段内容和工具调用均未产生时重试可恢复的传输异常。

        thinking=None 用默认；False 给闲聊轮——思考模式先规划结构再写，
        天然产出「总—分—总」，还会让 temperature 失效。
        """
        think = self.thinking if thinking is None else bool(thinking)
        active = route or self.route
        active_model = model or self.model
        has_tool_msg = any(m.get("role") == "tool" for m in messages)
        rf = (active.request_fields(messages, thinking=think, stream=True, model=active_model,
                                    native_search=self.native_search and not has_tool_msg,
                                    thinking_budget=self.thinking_budget,
                                    reasoning_effort=self.reasoning_effort)
              if "reasoner" in active_model
              else active.request_fields(messages, thinking=think, stream=True,
                                         native_search=self.native_search and not has_tool_msg,
                                         thinking_budget=self.thinking_budget,
                                         reasoning_effort=self.reasoning_effort))
        payload = {"model": active_model,
                   "temperature": self.temperature,
                   "max_tokens": max_tokens or self.max_tokens,
                   "stream": True, **rf}
        if tools_arg:
            payload["tools"] = tools_arg

        content, reasoning = "", ""
        calls: dict[int, dict] = {}
        finished = False
        finish_reason = ""
        usage: dict | None = None
        t0 = time.perf_counter()
        n429 = 0
        damaged = False

        key = self._key_for(active)
        client = _http()
        for attempt in range(LLM_RETRIES + 1):
            emitted_any = False
            try:
                async with client.stream(
                        "POST", active.api,
                        headers={"Authorization": f"Bearer {key}",
                                 "Content-Type": "application/json"},
                        json=payload) as r:
                    r.raise_for_status()
                    async for line in r.aiter_lines():
                        if not line.startswith("data:"):
                            continue
                        raw = line[5:].strip()
                        if not raw:
                            continue
                        if raw == "[DONE]":
                            finished = True
                            break
                        try:
                            chunk = json.loads(raw)
                        except ValueError:
                            damaged = True
                            continue
                        if not isinstance(chunk, dict) or chunk.get("error"):
                            damaged = True
                            continue
                        if chunk.get("usage"):
                            usage = chunk["usage"]
                        choices = chunk.get("choices") or [{}]
                        if not isinstance(choices, list) or not isinstance(choices[0], dict):
                            damaged = True
                            continue
                        choice = choices[0]
                        if choice.get("finish_reason"):
                            finish_reason = str(choice["finish_reason"])
                            finished = True
                        delta = choice.get("delta") or {}
                        if (not isinstance(delta, dict) or not isinstance(delta.get("tool_calls") or [], list)
                                or not all(isinstance(delta.get(k) or "", str) for k in ("reasoning_content", "content"))):
                            damaged = True
                            continue
                        if delta.get("reasoning_content"):
                            reasoning += delta["reasoning_content"]
                        for tc in (delta.get("tool_calls") or []):
                            emitted_any = True
                            fn = tc.get("function") if isinstance(tc, dict) else None
                            if (not isinstance(fn, dict) or type(tc.get("index", 0)) is not int
                                    or tc.get("index", 0) < 0 or not isinstance(tc.get("id") or "", str)
                                    or not all(isinstance(fn.get(k) or "", str) for k in ("name", "arguments"))):
                                damaged = True
                                continue
                            idx = tc.get("index", 0)
                            slot = calls.setdefault(idx, {
                                "id": "", "type": "function",
                                "function": {"name": "", "arguments": ""}})
                            if tc.get("id"):
                                slot["id"] = tc["id"]
                            if fn.get("name"):
                                slot["function"]["name"] += fn["name"]
                            if fn.get("arguments"):
                                slot["function"]["arguments"] += fn["arguments"]
                        if delta.get("content"):
                            emitted_any = True
                            content += delta["content"]
                            if on_text and not calls:
                                await on_text(delta["content"])
                break
            except Exception as e:  # noqa: BLE001
                if not emitted_any and not content and not calls and _retryable(e) and attempt < LLM_RETRIES:
                    if _is_429(e):
                        n429 += 1
                    delay = _retry_delay(e, attempt)
                    log.warning("[llm] 流式首字前第 %d 次失败，%.1fs 后重试：%s",
                                attempt + 1, delay, _err_text(e))
                    content, reasoning = "", ""
                    calls = {}
                    finished = False
                    finish_reason = ""
                    usage = None
                    damaged = False
                    await asyncio.sleep(delay)
                    continue
                if (emitted_any or finished) and isinstance(e, httpx.TransportError):
                    log.warning("流式传输中途断开：%s", type(e).__name__)
                    break
                raise

        if usage:
            try:
                await self.record_usage(active_model, usage,
                                        int((time.perf_counter() - t0) * 1000), "chat",
                                        retry_429=n429)
            except Exception as e:  # noqa: BLE001
                # 记账失败不该打断回复，但要留痕：否则 /usage 会悄悄少计，排障时找不到原因
                log.warning("usage 记账失败：%s", e)

        # [DONE] 只表示流关闭，长度截断、过滤和损坏的分片都不能授权工具执行。
        complete = finished and not damaged and finish_reason in {"", "stop", "tool_calls"}
        msg = {"content": content, "stream_finished": complete}
        if reasoning:
            msg["reasoning_content"] = reasoning
        if calls and complete:
            msg["tool_calls"] = [calls[i] for i in sorted(calls)]
        # 诊断：流没正常收尾时要能从日志看出来（用户在 QQ 里只会看到半句话）
        if not finished:
            log.warning("流式响应未正常结束：content=%d 字，finish=%r，tools=%d",
                        len(content), finish_reason, len(calls))
        elif finish_reason == "length":
            log.warning("流式输出被 max_tokens 截断：content=%d 字（流式不能重试）",
                        len(content))
        else:
            log.info("流式结束 finish=%s content=%d 字 tools=%d",
                     finish_reason or "done", len(content), len(calls))
        return msg

    # ---------- 总结 ----------
    async def summarize(self, messages: list[dict], max_tokens: int | None = None,
                        temperature: float | None = None,
                        json_mode: bool = False) -> str:
        """总结类任务。

        重试策略：主模型重试一次；只有配置了**不同**的备用模型才再换一个。
        之前两个模型名相同时会各跑 3 次，等于同一个错误犯 6 遍。
        """
        mt = max_tokens or self.summary_max
        models = [self.summary_model]
        if self.summary_retry and self.summary_retry != self.summary_model:
            models.append(self.summary_retry)
        for i, model in enumerate(models):
            try:
                msg = await self.complete(
                    messages, None, mt, model=model, thinking=self.summary_thinking,
                    retries=1 if i == 0 else 0, purpose="summary",
                    temperature=temperature,
                    response_format=({"type": "json_object"} if json_mode else None),
                    route=self.summary_route)
                text = (msg.get("content") or "").strip()
                if text:
                    return text
            except Exception as e:  # noqa: BLE001
                log.warning("总结模型 %s 失败：%s", model, _err_text(e))
                continue
        return ""

    # ---------- 记账 ----------
    async def record_usage(self, model: str, usage: dict, latency_ms: int = 0,
                           purpose: str = "", retry_429: int = 0) -> None:
        await http_client.record_usage(self.db, model, usage, latency_ms, purpose, retry_429)


def default_gateway(cfg, db):
    """Construct a provider adapter without coupling the runtime to route details."""
    from app_core.infra.provider_routes import chat_routes, validate_services
    settings = cfg["llm"]
    summary = cfg.get("summary") or {}
    route, summary_route = chat_routes(settings, summary)
    validate_services(cfg.get("provider_routes") or {})
    model = settings.get("model") or "deepseek-flash"
    summary_model = summary.get("model") or model
    return LLM(db, api=route.api, model=model,
               temperature=float(settings.get("temperature", 1.0)),
               max_tokens=int(settings.get("max_tokens", 8192)), thinking=bool(settings.get("thinking")),
               summary_model=summary_model, summary_max=int(summary.get("max_tokens", 1600)),
               summary_retry=summary.get("retry_model") or summary_model,
               summary_thinking=bool(summary.get("thinking")), route=route, summary_route=summary_route,
               native_search=bool(settings.get("native_search", False)),
               thinking_budget=int(settings.get("thinking_budget", 0) or 0),
               reasoning_effort=str(settings.get("reasoning_effort") or "").strip())
