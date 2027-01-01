"""离线重放模型断流、工具超时、自动联网和批准操作。"""
from __future__ import annotations

import asyncio
import copy
import json
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx

from harness import bootstrap, check, report, temp_root

ROOT = temp_root("turn-resilience-")
os.environ["QQBOT_ROOT"] = str(ROOT)
bootstrap()

from app_core import config, paths
from app_core.channel import commands
from app_core.channel.round_timing import TurnTiming, current
from app_core.engine import Engine, InboundMessage
from app_core.host import audit, tool_loop
from app_core.infra import llm, web
from app_core.runtime import ACTIVE_INBOUND_ID, Runtime
from app_core.storage import forget_policy

SPEC = {"type": "function", "function": {"name": "write", "parameters": {
    "type": "object", "required": ["content"], "properties": {"content": {"type": "string"}}}}}


def call(arg, idx=0):
    return {"id": str(idx), "type": "function", "index": idx,
            "function": {"name": "write", "arguments": arg if isinstance(arg, str) else json.dumps(arg)}}


def event(delta, reason=None):
    return ("data: " + json.dumps({"choices": [{"delta": delta, "finish_reason": reason}]}) + "\n\n").encode()


class BrokenStream(httpx.AsyncByteStream):
    async def __aiter__(self):
        yield event({"content": "先发出的正文。"})
        raise httpx.ReadError("synthetic")


