"""离线对照实验回归。禁止读取正式凭证、记忆或执行真实工具。"""
import asyncio
import json
import os
import subprocess
import sys
from datetime import datetime
from unittest.mock import patch

import httpx

from harness import OPS, bootstrap, check, report, temp_root

root = temp_root("model-experiment-")
os.environ["QQBOT_ROOT"] = str(root)
bootstrap()
sys.path.insert(0, str(OPS))
import experiment
from app_core.host.context_builder import build_context
from app_core.infra import llm
from app_core.infra.model_outcome import outcome
from app_core.infra.model_policy import build_payload
from app_core.infra.provider_routes import model_route
from app_core.storage.conversation_store import initialize

settings = dict(api="https://tokenhub.tencentmaas.com/v1/chat/completions",
                protocol="openai_compatible", model="hy4-flash", thinking=True, key_ref="test")
case = {"name": "test", "history": [{"role": "user", "content": "旧话"}],
        "turns": ["第一句", "第二句"], "replies": ["首答"], "tools": {"recall": "模拟旧事"}}


def test_context():
    options = dict(persona="朋友", now=datetime(2027, 1, 1, 15), history=case["history"],
                   history_hint="提示", stable="稳定", dynamic="动态", quote_text="  引用 ", gap_hours=8)
    msgs, meta = build_context("正文", owner=True, **options)
    check("前缀顺序、历史、引用和模拟时间", msgs[0]["content"].endswith("\n\n提示\n\n稳定")
          and msgs[1] == case["history"][0] and meta["history_count"] == 1
          and msgs[2]["content"] == "动态\n（引用前文：引用）\n（当前时间：2027-01-01 15:00 周五（下午），距上次说话 8 小时）\n\n正文")
    for kw in (dict(owner=False), dict(owner=True, separate_vision=True), dict(owner=True, use_hint=False)):
        messages, _ = build_context("", image_urls=["data:image/png;base64,YQ=="], **options, **kw)
        check("访客、单独视觉和显式关闭不加模型提示 " + str(kw),
              "提示" not in messages[0]["content"] and messages[-1]["content"][0]["text"].endswith("[发了图片]"))


def test_preview():
    suite = root / "suite.json"
    routes = root / "routes.json"
    suite.write_text(json.dumps(dict(variants={"base": {}, "off": dict(history_hint=False, recall_guidance=False)},
                                     cases=[case])), encoding="utf8")
    routes.write_text(json.dumps({"demo": settings}), encoding="utf8")
    out = subprocess.check_output([sys.executable, str(OPS / "experiment.py"), str(suite),
                                   "--routes", str(routes), "--repeat", "2"], encoding="utf8")
    rows = [json.loads(line) for line in out.splitlines()]
    first, off = (rows[i]["preview"] for i in (0, 4))
    check("无密钥预览、重复对照及历史隔离", len(rows) == 8 and rows[1]["history_count"] == 3
          and rows[2]["history_count"] == rows[4]["history_count"] == 1
          and "以用户最后一句" in first["messages"][0]["content"]
          and "以用户最后一句" not in off["messages"][0]["content"]
          and "focused search" in first["tools"][0]["function"]["description"]
          and "focused search" not in off["tools"][0]["function"]["description"]
          and "Authorization" not in out and "key_ref" not in out)
    suite.write_text(json.dumps(dict(variants={"bad": {"history_hnit": False}}, cases=[case])), encoding="utf8")
    invalid = subprocess.run([sys.executable, str(OPS / "experiment.py"), str(suite), "--routes", str(routes)],
                             capture_output=True)
    check("误拼策略开关时拒绝无效对照", invalid.returncode != 0 and not invalid.stdout)
    check("访客没有私人模拟工具", not experiment.FixtureTools(dict(case, owner=False), {}).all_tools())


