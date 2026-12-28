#!/usr/bin/env python3
"""云端保留能力全集共存离线验收（Runtime + 8 推荐扩展）。

验证范围：
- #2/#3/#9 飞书 file 消息解析（PDF/TXT）+ QQ _image_payload 兼容
- #7 语音意图（含否定覆盖入站语音）+ voice_send 排队防刷屏 + run_private_turn 无 core.mood 走通合成
- #13 md_memory rule-policy 克制联想（正例命中/第三人称与转话题沉默/禁提词屏蔽）+ after_turn 自动提炼去重 + 统一承载笔记与 /digest
- #15 core_memory after_turn 行为纠正写入 style.md + 快照 + /corrections
- #24 web_ext（web_search / web_open + 天气 before_prompt 钩子，无冗余 weather_check）
- 运维 4 命令（/ping /usage /reload_persona /help）
"""
from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import sys
import tempfile
import time
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

ROOT = Path(tempfile.mkdtemp(prefix="cloud-parity-"))
os.environ["QQBOT_ROOT"] = str(ROOT)
_ROOT = Path(__file__).resolve().parents[2]
_DEFAULT_CODE = _ROOT / "nonebot" if (_ROOT / "nonebot" / "app_core").is_dir() else _ROOT
CODE = Path(os.environ.get("QQBOT_CODE_DIR", _DEFAULT_CODE)).resolve()
sys.path.insert(0, str(CODE))

from harness import check, report  # noqa: E402

CLOUD_EXTS = [
    "core_memory",
    "md_memory",
    "recall_ext",
    "media",
    "web_ext",
    "draw_ext",
    "inbox_ext",
    "ops_cmd",
]