async def hy_route_cases():
    route = llm.ModelRoute("https://tokenhub.tencentmaas.com/v1/chat/completions", "openai_compatible", "tokenhub")
    gateway = llm.LLM(ROOT / "test.db", api=route.api, model="hy4-flash", route=route,
                      temperature=1, max_tokens=8192, thinking=True, summary_model="hy4-flash",
                      summary_max=160, summary_retry="hy4-flash", summary_thinking=False, summary_route=route)
    gateway.key_fn = lambda: "test"
    gateway.record_usage = AsyncMock()
    seen = []

    def respond(req):
        body = json.loads(req.content)
        seen.append(body)
        if body.get("stream"):
            return httpx.Response(200, content=event({"content": "好"}, "stop") + b"data: [DONE]\n\n")
        return httpx.Response(200, json={"choices": [{"finish_reason": "length", "message": {"content": "{}"}}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        with patch.object(llm, "_http", return_value=client):
            await gateway.stream([])
            await gateway.stream([], thinking=False)
            result = await gateway.summarize([], json_mode=True)
    check("混元聊天默认思考，关闭只影响指定请求",
          "thinking" not in seen[0] and all(p.get("thinking") == {"type": "disabled"} for p in seen[1:]))
    check("摘要耗尽扩容预算后拒绝截断的伪 JSON",
          not result and [p["max_tokens"] for p in seen[2:]] == [160, 320])
    plan = llm.ModelRoute("https://token-plan.cn-beijing.maas.aliyuncs.com/v1/chat/completions",
                          "openai_compatible", "qwen_token_plan")
    for stream in (True, False):
        light = plan.request_fields([], thinking=False, stream=stream, model="glm-5.4")
        chat = plan.request_fields([], thinking=True, stream=stream, model="glm-5.4")
        summary = plan.request_fields([], thinking=False, stream=stream, model="qwen4-max")
        check(f"百炼 GLM 保持默认，轻量模式用 low，千问关闭思考 stream={stream}",
              light.get("reasoning_effort") == "low" and "enable_thinking" not in light
              and "reasoning_effort" not in chat and "enable_thinking" not in chat
              and summary.get("enable_thinking") is False and "reasoning_effort" not in summary)
    check("话题提示限定到 TokenHub 混元 Flash",
          bool(gateway.history_hint) and not route.history_hint("unrelated")
          and not llm.ModelRoute("https://model.invalid").history_hint("hy4-flash"))
    check("混元参数不扩散到其他模型或域名",
          "thinking" not in route.request_fields([], model="unrelated", thinking=False)
          and "thinking" not in llm.ModelRoute("https://model.invalid", "openai_compatible").request_fields(
              [], model="hy4-flash", thinking=False))


async def model_cases():
    gateway = llm.LLM(ROOT / "test.db", api="https://model.invalid/chat", model="fake",
                      temperature=1, max_tokens=200, thinking=False, summary_model="fake",
                      summary_max=200, summary_retry="fake", summary_thinking=False)
    gateway.key_fn = lambda: "test"
    gateway.record_usage = AsyncMock()
    calls = [call({"content": "示例"})]
    responses = []

    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda req: responses.pop(0))) as client:
        with patch.object(llm, "_http", return_value=client):
            for why in ("length", "content_filter", "error"):
                responses.append(httpx.Response(200, json={"choices": [
                    {"finish_reason": why, "message": {"tool_calls": calls}}]}))
                result = await gateway.complete([], [SPEC], retries=0)
                check(f"非流式 {why} 不执行残缺调用，零重试不补问", not result.get("tool_calls") and not responses)
            for why, damage in (("length", b""), ("content_filter", b""), ("tool_calls", b"data: {bad\n"),
                                ("tool_calls", event({"tool_calls": [None]}))):
                body = damage + event({"tool_calls": calls}, why) + b"data: [DONE]\n"
                responses.append(httpx.Response(200, content=body))
                result = await gateway.stream([], [SPEC])
                check(f"流式 {why} 或损坏数据不交给工具", not result.get("stream_finished") and not result.get("tool_calls"))
            head = call('{"content":')
            tail = {"index": 0, "function": {"arguments": '"value"}'}}
            responses.append(httpx.Response(200, content=event({"tool_calls": [head]})
                             + event({"tool_calls": [tail]}, "tool_calls") + b"data: [DONE]\n"))
            result = await gateway.stream([], [SPEC])
            check("正常流式参数按顺序合并", result["tool_calls"][0]["function"]["arguments"] == '{"content":"value"}')
            responses.append(httpx.Response(200, stream=BrokenStream()))
            emit = AsyncMock()
            result = await gateway.stream([], [SPEC], emit)
            check("收到正文后断流不中途重试", not result["stream_finished"] and emit.await_count == 1 and not responses)
            responses.append(httpx.Response(200, content=event({"content": "好"}, "stop")))
            try:
                await gateway.stream([], on_text=AsyncMock(side_effect=ValueError("callback")))
            except ValueError:
                check("不吞掉投递回调的错误", True)
            else:
                check("不吞掉投递回调的错误", False)


async def tool_cases():
    executed = []
    outputs = []

    async def invoke(core, name, args, images):
        executed.append(args["content"])
        if args["content"] == "timeout":
            await asyncio.sleep(5)
        if args["content"] == "unknown":
            raise RuntimeError("PRIVATE_FAILURE")
        return "写入成功"

    tools = SimpleNamespace(TOOLS=[SPEC], READ_ONLY_TOOLS=set(), execute=invoke)

    async def run(args, *, total=1, timeout=0.5):
        executed.clear()
        outputs.clear()
        pending = [{"tool_calls": [call(arg, i) for i, arg in enumerate(args)]},
                   {"content": "已处理。\n<tool_calls>隐藏内容</tool_calls>"}]

        async def complete(messages, _tools):
            outputs.extend(m["content"] for m in messages if m["role"] == "tool")
            return pending.pop(0)

        stats = {}
        reply = await tool_loop.run(None, [], complete=complete, stream=None, tools_mod=tools,
                                    tools_banned=set(), max_rounds=2, tool_timeout=timeout,
                                    total_timeout=total, stats=stats)
        assert reply == "已处理。"
        return stats

    stats = await run(["{", "[]", "null", "{}", '{"content":5}', '{"content":NaN}'])
    check("参数残缺、类型不符或缺必填字段均不调用", not executed and not stats.get("side_effect"))
    start = "同样的开头" * 80
    await run([{"content": start+"1"}, {"content": start+"2"}, {"content": start+"2"}])
    check("完整参数去重，不误吞长文本的差异", executed == [start+"1", start+"2"])
    stats = await run([{"content": "timeout"}, {"content": "again"}], timeout=0.03)
    check("写操作超时，即便参数变化也不重复", executed == ["timeout"] and stats.get("uncertain") and "核实" in outputs[1])
    await run([{"content": "unknown"}, {"content": "again"}])
    check("结果不明时不重复，原始异常不发往模型", executed == ["unknown"] and "PRIVATE_FAILURE" not in str(outputs))
    await run([{"content": "timeout"}, {"content": "again"}], total=0.03)
    check("工具总预算约束运行中的单次调用", executed == ["timeout"] and "结果不明" in outputs[0])


async def approval_cases():
    paths.DATA.mkdir(parents=True, exist_ok=True)
    (paths.DATA / "persona.json").write_text('{"system_prompt":"test"}', encoding="utf-8")
    cfg = copy.deepcopy(config.load())
    cfg["admin"]["user_id"] = "owner"
    cfg["extensions"].update(enabled=["core_memory", "media", "web_ext", "inbox_ext"],
                             config={"web_ext": {"auto_open_url": True}})
    cfg["tools"].update(require_approval=True, approval_exempt=[])
    gateway = SimpleNamespace(complete=AsyncMock(return_value={"content": "收到。"}))
    rt = Runtime(cfg, gateway=gateway)
    await rt.init_db()
    session, guest = rt.private_session(), "private:other"
    speak = AsyncMock()
    channel = SimpleNamespace(send_part=AsyncMock(return_value=True))

    async def command(line):
        return await commands.dispatch(rt, line, channel=channel, session=session, speak=speak)

    try:
        args = {"block": "focus", "content": "PRIVATE_BODY"}
        denied = await rt.tools.execute(rt, "core_mem_update", args, session=guest)
        check("直接调用也核对主人的会话", "只有主人" in denied and not audit.pending_ids())
        pending = await rt.tools.execute(rt, "core_mem_update", args, session=session)
        check("使用当前实例的审批策略", "/approve" in pending and len(audit.pending_ids()) == 1)
        rid = audit.pending_ids()[0]
        check("其他会话不能领走批准请求", not audit.decide(rid, True, session=guest) and rid in audit.pending_ids())
        await Engine(rt).handle(InboundMessage(session, f"/approve {rid}", voice=True))
        check("转写文字不触发批准命令", rid in audit.pending_ids())
        replies = await asyncio.gather(command(f"/approve {rid}"), command(f"/approve {rid}"))
        check("并发批准同一编号只执行一次", sum("已批准并执行" in s for s in replies) == 1 and not audit.pending_ids())
        check("长期审计不含记忆原文和网址参数", "PRIVATE_BODY" not in str(audit.recent(20))
              and audit.target_of("", {"url": "https://example.com/?q=PRIVATE_BODY"}) == "example.com")
        mid = await rt.remember(session, "user", "这句以后不要记得")
        inbound = ACTIVE_INBOUND_ID.set(mid)
        try:
            await rt.tools.execute(rt, "core_mem_update", args, session=session)
        finally:
            ACTIVE_INBOUND_ID.reset(inbound)
        rid = audit.pending_ids()[0]
        await command(f"/forget raw:{mid}")
        with patch.object(rt.tools, "execute", new=AsyncMock()) as execute:
            blocked = await command(f"/approve {rid}")
        check("批准时复查原始消息，忘掉后不重放旧请求",
              "已遗忘" in blocked and not execute.called and rid not in audit.pending_ids(), blocked)
        with patch.object(type(paths.QDATA), "replace", side_effect=OSError):
            degraded = await rt.control("forget", "mute:暗号丙", session)
        check("遗忘清单无法持久化时说明恢复风险，本机仍禁提",
              "未同步" in degraded and forget_policy.is_suppressed(text="暗号丙") and
              any("未同步" in issue for issue in rt.config_issues()), degraded)
        forget_policy.reconcile_sync(rt)
        check("清单恢复可写后能从数据库补齐", not forget_policy.backup_issue() and
              "暗号丙" in (paths.QDATA / "forgotten.jsonl").read_text(encoding="utf-8"))
        rid = audit.propose("voice_send", {"text": "念给我听"}, session=session)
        await command(f"/approve {rid}")
        check("批准的语音从当前命令发出，绝不串到下一轮", speak.await_count == 1 and not rt.has_pending_voices(session))
        rid = audit.propose("demo", {}, session=session)
        check("拒绝操作如实反馈", "已拒绝" in await command(f"/deny {rid}")
              and "没有这个" in await command(f"/deny {rid}"))
        rid = audit.propose("draw_image", {}, session=session)

        async def image_result(*args, images, **kwargs):
            images.append("mock-image")
            audit.finish_execution(kwargs["request_id"], "done")
            return "生成成功"

        with patch.object(rt.tools, "execute", side_effect=image_result):
            await command(f"/approve {rid}")
        check("批准的图片交回原通道投递", channel.send_part.await_count == 1)
        url = "https://example.com/path"
        with patch.object(web, "web_fetch_configured", return_value=False), patch.object(
                web, "fetch", return_value=("<html>text</html>", url, 200)) as fetch:
            view = {"session": session, "owner": True, "user_text": url}
            await rt.extensions.context(view)
            check("开启授权后，自动读链接不能绕过 web_open 的授权", fetch.await_count == 0)
            md, _ = await rt.extensions.resolve("inbox").capture(text=url)
            check("开启授权后收件箱只留链接，不擅自访问", not fetch.called and url in md.read_text("utf-8"))
            cfg["tools"]["require_approval"] = False
            rt.extensions.load_all(rt, cfg=cfg)
            await rt.extensions.context(dict(view, owner=False, session=guest))
            await rt.extensions.context(dict(view, direct_text=""))
            check("访客和附件中的链接不触发自动访问", fetch.await_count == 0)
            await rt.extensions.context(view)
            check("主人的直接链接仍可自动读取", fetch.await_count == 1)
        broken = ROOT / "broken-pending.json"
        broken.write_text("{bad-json", encoding="utf-8")
        try:
            audit.propose("demo", {}, session=session, pending_path=broken)
        except audit.ApprovalPolicyError:
            check("审批文件损坏时保留原件并拒绝追加", broken.read_text("utf-8") == "{bad-json")
        else:
            check("审批文件损坏时保留原件并拒绝追加", False)
        timings = [TurnTiming("qq"), TurnTiming("feishu")]
        for timing in timings:
            tok = current.set(timing)
            try:
                rt.queue_voice(session, timing.platform)
            finally:
                current.reset(tok)
        check("同一主人不同通道的语音队列互相独立", [t.tool_voices for t in timings] == [["qq"], ["feishu"]])
    finally:
        await rt.shutdown()


async def main():
    await hy_route_cases()
    await model_cases()
    await tool_cases()
    await approval_cases()
    return report()


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