async def test_gateway():
    db = root / "local.db"
    await initialize(db)
    gateway = llm.default_gateway({"llm": settings}, db)
    gateway.key_fn = lambda: "fixture"
    alias = model_route(dict(settings, model="future", capability_like="hy4-flash"))
    check("别名只复用同一供应商指定型号的协议能力",
          alias.request_fields([], thinking=False, model="future")["thinking"]["type"] == "disabled"
          and "thinking" not in alias.request_fields([], thinking=False, model="vision")
          and not alias.history_hint("future"))
    gateway.native_search = True
    gateway.thinking_budget = 128
    route = model_route(dict(settings, api="https://dashscope.aliyuncs.com/v1/chat/completions"))
    a = build_payload(gateway, [], route=route)
    b = build_payload(gateway, [], route=route, stream=True)
    check("流式和普通参数一致，工具回合与后台预算隔离",
          b == dict(a, stream=True, stream_options={"include_usage": True}) and a["enable_search"]
          and "enable_search" not in build_payload(gateway, [{"role": "tool"}], route=route)
          and "thinking_budget" not in build_payload(gateway, [], purpose="summary", route=route))
    check("区分超时、限流、空正文和截断", outcome(error=httpx.ReadTimeout("")) == "timeout"
          and outcome(error=httpx.HTTPStatusError("", request=None, response=httpx.Response(429))) == "rate_limit"
          and outcome() == "empty" and outcome(reason="length") == "truncated"
          and outcome(reason="length", reasoning=True) == "reasoning_truncated")
    sent = []

    def respond(req):
        data = json.loads(req.content)
        sent.append(data)
        if len(sent) == 1:
            msg = {"tool_calls": [{"type": "function", "id": "c1", "function": {
                "name": "recall", "arguments": json.dumps({"query": "旧事"})}}]}
            return httpx.Response(200, json={"choices": [{"message": msg, "finish_reason": "tool_calls"}]})
        if data.get("stream"):
            return httpx.Response(200, text='data: {"choices":[{"delta":{"content":"ok"},"finish_reason":"stop"}]}\n\ndata: [DONE]\n')
        return httpx.Response(200, json={"choices": [{"message": {"content": "完毕"}, "finish_reason": "stop"}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        with patch.object(llm, "_http", return_value=client):
            rows = [r async for r in experiment.run_case(gateway, case, {}, live=True, stream=False)]
            streamed = [r async for r in experiment.run_case(gateway, case, {}, live=True, stream=True)]
    check("正式工具循环仅回放模拟值，第二轮只继承已完成的回复",
          rows[0]["tools"] == ["recall"] and sent[1]["messages"][-1]["content"] == "模拟旧事"
          and sent[2]["messages"][-2]["content"] == "完毕" and len(case["history"]) == 1
          and [x["status"] for x in rows[0]["attempts"]] == ["tool_call", "ok"])
    check("流式真实解析、诊断不存正文", streamed[0]["reply"] == "ok"
          and streamed[0]["attempts"][0]["stream"] and "第一句" not in str(streamed))

    observed = []
    gateway.on_attempt = observed.append

    def respond_reasoning(req):
        data = json.loads(req.content)
        if data.get("stream"):
            return httpx.Response(200, text=(
                'data: {"choices":[{"delta":{"reasoning":"先想"}}]}\n\n'
                'data: {"choices":[{"delta":{"reasoning":"再答"},"finish_reason":"length"}]}\n\n'
                'data: [DONE]\n'
            ))
        return httpx.Response(200, json={"choices": [{
            "message": {"content": "答复", "reasoning": "思考中"},
            "finish_reason": "stop",
        }]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond_reasoning)) as client:
        with patch.object(llm, "_http", return_value=client):
            c_msg = await gateway.complete([{"role": "user", "content": "hi"}], retries=0)
            s_msg = await gateway.stream([{"role": "user", "content": "hi"}])
    gateway.on_attempt = None
    check("complete 和 stream 均兼容 reasoning 字段并识别 reasoning_truncated",
          c_msg.get("reasoning_content") == "思考中"
          and s_msg.get("reasoning_content") == "先想再答"
          and [o["status"] for o in observed] == ["ok", "reasoning_truncated"],
          f"c={c_msg} s={s_msg} obs={observed}")


if __name__ == "__main__":
    test_context()
    test_preview()
    asyncio.run(test_gateway())
    sys.exit(report())
