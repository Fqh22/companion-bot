"""[infra] 每次模型尝试的诊断。只记录可观测事实，不收集请求、正文或推理。"""
from __future__ import annotations

import logging

import httpx

log = logging.getLogger("qqbot.llm")


def outcome(*, reason=None, content="", tools=False, reasoning=False, damaged=False,
            finished=True, error=None, usage=None):
    if error is not None:
        if isinstance(error, (TimeoutError, httpx.TimeoutException)):
            return "timeout"
        if isinstance(error, httpx.HTTPStatusError):
            return "rate_limit" if error.response.status_code == 429 else "http_error"
        return "transport_error" if isinstance(error, httpx.TransportError) else "request_error"
    if damaged:
        return "invalid_response"
    if not finished:
        return "interrupted"
    if reason == "length":
        details = usage.get("completion_tokens_details") if isinstance(usage, dict) else None
        has_thinking = reasoning or (isinstance(details, dict) and details.get("reasoning_tokens"))
        if not content.strip() and not tools and has_thinking:
            return "reasoning_truncated"
        return "truncated"
    if reason not in (None, "", "stop", "tool_calls"):
        return "rejected"
    if tools:
        return "tool_call"
    return "ok" if content.strip() else "empty"


def observe(sink, payload, purpose, attempt, **facts):
    status = outcome(**facts)
    event = dict(model=payload["model"], purpose=purpose, stream=bool(payload.get("stream")),
                 attempt=attempt + 1, max_tokens=payload["max_tokens"], status=status)
    usage = facts.get("usage")
    if isinstance(usage, dict):
        for field in ("prompt_tokens", "completion_tokens", "total_tokens"):
            if type(usage.get(field)) is int:
                event[field] = usage[field]
    if status not in ("ok", "tool_call"):
        log.warning("[model] %s", event)
    if sink is not None:
        try:
            sink(event)
        except Exception:
            log.warning("模型诊断接收器异常")
