"""Provider routing contract using synthetic messages and local HTTP transport."""
from __future__ import annotations

import asyncio
import json
import os
from unittest.mock import patch

from harness import bootstrap, check, report, temp_root

os.environ["QQBOT_ROOT"] = str(temp_root("provider-routes-"))
bootstrap()

import httpx
from app_core import config
from app_core.storage import conversation_store
from app_core.infra import http_client, llm, web
from extensions.media import asr, tts
from app_core.infra.provider_routes import DEEPSEEK_CHAT, ModelRoute, chat_routes, service_route, validate_services


async def main() -> int:
    calls = []

    def handle(request):
        payload = json.loads(request.content) if request.headers.get("content-type") == "application/json" else {}
        calls.append((str(request.url), request.headers.get("authorization"), payload))
        if payload.get("stream"):
            chunks = [
                {"choices": [{"delta": {"content": "收到", "reasoning_content": "内部"}}]},
                {"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "a", "function": {"name": "search", "arguments": "{"}}]}}]},
                {"choices": [{"delta": {"tool_calls": [{"index": 0, "function": {"arguments": "}"}}]}, "finish_reason": "tool_calls"}]},
            ]
            return httpx.Response(200, text="".join(f"data: {json.dumps(chunk)}\n\n" for chunk in chunks) + "data: [DONE]\n\n")
        if request.url.path == "/search":
            return httpx.Response(200, json={"results": [{"title": "资料", "url": "https://fixture.invalid/"}]})
        if request.url.path == "/v1/search":
            assert payload == {"query": "测试", "max_results": 3}, payload
            return httpx.Response(200, json={"results": [{
                "title": "Keenable 结果",
                "url": "https://keen.invalid/1",
                "snippet": "外网摘要内容",
                "published_at": "2026-12-28T00:00:00Z",
            }]})
        if request.url.path == "/v1/fetch":
            assert payload == {"urls": ["https://example.com/doc"], "content": {"max_chars": 4000}}, payload
            return httpx.Response(200, json={"status": "ok", "results": [{
                "status": "ok",
                "title": "示例文档",
                "url": "https://example.com/doc",
                "content": "# 示例标题\n\n" + "正文内容" * 30,
            }]})
        if request.url.path == "/compatible-mode/v1/chat/completions":
            assert payload.get("enable_search") is True
            assert payload.get("search_options") == {"forced_search": True, "search_strategy": "turbo"}
            assert payload.get("max_tokens", 9999) <= 400
            assert payload.get("enable_thinking") is False
            return httpx.Response(200, json={"choices": [{"message": {"content": "1. 百炼联网结果"}}]})
        if request.url.path == "/asr":
            return httpx.Response(200, json={"text": "测试转写"})
        if request.url.path == "/v1/audio/transcriptions":
            assert b"FunAudioLLM/SenseVoiceSmall" in request.content
            return httpx.Response(200, json={"text": "硅基流动转写结果"})
        if request.url.path == "/api/v1/services/aigc/multimodal-generation/generation":
            content = payload["input"]["messages"][0]["content"]
            assert content[0]["type"] == "input_audio"
            return httpx.Response(200, json={"sentence": {"text": "百炼转写结果"}})
        if request.url.path == "/api/v1/services/audio/tts/SpeechSynthesizer":
            return httpx.Response(200, json={"output": {"audio": {"url": "https://audio.invalid/out.wav"}}})
        if request.url.path == "/out.wav":
            # 流式 RIFF 头（chunk size 设为 0x7fffffbf），验证 _wav_to_pcm 能正确剥离
            wav = b"RIFF\xbf\xff\xff\x7fWAVEfmt " + (16).to_bytes(4, "little") + b"\x00" * 16 + b"data\xbf\xff\xff\x7f" + (b"\x01\x02" * 1000)
            return httpx.Response(200, content=wav)
        if request.url.path == "/speak":
            return httpx.Response(200, content=b"x" * 2000)
        return httpx.Response(200, json={"choices": [{"finish_reason": "stop", "message": {"content": '{"ok":true}'}}]})

    def client(route, summary_route):
        return llm.LLM(temp_root("provider-db-") / "test.db", api=route.api,
                       model="chat-model", temperature=1.15, max_tokens=1000, thinking=True,
                       summary_model="summary-model", summary_max=700, summary_retry="summary-model",
                       summary_thinking=False, route=route, summary_route=summary_route)

    messages = [{"role": "assistant", "content": "已查", "reasoning_content": "内部"}]
    tools = [{"type": "function", "function": {"name": "search"}}]
    a, s = chat_routes({"api": DEEPSEEK_CHAT}, {})
    legacy = client(a, s)
    check("旧配置的总结继续共用旧聊天端点", chat_routes({"api": "https://legacy.invalid/chat"}, {})[1] is None)
    from extensions.draw_ext import _resolve_settings, _prune_old
    from app_core.infra import public_http
    custom, shared = chat_routes({"api": "https://custom.invalid/chat"}, {})
    disabled = client(custom, shared)
    with patch.object(disabled, "key_fn") as read_default, patch.object(llm, "_http") as request:
        try:
            await disabled.complete([], retries=0)
        except RuntimeError:
            pass
        check("旧配置改主机后不读取和转发默认凭证", not read_default.called and not request.called
              and "key_ref" in disabled.credential_issue())
    unrelated = ModelRoute("https://chat.invalid/path/aliyuncs.com?name=moonshot.cn", "openai_compatible", "chat")
    check("路径或查询参数不误选供应商", "enable_search" not in unrelated.request_fields(
          [], thinking=True, native_search=True))
    chat_cfg = {"llm": {"api": "https://demo.aliyuncs.com/chat", "key_ref": "demo"}}
    for target in ("https://image.invalid/generate", "https://demo.aliyuncs.com:444/generate",
                   "https://else.aliyuncs.com/generate"):
        check("跨主机或端口生图不继承聊天凭证", not _resolve_settings({"api": target}, chat_cfg)["key_ref"])
    check("显式生图凭证与同源自动复用仍可用",
          _resolve_settings({"api": "https://image.invalid/generate", "key_ref": "image"}, chat_cfg)["key_ref"] == "image"
          and _resolve_settings({"api": "https://demo.aliyuncs.com:443/generate"}, chat_cfg)["key_ref"] == "demo")
    for bad in ("https://name@image.invalid", "https://host.invalid:bad", "http://image.invalid"):
        try:
            _resolve_settings({"api": bad, "key_ref": "explicit"}, chat_cfg)
        except ValueError:
            check("拒绝无效的生图地址", True)
        else:
            check("拒绝无效的生图地址", False)
    out = temp_root("draw-clean-")
    for file in ("note.txt", "personal.png", "draw-1-abcdef.png", "draw-2-abcdef.png"):
        (out / file).touch()
    _prune_old(out, 1)
    check("生图清理只触碰扩展自己生成的图片", len(list(out.glob("draw-*.png"))) == 1
          and (out / "note.txt").is_file() and (out / "personal.png").is_file())
    with patch.object(public_http, "_resolve_global_ips", return_value=["fixture"]):
        check("访问信息不允许用户名、非常规端口和原始控制符", not public_http._safe("https://name@example.com")
              and not public_http._safe("https://example.com:30") and not await web._safe_async("https://example.com/\ntest"))
        async with httpx.AsyncClient(transport=httpx.MockTransport(
                lambda req: httpx.Response(200, content=b"x" * 80))) as mock:
            with patch.object(public_http, "_http", return_value=mock):
                try:
                    await public_http.download_media("https://image.invalid/data", limit=10)
                except ValueError:
                    check("超限下载提前停止", True)
                else:
                    check("超限下载提前停止", False)
    current, summary = chat_routes(
        {"api": "https://chat.invalid/chat", "protocol": "openai_compatible", "key_ref": "chat"},
        {"api": "https://summary.invalid/chat", "protocol": "openai_compatible", "key_ref": "summary"})
    check("只切聊天协议时总结仍走 DeepSeek",
          chat_routes({"api": current.api, "protocol": current.protocol, "key_ref": "chat"}, {})[1].api == DEEPSEEK_CHAT)
    for opts in ({"api": "https://other.invalid/chat", "protocol": "deepseek"},
                 {"api": "https://other.invalid/chat", "protocol": "openai_compatible", "key_ref": "deepseek"}):
        try:
            chat_routes(opts, {})
        except ValueError:
            check("新地址不能复用默认 DeepSeek 凭证", True)
        else:
            check("新地址不能复用默认 DeepSeek 凭证", False)

    transport = httpx.MockTransport(handle)
    async_client = httpx.AsyncClient
    async with async_client(transport=transport) as http:
        with patch.object(llm.keys, "get", side_effect=lambda k: "fx-" + k), patch.object(llm, "_http", return_value=http):
            text = []

            async def receive(delta):
                text.append(delta)

            out = await legacy.stream(messages, tools, receive)
            check("DeepSeek 请求字段逐项兼容", calls[-1] == (DEEPSEEK_CHAT, "Bearer fx-deepseek", {
                "model": "chat-model", "messages": messages, "temperature": 1.15,
                "max_tokens": 1000, "thinking": {"type": "enabled"}, "stream": True,
                "stream_options": {"include_usage": True}, "tools": tools}))
            check("流式正文、推理和分片工具参数保留", text == ["收到"] and out["reasoning_content"] == "内部"
                  and out["tool_calls"][0]["function"] == {"name": "search", "arguments": "{}"})
            await legacy.summarize(messages, json_mode=True)
            check("旧总结端点、凭证、关闭思考与 JSON 模式保持一致", calls[-1] == (
                DEEPSEEK_CHAT, "Bearer fx-deepseek", {"model": "summary-model", "messages": messages,
                "temperature": 1.15, "max_tokens": 700, "thinking": {"type": "disabled"},
                "response_format": {"type": "json_object"}}))
            alt = client(current, summary)
            await alt.stream(messages, tools)
            api, auth, fields = calls[-1]
            check("兼容模型走独立端点与凭证，过滤 DeepSeek 专用字段并保留流式 usage 选项",
                  (api, auth) == (current.api, "Bearer fx-chat")
                  and fields["messages"] == [{"role": "assistant", "content": "已查"}]
                  and "thinking" not in fields
                  and fields.get("stream_options") == {"include_usage": True})
            result = await alt.summarize(messages, json_mode=True)
            check("总结走独立地址和凭证，保留 JSON 输出", json.loads(result) == {"ok": True}
                  and calls[-1][:2] == (summary.api, "Bearer fx-summary")
                  and calls[-1][2]["response_format"] == {"type": "json_object"})

        services = {name: {"api": f"https://media.invalid/{path}", "key_ref": name}
                    for name, path in (("asr", "asr"), ("search", "search"),
                                       ("tts_deepseek", "speak"), ("speech_rewrite", "rewrite"))}
        validate_services(services)
        check("语音默认服务沿用原凭证", service_route("asr").key_ref == "deepseek")
        check("百炼 TTS 与模型搜索路径及认证头规范化",
              service_route("tts_dashscope").key_ref == "env:DASHSCOPE_API_KEY"
              and service_route("search_model").api == DEEPSEEK_CHAT
              and service_route("web_fetch").key_ref == "keenable"
              and service_route("tts_breeze").auth == "xi-api-key")
        with patch.object(llm.keys, "get", side_effect=lambda k: "fx-" + k), patch.object(
                config, "load", return_value={"provider_routes": services}), patch.object(
                httpx, "AsyncClient", side_effect=lambda *a, **kw: async_client(transport=transport, **kw)), patch.object(
                asr, "duration", return_value=1), patch.object(tts, "REWRITE", True):
            media = temp_root("provider-media-") / "fixture.wav"
            media.write_bytes(b"fixture")
            check("搜索、语音转写、合成与改写的入口均使用独立路由",
                  "资料" in await web.search("测试") and (await asr.transcribe(media))["text"] == "测试转写"
                  and len(await tts._pcm_deepseek("测试")) == 2000
                  and json.loads(await tts.spoken_script("测试")) == {"ok": True})
            check("外围服务凭证只发给各自端点", [(api.split("/")[-1], auth) for api, auth, _ in calls[-4:]] == [
                ("search", "Bearer fx-search"), ("asr", "Bearer fx-asr"),
                ("speak", "Bearer fx-tts_deepseek"), ("rewrite", "Bearer fx-speech_rewrite")])

        bailian = {
            "search": {
                "api": "https://bailian.invalid/compatible-mode/v1/chat/completions",
                "key_ref": "bailian",
                "model": "qwen3.8-flash",
            },
            "asr": {
                "api": "https://bailian.invalid/api/v1/services/aigc/multimodal-generation/generation",
                "key_ref": "bailian",
                "model": "qwen-audio-3.0-asr-flash",
            },
            "tts_dashscope": {
                "api": "https://bailian.invalid/api/v1/services/audio/tts/SpeechSynthesizer",
                "key_ref": "bailian",
                "model": "qwen-audio-3.0-tts-plus",
            },
        }
        validate_services(bailian)
        with patch.object(llm.keys, "get", side_effect=lambda k: "fx-" + k), patch.object(
                config, "load", return_value={"provider_routes": bailian, "tts": {"provider": "dashscope"}}), patch.object(
                httpx, "AsyncClient", side_effect=lambda *a, **kw: async_client(transport=transport, **kw)), patch.object(
                asr, "duration", return_value=1), patch.object(public_http, "_resolve_global_ips", return_value=["fixture"]):
            media = temp_root("provider-bailian-") / "fixture.wav"
            media.write_bytes(b"RIFFdata")
            pcm = await tts._pcm_dashscope("你好")
            check("百炼联网搜索走 enable_search 分支", "百炼联网结果" in await web.search("新闻", 2))
            check("百炼 ASR 走 multimodal-generation 并解析 sentence.text",
                  (await asr.transcribe(media))["text"] == "百炼转写结果")
            check("百炼 TTS 解析流式 WAV 头并提取裸 PCM", pcm == b"\x01\x02" * 1000)

        bailian_route = ModelRoute(
            "https://token-plan.cn-beijing.maas.aliyuncs.com/compatible-mode/v1/chat/completions",
            "openai_compatible",
            "qwen_token_plan",
        )
        other_route = ModelRoute("https://chat.invalid/chat", "openai_compatible", "chat")
        ds_route = ModelRoute("https://api.deepseek.com/v1/chat/completions", "deepseek", "deepseek")
        check("百炼兼容模型关闭思考透传 enable_thinking=False，开启时不强设，非百炼不注入",
              bailian_route.request_fields(messages, thinking=False).get("enable_thinking") is False
              and "enable_thinking" not in bailian_route.request_fields(messages, thinking=True)
              and "enable_thinking" not in other_route.request_fields(messages, thinking=False))
        rf_ns = bailian_route.request_fields(messages, thinking=True, native_search=True, thinking_budget=256)
        rf_ds = ds_route.request_fields(messages, thinking=True, native_search=True, thinking_budget=256)
        rf_other = other_route.request_fields(messages, thinking=True, native_search=True, thinking_budget=256)
        check("百炼 native_search 与 thinking_budget 仅对 aliyuncs 透传",
              rf_ns.get("enable_search") is True and rf_ns.get("thinking_budget") == 256
              and "enable_search" not in rf_ds and "thinking_budget" not in rf_ds
              and "enable_search" not in rf_other and "thinking_budget" not in rf_other,
              f"ns={rf_ns} ds={rf_ds} other={rf_other}")

        seen_payloads: list[dict] = []

        async def _capture_transport(request: httpx.Request) -> httpx.Response:
            seen_payloads.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(200, json={"choices": [{"message": {"content": "总结结果"}}]})

        ns_llm = llm.LLM(
            temp_root("provider-ns-") / "ns.db",
            api=bailian_route.api,
            model="qwen4-max",
            temperature=1.0,
            max_tokens=200,
            thinking=True,
            summary_model="qwen3.8-flash",
            summary_max=200,
            summary_retry="qwen3.8-flash",
            summary_thinking=False,
            route=bailian_route,
            summary_route=bailian_route,
            native_search=True,
            thinking_budget=128,
        )
        ns_llm.key_fn = lambda: "fx-qwen"
        with patch.object(llm.keys, "get", return_value="fx-qwen"), patch.object(
                httpx, "AsyncClient",
                side_effect=lambda *a, **kw: async_client(transport=httpx.MockTransport(_capture_transport), **kw)):
            await ns_llm.summarize(messages)
        check("summarize 调用不透传 enable_search 与 chat thinking_budget",
              len(seen_payloads) == 1
              and "enable_search" not in seen_payloads[0]
              and "thinking_budget" not in seen_payloads[0],
              str(seen_payloads))

        seen_payloads.clear()
        tool_messages = [
            {"role": "user", "content": "看下旧事"},
            {"role": "assistant", "content": "", "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "recall", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "c1", "content": "水彩短片"},
        ]

        async def _sse_transport(request: httpx.Request) -> httpx.Response:
            seen_payloads.append(json.loads(request.content.decode("utf-8")))
            body = 'data: {"choices":[{"delta":{"content":"好的"},"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n'
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=body.encode("utf-8"))

        with patch.object(llm.keys, "get", return_value="fx-qwen"), patch.object(
                httpx, "AsyncClient",
                side_effect=lambda *a, **kw: async_client(transport=httpx.MockTransport(_capture_transport), **kw)):
            await ns_llm.complete(messages, purpose="chat")
            await ns_llm.complete(tool_messages, purpose="chat")
        with patch.object(llm.keys, "get", return_value="fx-qwen"), patch.object(
                httpx, "AsyncClient",
                side_effect=lambda *a, **kw: async_client(transport=httpx.MockTransport(_sse_transport), **kw)):
            await ns_llm.stream(messages)
            await ns_llm.stream(tool_messages)
        check("complete/stream 首轮透传 enable_search，含 role=tool 的二轮自动关闭",
              len(seen_payloads) == 4
              and seen_payloads[0].get("enable_search") is True
              and "enable_search" not in seen_payloads[1]
              and seen_payloads[2].get("enable_search") is True
              and "enable_search" not in seen_payloads[3],
              str([p.get("enable_search") for p in seen_payloads]))

        sf_asr = {
            "asr": {
                "api": "https://sf.invalid/v1/audio/transcriptions",
                "key_ref": "siliconflow",
                "model": "FunAudioLLM/SenseVoiceSmall",
            }
        }
        validate_services(sf_asr)
        with patch.object(llm.keys, "get", side_effect=lambda k: "fx-" + k), patch.object(
                config, "load", return_value={"provider_routes": sf_asr}), patch.object(
                httpx, "AsyncClient", side_effect=lambda *a, **kw: async_client(transport=transport, **kw)), patch.object(
                asr, "duration", return_value=1):
            media = temp_root("provider-sf-asr-") / "fixture.wav"
            media.write_bytes(b"RIFFdata")
            check("硅基流动 ASR 走 /audio/transcriptions multipart 并携带 model",
                  (await asr.transcribe(media))["text"] == "硅基流动转写结果")

        moon_route = ModelRoute(
            "https://api.moonshot.cn/v1/chat/completions",
            "openai_compatible",
            "kimi",
        )
        rf_moon_on = moon_route.request_fields(tool_messages, thinking=True, reasoning_effort="low")
        rf_moon_off = moon_route.request_fields(messages, thinking=False, reasoning_effort="low")
        rf_moon_empty = moon_route.request_fields(messages, thinking=True, reasoning_effort="")
        moon_tc_msgs = [
            {"role": "assistant", "content": "", "reasoning_content": "想查一下",
             "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "recall", "arguments": "{}"}}]},
            {"role": "assistant", "content": "普通回复", "reasoning_content": "内部思考"},
        ]
        rf_moon_tc = moon_route.request_fields(moon_tc_msgs, thinking=True, reasoning_effort="low")
        rf_other_tc = other_route.request_fields(moon_tc_msgs, thinking=True, reasoning_effort="low")
        check("Moonshot 透传 reasoning_effort 并仅对含 tool_calls 消息保留 reasoning_content",
              rf_moon_on.get("reasoning_effort") == "low"
              and "reasoning_effort" not in rf_moon_off
              and "reasoning_effort" not in rf_moon_empty
              and rf_moon_tc["messages"][0].get("reasoning_content") == "想查一下"
              and "reasoning_content" not in rf_moon_tc["messages"][1]
              and "reasoning_content" not in rf_other_tc["messages"][0],
              f"on={rf_moon_on} tc={rf_moon_tc} other={rf_other_tc}")

        seen_payloads.clear()
        kimi_llm = llm.LLM(
            temp_root("provider-kimi-") / "kimi.db",
            api=moon_route.api,
            model="kimi-k3.2-flash",
            temperature=1.0,
            max_tokens=200,
            thinking=True,
            summary_model="Qwen/Qwen3-30B-A3B-Instruct-2507",
            summary_max=200,
            summary_retry="Qwen/Qwen3.5-9B",
            summary_thinking=False,
            route=moon_route,
            summary_route=other_route,
            reasoning_effort="low",
        )
        kimi_llm.key_fn = lambda: "fx-kimi"
        with patch.object(llm.keys, "get", return_value="fx-sf"), patch.object(
                httpx, "AsyncClient",
                side_effect=lambda *a, **kw: async_client(transport=httpx.MockTransport(_capture_transport), **kw)):
            await kimi_llm.complete(messages, purpose="chat")
            await kimi_llm.summarize(messages)
        with patch.object(llm.keys, "get", return_value="fx-sf"), patch.object(
                httpx, "AsyncClient",
                side_effect=lambda *a, **kw: async_client(transport=httpx.MockTransport(_sse_transport), **kw)):
            await kimi_llm.stream(messages)
        check("LLM complete/stream 透传 chat reasoning_effort，summarize 不透传",
              len(seen_payloads) == 3
              and seen_payloads[0].get("reasoning_effort") == "low"
              and "reasoning_effort" not in seen_payloads[1]
              and seen_payloads[2].get("reasoning_effort") == "low",
              str([p.get("reasoning_effort") for p in seen_payloads]))

        retry_state = {"calls": 0, "sleeps": []}

        async def _sse_429_transport(request: httpx.Request) -> httpx.Response:
            retry_state["calls"] += 1
            if retry_state["calls"] == 1:
                return httpx.Response(429, headers={"Retry-After": "1"}, text="rate limited")
            body = (
                'data: {"choices":[{"delta":{"content":"重试成功"},"finish_reason":"stop"}]}\n\n'
                'data: {"choices":[],"usage":{"prompt_tokens":10,"completion_tokens":2}}\n\n'
                'data: [DONE]\n\n'
            )
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=body.encode("utf-8"))

        async def _fake_sleep(secs: float) -> None:
            retry_state["sleeps"].append(secs)

        with patch.object(llm.keys, "get", return_value="fx-kimi"), patch.object(
                llm.asyncio, "sleep", side_effect=_fake_sleep), patch.object(
                httpx, "AsyncClient",
                side_effect=lambda *a, **kw: async_client(transport=httpx.MockTransport(_sse_429_transport), **kw)):
            stream_res = await kimi_llm.stream(messages)
        check("LLM stream 首字前遇 429 按 Retry-After 退避重试并成功",
              stream_res.get("content") == "重试成功"
              and retry_state["calls"] == 2
              and retry_state["sleeps"] == [1.0],
              f"res={stream_res!r} state={retry_state!r}")

        keenable = {
            "search": {"api": "https://api.keenable.ai/v1/search", "key_ref": "keenable"},
            "web_fetch": {"api": "https://api.keenable.ai/v1/fetch", "key_ref": "keenable"},
        }
        validate_services(keenable)
        with patch.object(llm.keys, "get", side_effect=lambda k: "fx-" + k), patch.object(
                config, "load", return_value={"provider_routes": keenable}), patch.object(
                httpx, "AsyncClient", side_effect=lambda *a, **kw: async_client(transport=transport, **kw)), patch.object(
                web, "_safe_async", return_value=True):
            ks_out = await web.search("测试", 3)
            kf_out = await web.web_open(None, "https://example.com/doc")
            check("Keenable /v1/search 正确传参并格式化 published_at/snippet",
                  "Keenable 结果（2026-12-28）" in ks_out and "外网摘要内容" in ks_out, ks_out)
            check("Keenable /v1/fetch 提取 Markdown 正文",
                  kf_out.startswith("[标题] 示例文档\n[正文]\n# 示例标题"), kf_out)

        import sqlite3
        from contextlib import closing
        usage_db = temp_root("provider-usage-") / "usage.db"
        await conversation_store.initialize(usage_db)
        await http_client.record_usage(
            usage_db, "qwen4-max",
            {"prompt_tokens": 1084, "completion_tokens": 2, "prompt_tokens_details": {"cached_tokens": 1024}},
            1000, "chat",
        )
        with closing(sqlite3.connect(usage_db)) as con:
            row = con.execute("SELECT cache_hit, cache_miss FROM usage").fetchone()
        check("record_usage 兼容 OpenAI/百炼 cached_tokens 并正确计算 cache_miss", row == (1024, 60), str(row))

    # 回归：keys.py 切换路径/删文件清缓存 + http_client 429 Retry-After + close_all 统一关闭 + tts 实时配置与 route.model 优先
    kdir = temp_root("keys-cache-")
    k1, k2 = kdir / "k1.json", kdir / "k2.json"
    k1.write_text('{"tok":"alpha"}', encoding="utf-8")
    k2.write_text('{"tok":"beta"}', encoding="utf-8")
    orig_keys_path = llm.keys.paths.KEYS
    try:
        llm.keys.paths.KEYS = k1
        v1 = llm.keys.get("tok")
        llm.keys.paths.KEYS = k2
        v2 = llm.keys.get("tok")
        k2.unlink()
        v3 = llm.keys.get("tok")
        check("keys.py 切换路径与删文件后缓存正确失效", (v1, v2, v3) == ("alpha", "beta", ""), str((v1, v2, v3)))
    finally:
        llm.keys.paths.KEYS = orig_keys_path

    hc_state = {"calls": 0, "sleeps": []}
    def _hc_429(req: httpx.Request) -> httpx.Response:
        hc_state["calls"] += 1
        if hc_state["calls"] == 1:
            return httpx.Response(429, headers={"Retry-After": "0.02"}, text="busy")
        return httpx.Response(200, json={"ok": True})
    async def _hc_sleep(s: float) -> None:
        hc_state["sleeps"].append(s)
    with patch.object(http_client.asyncio, "sleep", side_effect=_hc_sleep), patch.object(
            httpx, "AsyncClient", side_effect=lambda *a, **kw: async_client(transport=httpx.MockTransport(_hc_429), **kw)):
        hr = await http_client.request("GET", "https://hc.invalid/ping", retries=1, backoff=1.0)
        check("http_client 429 尊重 Retry-After 头", hr.status_code == 200 and hc_state["sleeps"] == [0.02], str(hc_state))

    lc = llm._http()
    wc = web._http()
    await http_client.close_all()
    check("http_client.close_all 统一回收 llm 与 web 共享客户端", lc.is_closed and wc.is_closed, f"llm={lc.is_closed} web={wc.is_closed}")

    tts_models = []
    def _tts_cap(req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith("SpeechSynthesizer"):
            tts_models.append(json.loads(req.content).get("model"))
            return httpx.Response(200, json={"output": {"audio": {"url": "https://audio.invalid/out.wav"}}})
        wav = b"RIFF\xbf\xff\xff\x7fWAVEfmt " + (16).to_bytes(4, "little") + b"\x00" * 16 + b"data\xbf\xff\xff\x7f" + (b"\x01\x02" * 1000)
        return httpx.Response(200, content=wav)
    dyn_cfg = {
        "provider_routes": {"tts_dashscope": {"api": "https://b.invalid/api/v1/services/audio/tts/SpeechSynthesizer", "key_ref": "bailian", "model": "route-tts-model"}},
        "tts": {"provider": "dashscope", "dashscope_model": "cfg-tts-model", "voice": "xiaochen", "breeze_voice": "voc_dyn"},
    }
    with patch.object(public_http, "_resolve_global_ips", return_value=["fixture"]), patch.object(llm.keys, "get", return_value="fx-b"), patch.object(config, "load", return_value=dyn_cfg), patch.object(
            httpx, "AsyncClient", side_effect=lambda *a, **kw: async_client(transport=httpx.MockTransport(_tts_cap), **kw)):
        await tts._pcm_dashscope("你好")
        check("tts._pcm_dashscope 优先采用 provider_routes.tts_dashscope.model 且 voice_for 实时跟随配置",
              tts_models == ["route-tts-model"] and tts.voice_for("zhipu") == "xiaochen" and tts.voice_for("breeze") == "voc_dyn",
              f"models={tts_models} zhipu={tts.voice_for('zhipu')} breeze={tts.voice_for('breeze')}")

    # TokenHub 全链路契约：推理保留 / hy-asr-3.0 / MiniMax Speech 2.8
    th_route = ModelRoute("https://tokenhub.tencentmaas.com/v1/chat/completions", "openai_compatible", "tokenhub")
    th_fields = th_route.request_fields(
        [
            {"role": "assistant", "content": "", "reasoning_content": "工具思考", "tool_calls": [{"id": "t1"}]},
            {"role": "assistant", "content": "普通回复", "reasoning_content": "应剥离"},
        ],
        thinking=True,
    )
    check("TokenHub 路由保留 tool_calls 轮 reasoning_content 并剥离普通轮",
          th_fields["messages"][0].get("reasoning_content") == "工具思考"
          and "reasoning_content" not in th_fields["messages"][1],
          str(th_fields["messages"]))

    validate_services({"tts_minimax": {"api": "", "key_ref": "", "model": ""}})
    mm_default = service_route("tts_minimax", {})
    check("service_route(tts_minimax) 默认指向 TokenHub sync_tts 且使用 tokenhub 凭证",
          mm_default.api == "https://tokenhub.tencentmaas.com/v1/wand/minimax-tts/sync_tts"
          and mm_default.key_ref == "tokenhub",
          str(mm_default))

    th_asr_seen = []
    def _th_asr_handle(req: httpx.Request) -> httpx.Response:
        th_asr_seen.append((str(req.url), req.headers.get("authorization"), json.loads(req.content)))
        return httpx.Response(200, json={"status": "completed", "output": {"text": "混元转写成功"}})

    wav_sample = temp_root("th-asr-") / "sample.wav"
    wav_sample.write_bytes(b"RIFF" + b"\x00" * 100)
    th_asr_cfg = {
        "provider_routes": {
            "asr": {
                "api": "https://tokenhub.tencentmaas.com/v1/tenlai/asrproxy/hy/sentence_recognition",
                "key_ref": "tokenhub",
                "model": "hy-asr-3.0",
            }
        }
    }
    async with async_client(transport=httpx.MockTransport(_th_asr_handle)) as th_http:
        with patch.object(asr, "duration", return_value=1.0), patch.object(
                llm.keys, "get", side_effect=lambda k: "fx-" + k), patch.object(
                config, "load", return_value=th_asr_cfg), patch.object(
                httpx, "AsyncClient", side_effect=lambda *a, **kw: async_client(transport=httpx.MockTransport(_th_asr_handle), **kw)):
            th_asr_out = await asr.transcribe(wav_sample)
    asr_payload = th_asr_seen[-1][2] if th_asr_seen else {}
    check("TokenHub hy-asr-3.0 发送 source_type=1/data/data_len 并解析 output.text",
          th_asr_out == {"text": "混元转写成功", "error": ""}
          and asr_payload.get("model") == "hy-asr-3.0"
          and asr_payload.get("source_type") == 1
          and asr_payload.get("data_len") == wav_sample.stat().st_size
          and bool(asr_payload.get("data")),
          f"out={th_asr_out} payload_keys={sorted(asr_payload.keys())}")

    mm_seen = []
    mm_mode = {"status_code": 0}
    def _mm_tts_handle(req: httpx.Request) -> httpx.Response:
        mm_seen.append((str(req.url), req.headers.get("authorization"), json.loads(req.content)))
        return httpx.Response(200, json={
            "base_resp": {"status_code": mm_mode["status_code"], "status_msg": "ok" if mm_mode["status_code"] == 0 else "err"},
            "data": {"audio": (b"\x01\x02" * 1000).hex()},
            "extra_info": {"audio_format": "pcm"},
        })

    mm_cfg = {
        "provider_routes": {
            "tts_minimax": {"api": "", "key_ref": "", "model": "minimax-speech-2.8-hd"},
        },
        "tts": {
            "provider": "minimax",
            "minimax_model": "minimax-speech-2.8-turbo",
            "minimax_voice": "custom_voice_01",
            "minimax_speed": 1.1,
            "minimax_emotion": "calm",
        },
    }
    with patch.object(llm.keys, "get", side_effect=lambda k: "fx-" + k), patch.object(
            config, "load", return_value=mm_cfg), patch.object(
            httpx, "AsyncClient", side_effect=lambda *a, **kw: async_client(transport=httpx.MockTransport(_mm_tts_handle), **kw)):
        mm_pcm = await tts._pcm_minimax("测试一下")
        mm_mode["status_code"] = 1004
        mm_fail = await tts._pcm_minimax("失败用例")
    mm_payload = mm_seen[0][2] if mm_seen else {}
    check("tts._pcm_minimax 传参、hex 解码、route.model 覆盖与错误码拒收正常",
          mm_pcm == b"\x01\x02" * 1000
          and mm_fail is None
          and mm_payload.get("model") == "minimax-speech-2.8-hd"
          and mm_payload.get("voice_setting", {}).get("voice_id") == "custom_voice_01"
          and mm_payload.get("voice_setting", {}).get("speed") == 1.1
          and mm_payload.get("voice_setting", {}).get("emotion") == "calm",
          f"pcm_len={len(mm_pcm or b'')} fail={mm_fail} payload={mm_payload}")
    return report()


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