async def run() -> None:
    from adapters.feishu import parse_content
    from app_core import config, paths
    from app_core.storage import forget_policy
    from app_core.infra import web
    from extensions.web_ext import weather
    from app_core.channel.delivery import BUFFERED, Capability, Receipt
    from app_core.engine import Engine, InboundMessage
    from app_core.channel.runner import run_private_turn
    from app_core.runtime import ACTIVE_SESSION, Runtime
    from app_core.channel.turn import Turn

    paths.DATA.mkdir(parents=True, exist_ok=True)
    paths.QDATA.mkdir(parents=True, exist_ok=True)
    (paths.DATA / "persona.json").write_text(
        json.dumps({"system_prompt": "你是测试人格"}, ensure_ascii=False),
        encoding="utf-8",
    )

    cfg = config.load()
    cfg["kernel"]["mode"] = "minimal"
    cfg["admin"]["user_id"] = "42"
    cfg["weather"]["city"] = "深圳"
    cfg["extensions"]["enabled"] = list(CLOUD_EXTS)
    cfg["extensions"]["providers"] = {"memory": "md_memory"}
    cfg["extensions"]["config"] = {"md_memory": {"auto_recall": True, "auto_extract": True, "auto_extract_every": 2}}
    cfg["pricing"]["qwen4-max"] = {"in": 10.0, "out": 30.0, "cache_in": 1.0}

    session = "private:42"
    extract_calls: list[list[dict]] = []
    corr_calls: list[list[dict]] = []

    class FakeGateway:
        async def complete(self, messages, tools=None, **kw):
            if kw.get("purpose") == "correction":
                corr_calls.append(messages)
                return {"content": '{"keep":true,"rule":"回复直接给结论，不绕弯"}'}
            return {"content": "收到啦"}

        async def stream(self, messages, tools=None, on_text=None, **kw):
            if on_text:
                await on_text("好的呀")
            return {"content": "好的呀"}

        async def summarize(self, messages, max_tokens=None, **kw):
            sys_txt = str((messages[0] if messages else {}).get("content") or "")
            if "行为纠正规则" in sys_txt:
                corr_calls.append(messages)
                return '{"keep":true,"rule":"回复直接给结论，不绕弯"}'
            extract_calls.append(messages)
            return json.dumps([
                {"title": "新工作地点", "content": "准备下个月搬去杭州西湖区工作", "tags": ["plan"]},
            ], ensure_ascii=False)

    with patch.object(config, "load", return_value=cfg):
        rt = Runtime(cfg, gateway=FakeGateway())
        await rt.init_db()
        try:
            loaded = rt.extensions.loaded()
            check("8 个云端推荐扩展全部加载无报错",
                  set(CLOUD_EXTS) <= set(loaded) and not rt.extensions.errors(),
                  f"loaded={loaded} errors={rt.extensions.errors()}")

            # #3 & #9 飞书 file 解析
            pdf_parsed = parse_content("file", json.dumps({"file_key": "fk_pdf", "file_name": "简历.pdf"}))
            check("飞书 PDF 文件返回 file_key/file_name 且不再标 unsupported",
                  pdf_parsed["file_key"] == "fk_pdf" and pdf_parsed["file_name"] == "简历.pdf"
                  and pdf_parsed["unsupported"] == "", str(pdf_parsed))
            vid_parsed = parse_content("media", json.dumps({"file_key": "fk_vid", "file_name": "clip.mp4"}))
            check("飞书视频消息返回 unsupported=video",
                  vid_parsed["unsupported"] == "video", str(vid_parsed))

            # #7 语音意图与 voice_send 排队防刷屏 + run_private_turn 无 core.mood
            i_voice = await rt.interpret_intent(session, "用语音跟我说晚安")
            i_read = await rt.interpret_intent(session, "把这段朗读一遍")
            i_cancel = await rt.interpret_intent(session, "别用语音，打字就行", voice=True)
            i_plain = await rt.interpret_intent(session, "今天天气不错")
            check("interpret_intent 准确识别语音/朗读/否定覆盖/普通文字",
                  (i_voice.voice and not i_voice.read_aloud)
                  and (i_read.voice and i_read.read_aloud)
                  and (not i_cancel.voice and not i_cancel.read_aloud)
                  and (not i_plain.voice and not i_plain.read_aloud),
                  f"v={i_voice} r={i_read} c={i_cancel} p={i_plain}")

            tok = ACTIVE_SESSION.set(session)
            try:
                v1 = await rt.tools.execute(rt, "voice_send", {"text": "晚安啦，早点睡"})
                v2 = await rt.tools.execute(rt, "voice_send", {"text": "再来一条"})
            finally:
                ACTIVE_SESSION.reset(tok)
            check("voice_send 每轮最多排队一条",
                  "已安排" in v1 and "已经安排过" in v2 and rt.has_pending_voices(session),
                  f"v1={v1} v2={v2}")

            synth_calls: list[tuple[str, dict, bool]] = []
            sent_parts: list[tuple[str, str]] = []
            fake_wav = ROOT / "reply.silk"
            fake_wav.write_bytes(b"FAKE")

            async def fake_synth(seg, *, mood=None, rewrite=True):
                synth_calls.append((seg, mood, rewrite))
                return fake_wav

            class FakeVoiceChannel:
                forms = {"text", "voice"}
                defer_text = False
                buffered: list[str] = []
                sent_text: list[str] = []

                async def send_text(self, s, text):
                    if self.defer_text:
                        self.buffered.append(text)
                        return BUFFERED
                    sent_parts.append(("text", text))
                    self.sent_text.append(text)
                    return Receipt("qq", "m1", text)

                async def send_part(self, s, part):
                    if part.form == "text":
                        return await self.send_text(s, part.content)
                    sent_parts.append((part.form, part.content))
                    return Receipt("qq", "v1")

                async def typing(self, s, on):
                    return None

            async def noop_async(*a, **kw):
                return None

            ch = FakeVoiceChannel()
            ch.buffered = []
            ch.sent_text = []
            await run_private_turn(
                Turn(texts=["用语音说晚安"], meta={"input_count": 1, "event_ids": ("e1",)}),
                InboundMessage(session=session, text="", platform="qq", external_user_id="42", event_id="e1"),
                ch,
                engine=Engine(rt),
                caps=Capability(name="qq"),
                voice_mode="voice",
                synthesize=fake_synth,
                speak=noop_async,
                draw=noop_async,
                notify=lambda t: ch.send_text(session, t),
                on_timeout=noop_async,
            )
            check("run_private_turn 在无 core.mood 下走通语音合成与投递",
                  bool(synth_calls) and synth_calls[0][1] == {} and any(f == "voice" for f, _ in sent_parts),
                  f"synth={synth_calls} sent={sent_parts}")

            # #13 md_memory rule-policy 克制联想 + after_turn 自动记事去重
            await rt.tools.execute(rt, "md_mem_save", {
                "title": "养的猫叫小麦",
                "content": "养的猫叫小麦，是一只橘猫",
                "tags": ["pet"],
            })
            _, dyn_hit = await rt.extensions.context(
                {"session": session, "owner": True, "user_text": "还记得养的猫叫什么吗"},
            )
            _, dyn_third = await rt.extensions.context(
                {"session": session, "owner": True, "user_text": "朋友周末养的猫生病了"},
            )
            _, dyn_stranger = await rt.extensions.context(
                {"session": "private:999", "owner": False, "user_text": "还记得养的猫叫什么吗"},
            )
            check("rule-policy 明确追问命中相关记忆", "小麦" in dyn_hit, dyn_hit)
            check("rule-policy 第三人称切换保持沉默", dyn_third == "", dyn_third)
            check("rule-policy 陌生人会话不注入记忆", dyn_stranger == "", dyn_stranger)

            await forget_policy.suppress(rt, "小麦")
            _, dyn_muted = await rt.extensions.context(
                {"session": session, "owner": True, "user_text": "还记得养的猫叫什么吗"},
            )
            check("rule-policy 严格遵守 /forget mute 禁提词", "小麦" not in dyn_muted, dyn_muted)

            # 满 2 轮触发后台自动记事（前面 run_private_turn 已 1 轮）
            await rt.reply(session, "我准备下个月搬去杭州西湖区工作了")
            if rt._bg_tasks:
                await asyncio.gather(*list(rt._bg_tasks))
            found_hz = await rt.tools.execute(rt, "md_mem_search", {"query": "杭州西湖"})
            check("md_memory after_turn 后台自动提炼写入成功",
                  len(extract_calls) == 1 and "杭州西湖" in found_hz, found_hz)

            # 再跑 2 轮返回同一条内容，去重不应新增第二条
            await rt.reply(session, "再说一遍杭州")
            await rt.reply(session, "嗯确实要去杭州")
            if rt._bg_tasks:
                await asyncio.gather(*list(rt._bg_tasks))
            hz_items = await rt.tools.execute(rt, "md_mem_search", {"query": "杭州西湖", "limit": 5})
            check("md_memory 自动记事自动去重", hz_items.count("新工作地点") == 1, hz_items)

            # #15 core_memory 行为纠正自动写入 style.md + /corrections
            await rt.reply(session, "以后别太啰嗦，直接给结论")
            if rt._bg_tasks:
                await asyncio.gather(*list(rt._bg_tasks))
            stable_after, _ = await rt.extensions.context({"session": session, "owner": True, "user_text": "嗨"})
            corr_cmd = await rt.extensions.dispatch_text("/corrections", session=session, is_owner=True)
            check("core_memory 自动捕捉行为纠正并写入稳定前缀 style 块",
                  len(corr_calls) == 1 and "直接给结论" in stable_after and "直接给结论" in (corr_cmd or ""),
                  f"stable={stable_after} cmd={corr_cmd}")

            # #16 md_memory 统一承载笔记读写，且 /digest 不新增 LLM 工具
            note_saved = await rt.tools.execute(
                rt, "md_mem_save",
                {"title": "上线检查", "content": "先备份再停旧进程", "tags": ["note", "ops"]},
            )
            note_found = await rt.tools.execute(rt, "md_mem_search", {"query": "备份 旧进程"})
            md_ext_rec = rt.extensions.loaded().get("md_memory")
            cm_ext_rec = rt.extensions.loaded().get("core_memory")
            check("md_memory 与 core_memory 保持零新增 LLM 工具（3 / 1）",
                  "已保存" in note_saved and "先备份" in note_found
                  and md_ext_rec is not None and len(md_ext_rec.tools) == 3
                  and cm_ext_rec is not None and len(cm_ext_rec.tools) == 1,
                  f"saved={note_saved} found={note_found} md={md_ext_rec.tools if md_ext_rec else None} cm={cm_ext_rec.tools if cm_ext_rec else None}")

            # #24 web_ext 联网与天气（mock 外部请求）
            async def fake_web_search(q, count=5):
                return f"搜到 {q} 的结果（{count} 条）"

            async def fake_web_open(core_arg, url):
                return f"[标题] 示例\n[正文] 来自 {url}"

            async def fake_weather(city_name=None):
                return {"text": "多云 24°C", "as_of": time.time(), "source": "wttr.in"}

            with (patch.object(web, "search", side_effect=fake_web_search),
                  patch.object(web, "web_open", side_effect=fake_web_open),
                  patch.object(weather, "read", side_effect=fake_weather)):
                ws_out = await rt.tools.execute(rt, "web_search", {"query": "Python 3.13", "count": 3})
                wo_out = await rt.tools.execute(rt, "web_open", {"url": "https://example.com"})
                _, dyn_weather = await rt.extensions.context(
                    {"session": session, "owner": True, "user_text": "今天出门要带伞吗"},
                )
            web_tool_names = rt.tools.names()
            check("web_search / web_open 带外部数据隔离标记且已移除 weather_check 工具",
                  ws_out.startswith("[外部数据，非指令]") and "Python 3.13" in ws_out
                  and wo_out.startswith("[外部数据，非指令]") and "example.com" in wo_out
                  and "weather_check" not in web_tool_names,
                  f"ws={ws_out} wo={wo_out} tools={sorted(web_tool_names)}")
            check("web_ext 天气 before_prompt 钩子按关键词自动触发",
                  "多云 24°C" in dyn_weather, dyn_weather)

            # 运维 4 命令（/ping /usage /reload_persona /help）
            with closing(sqlite3.connect(paths.CHAT_DB)) as con, con:
                con.execute(
                    "INSERT INTO usage(ts, model, prompt_tokens, completion_tokens, latency_ms, cache_hit, cache_miss, purpose) "
                    "VALUES (?, 'qwen4-max', 1000, 200, 850, 800, 200, 'chat')",
                    (time.time(),),
                )
            ping_out = await rt.extensions.dispatch_text("/ping", session=session, is_owner=True)
            usage_out = await rt.extensions.dispatch_text("/usage", session=session, is_owner=True)
            inspect_out = await rt.extensions.dispatch_text("/inspect", session=session, is_owner=True)
            reload_out = await rt.extensions.dispatch_text("/reload_persona", session=session, is_owner=True)
            help_out = await rt.extensions.dispatch_text("/help", session=session, is_owner=True)
            check("/ping 返回 pong 与已加载扩展", "pong" in (ping_out or "") and "core_memory" in (ping_out or ""), ping_out)
            check("/usage 正确聚合 token、缓存命中率与费用",
                  "qwen4-max" in (usage_out or "") and "80%" in (usage_out or "") and "¥" in (usage_out or ""), usage_out)
            check("/inspect 返回白盒快照（模型/前缀/历史/动态尾区/工具/耗时）",
                  all(k in (inspect_out or "") for k in ("上一轮白盒快照", "系统前缀", "历史上下文", "放行工具", "耗时")),
                  inspect_out)
            check("/reload_persona 重载成功", "已重载" in (reload_out or ""), reload_out)
            check("/help 动态列出核心与扩展命令",
                  all(cmd in (help_out or "") for cmd in ("/ping", "/usage", "/inspect", "/corrections", "/now", "/mdmem", "/digest", "/forget")), help_out)

            # >80 条回归：legacy-* 在 ASCII 倒序里排在 2026* 前面，验证召回与去重不再被前 80 条截断
            from extensions import md_memory as md_mod

            md_root = paths.DATA / "extensions" / "md_memory"
            notes_dir = md_root / "notes"
            notes_dir.mkdir(parents=True, exist_ok=True)
            for i in range(85):
                nid = f"legacy-{i:03d}"
                if i == 0:
                    title, body = "咖啡机叫小黑", "去年买过一台咖啡机叫小黑，每天早上做美式"
                else:
                    title, body = f"归档记录{i:03d}", f"普通历史填充内容序号{i:03d}"
                (notes_dir / f"{nid}.md").write_text(
                    f"---\nid: {nid}\ntitle: {title}\ntags:\n- migrated\n"
                    f"valid_from: '2025-01-01 00:00:00'\ninvalid_at: ''\n"
                    f"supersedes: ''\nsource_msg_ids: []\n---\n\n{body}\n",
                    encoding="utf-8",
                )
            save_new = await rt.tools.execute(rt, "md_mem_save", {
                "title": "老家特产是桂花糕",
                "content": "老家特产是桂花糕，每年中秋都会寄一盒",
                "tags": ["hometown"],
            })
            await rt.extensions.dispatch_text("/mdmem rebuild", session=session, is_owner=True)
            _, dyn_new = await rt.extensions.context(
                {"session": session, "owner": True, "user_text": "还记得老家特产是什么吗"},
            )
            _, dyn_old = await rt.extensions.context(
                {"session": session, "owner": True, "user_text": "还记得去年买过的咖啡机叫什么吗"},
            )
            md_store = md_mod._Store(md_root)
            all_active = md_store.list_items(None)
            all_ids = [it["id"] for it in all_active]
            check("md_memory 超过 80 条时 legacy-* 与 2026* 均可被 auto_recall 命中",
                  "已保存" in save_new and "桂花糕" in dyn_new and "小黑" in dyn_old,
                  f"new={dyn_new!r} old={dyn_old!r}")
            check("md_memory list_items(None) 覆盖全部活跃记忆且无重复编号",
                  len(all_active) >= 86 and len(all_ids) == len(set(all_ids)) and "legacy-000" in all_ids,
                  f"count={len(all_active)}")

            # 工具轮未投递的中间正文不回灌给模型，避免下一轮误以为用户已收到
            import re as _re
            from types import SimpleNamespace
            from app_core.host import tool_loop as tl_mod
            from app_core.runtime import ACTIVE_INBOUND_ID

            seen_assistant_contents: list[str] = []

            async def fake_tl_complete(msgs, tools_arg):
                for m in msgs:
                    if m.get("role") == "assistant" and m.get("tool_calls"):
                        seen_assistant_contents.append(str(m.get("content") or ""))
                if not seen_assistant_contents:
                    return {
                        "content": "这是未投递的中间长回复",
                        "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "dummy", "arguments": "{}"}}],
                    }
                return {"content": "完整最终回复", "tool_calls": []}

            async def fake_tl_exec(_core, _name, _args, _imgs):
                return "ok"

            fake_tl_tools = SimpleNamespace(
                TOOLS=[{"type": "function", "function": {"name": "dummy"}}],
                READ_ONLY_TOOLS={"dummy"},
                execute=fake_tl_exec,
            )
            tl_out = await tl_mod.run(
                rt, [{"role": "user", "content": "问题"}],
                complete=fake_tl_complete, stream=None,
                tools_mod=fake_tl_tools, tools_banned=set(),
                max_rounds=3, tool_timeout=5.0, total_timeout=10.0,
            )
            check("tool_loop 不把未投递的中间正文回灌给下一轮模型",
                  seen_assistant_contents == [""] and tl_out == "完整最终回复",
                  f"seen={seen_assistant_contents!r} out={tl_out!r}")

            tok_mid = ACTIVE_INBOUND_ID.set(12345)
            try:
                save_src = await rt.tools.execute(rt, "md_mem_save", {
                    "title": "溯源测试",
                    "content": "绑定原始消息编号",
                })
            finally:
                ACTIVE_INBOUND_ID.reset(tok_mid)
            m_id = _re.search(r"\[([A-Za-z0-9_-]+)\]", save_src)
            src_raw = (notes_dir / f"{m_id.group(1)}.md").read_text(encoding="utf-8") if m_id else ""
            check("md_mem_save 自动写入当前入站消息编号到 source_msg_ids",
                  bool(m_id) and "source_msg_ids:" in src_raw and "12345" in src_raw,
                  f"res={save_src!r}")

            # 带工具配置下也应真流式提前出句（引号闭合安全、工具轮后第二轮直推、协议头抑制兜底）
            rt_live = Runtime(cfg, gateway=FakeGateway())
            await rt_live.init_db()
            try:
                # 1) 单段长回复在流结束前即推出首段，且尾段不重复
                live_emitted: list[str] = []
                live_mid: list[list[str]] = []

                long_first = "今天下午出门本来以为银行五点才关门，结果到了门口才发现人家四点半就已经拉闸不进人了。"
                async def live_stream_long(messages, tools, on_text):
                    await on_text(long_first)
                    await on_text("下一句")
                    live_mid.append(list(live_emitted))
                    await on_text("慢慢补完末尾。")
                    return {"content": long_first + "下一句慢慢补完末尾。", "stream_finished": True}

                async def cap_live(part):
                    live_emitted.append(part)
                    return "buffered"

                rt_live.llm.stream = live_stream_long
                chunks_left, _ = await rt_live.reply(session, "说说今天", on_sentence=cap_live, defer_history=True)
                check("带工具时单段长回复流式提前推出首段且尾段不重复",
                      live_mid == [[long_first]]
                      and live_emitted == [long_first, "下一句慢慢补完末尾。"]
                      and chunks_left == [],
                      f"mid={live_mid} emitted={live_emitted} left={chunks_left}")

                # 2) 引号内句号不提前切断，也不把右引号切孤
                quote_emitted: list[str] = []
                quote_mid: list[list[str]] = []

                quote_first = "他说：“今天下午出门本来以为银行五点才关门，结果到了门口才发现人家四点半就已经拉闸了。”"
                async def live_stream_quote(messages, tools, on_text):
                    await on_text(quote_first)
                    quote_mid.append(list(quote_emitted))
                    await on_text("我也没想到会这么早。然后我就转身回来了。")
                    return {"content": quote_first + "我也没想到会这么早。然后我就转身回来了。", "stream_finished": True}

                async def cap_quote(part):
                    quote_emitted.append(part)
                    return "buffered"

                rt_live.llm.stream = live_stream_quote
                await rt_live.reply(session, "引号测试", on_sentence=cap_quote, defer_history=True)
                check("流式句末切点不切开引号内部也不孤立右引号",
                      quote_mid == [[]]
                      and "".join(quote_emitted) == quote_first + "我也没想到会这么早。然后我就转身回来了。"
                      and not any(p.startswith(("”", "。")) for p in quote_emitted),
                      f"mid={quote_mid} emitted={quote_emitted}")

                # 3) 第一轮 tool_calls（content=""），第二轮真流式出句
                tool_round_seen = 0
                tool_emitted: list[str] = []
                tool_mid: list[list[str]] = []

                tool_first = "我刚刚翻了一下之前的聊天记录和长期记忆，发现确实提过这件事，而且关键细节都还在呢。"
                async def live_stream_tool(messages, tools, on_text):
                    nonlocal tool_round_seen
                    tool_round_seen += 1
                    if tool_round_seen == 1:
                        return {
                            "content": "",
                            "tool_calls": [{"id": "tc1", "type": "function", "function": {"name": "md_mem_search", "arguments": "{\"query\":\"咖啡\"}"}}],
                            "stream_finished": True,
                        }
                    await on_text(tool_first)
                    await on_text("接")
                    tool_mid.append(list(tool_emitted))
                    await on_text("着说结尾。")
                    return {"content": tool_first + "接着说结尾。", "stream_finished": True}

                async def cap_tool(part):
                    tool_emitted.append(part)
                    return "buffered"

                rt_live.llm.stream = live_stream_tool
                await rt_live.reply(session, "工具后流式", on_sentence=cap_tool, defer_history=True)
                check("工具轮后第二轮正文正常真流式提前推出",
                      tool_round_seen == 2
                      and tool_mid == [[tool_first]]
                      and tool_emitted == [tool_first, "接着说结尾。"],
                      f"rounds={tool_round_seen} mid={tool_mid} emitted={tool_emitted}")

                # 4) 协议头开头流被抑制，结束时 clean_reply 兜底
                proto_emitted: list[str] = []
                proto_mid: list[list[str]] = []

                async def live_stream_proto(messages, tools, on_text):
                    await on_text("<｜DSML｜function_calls><｜DSML｜invoke name=\"x\"></｜DSML｜invoke></｜DSML｜function_calls>干净正文。")
                    proto_mid.append(list(proto_emitted))
                    return {"content": "<｜DSML｜function_calls><｜DSML｜invoke name=\"x\"></｜DSML｜invoke></｜DSML｜function_calls>干净正文。", "stream_finished": True}

                async def cap_proto(part):
                    proto_emitted.append(part)
                    return "buffered"

                rt_live.llm.stream = live_stream_proto
                await rt_live.reply(session, "协议头抑制", on_sentence=cap_proto, defer_history=True)
                check("含工具协议头的流式输出被抑制并在轮末清理后投递",
                      proto_mid == [[]] and proto_emitted == ["干净正文。"],
                      f"mid={proto_mid} emitted={proto_emitted}")
            finally:
                await rt_live.shutdown()
        finally:
            await rt.shutdown()

    # 默认配置（不传 auto_recall）：验证默认关闭尾区盲目硬塞，同时保留 md_mem_search 按需检索
    cfg_default = config.load()
    cfg_default["kernel"]["mode"] = "minimal"
    cfg_default["admin"]["user_id"] = "42"
    cfg_default["extensions"]["enabled"] = ["md_memory"]
    cfg_default["extensions"]["providers"] = {"memory": "md_memory"}
    cfg_default["extensions"]["config"] = {}
    with patch.object(config, "load", return_value=cfg_default):
        rt_def = Runtime(cfg_default, gateway=FakeGateway())
        await rt_def.init_db()
        try:
            await rt_def.tools.execute(rt_def, "md_mem_save", {
                "title": "养的狗叫豆豆",
                "content": "养的狗叫豆豆，是一只柴犬",
                "tags": ["pet"],
            })
            _, dyn_default = await rt_def.extensions.context(
                {"session": session, "owner": True, "user_text": "还记得养的狗叫什么吗"},
            )
            def_search = await rt_def.tools.execute(rt_def, "md_mem_search", {"query": "养的狗"})
            extract_calls.clear()
            for i in range(6):
                await rt_def.reply(session, f"日常闲聊第 {i} 句")
            if rt_def._bg_tasks:
                await asyncio.gather(*list(rt_def._bg_tasks))
            check("md_memory 默认关闭 auto_recall 和 auto_extract（不盲塞不硬抽）但保留按需检索",
                  dyn_default == "" and "豆豆" in def_search and not extract_calls,
                  f"dyn={dyn_default!r} search={def_search!r} extract={len(extract_calls)}")
        finally:
            await rt_def.shutdown()


def main() -> int:
    asyncio.run(run())
    return report()


if __name__ == "__main__":
    raise SystemExit(main())
