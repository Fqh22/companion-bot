"""Offline architectural boundary and lifecycle tests. Never access a real store."""
from contextlib import closing
import asyncio
import os
import sqlite3
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

_ROOT = Path(__file__).resolve().parents[2]
_DEFAULT_CODE = _ROOT / "nonebot" if (_ROOT / "nonebot" / "app_core").is_dir() else _ROOT
CODE = Path(os.getenv("QQBOT_CODE_DIR", _DEFAULT_CODE))
sys.path.insert(0, str(CODE))


async def run(root):
    os.environ["QQBOT_ROOT"] = str(root)
    os.environ["QQBOT_EXTENSIONS_DIR"] = str(CODE / "extensions")
    forbidden = set("memory memory_index memory_store profile summary kb diary meme mood learn "
                    "chat chat_turn wiki followup remind scheduler tools mcp proactive_runtime".split())

    class Boundary:
        def find_spec(self, fullname, *args):
            if fullname.startswith("extensions.") or fullname.split(".")[-1] in forbidden and fullname.startswith("app_core."):
                raise AssertionError("business import: " + fullname)

    guard = Boundary()
    sys.meta_path.insert(0, guard)
    from app_core import config, paths
    from app_core.engine import InboundMessage
    from app_core.channel.runner import TurnRunner
    assert callable(TurnRunner)
    from companion_core.factory import create_application
    from app_core.host.extensions import ExtensionManager

    cfg = config.load()
    cfg["kernel"]["mode"] = "minimal"
    cfg["extensions"]["enabled"] = []
    cfg["admin"]["user_id"] = "42"
    paths.DATA.mkdir(parents=True, exist_ok=True)
    (paths.DATA / "persona.json").write_text('{"system_prompt":"owner"}', encoding="utf8")
    paths.MEM_DB.parent.mkdir(parents=True, exist_ok=True)
    paths.MEM_DB.write_bytes(b"untouched")
    session = "private:42"
    calls = []
    model_used = []

    async def model(messages, tools, **kw):
        calls.append(messages)
        model_used.append(kw.get("model"))
        return {"content": "收到"}

    with patch.object(config, "load", return_value=cfg):
        import re
        for text in ("第一句", "第二句"):
            app = create_application()
            app.core.llm.complete = model
            await app.start(catch_up=True)
            assert not app.core.extensions.jobs()
            assert app.core._memory_port() is None
            out = await app.engine.handle(InboundMessage(session, text))
            assert out.chunks == ["收到"]
            await app.stop()
        # 缓存安全：稳定前缀字节一致 + 单一 system + 历史时间戳 + 当轮 user 头部当前时间
        assert calls[0][0]["content"] == calls[1][0]["content"]
        assert "owner" in calls[0][0]["content"]
        assert sum(1 for m in calls[0] if m["role"] == "system") == 1, calls[0]
        assert sum(1 for m in calls[1] if m["role"] == "system") == 1, calls[1]
        assert calls[0][-1]["role"] == "user" and "当前时间：" in calls[0][-1]["content"]
        assert "[现在]" not in calls[0][-1]["content"] and calls[0][-1]["content"].endswith("\n\n第一句")
        assert re.match(r"^\[\d{4}-\d{2}-\d{2} \d{2}:\d{2}\] 第一句$", calls[1][1]["content"]), calls[1][1]
        assert re.match(r"^\[\d{4}-\d{2}-\d{2} \d{2}:\d{2}\] 收到$", calls[1][2]["content"]), calls[1][2]
        assert calls[1][-1]["role"] == "user" and "当前时间：" in calls[1][-1]["content"]
        assert "[现在]" not in calls[1][-1]["content"] and calls[1][-1]["content"].endswith("\n\n第二句")
        assert model_used == [None, None]
        assert paths.MEM_DB.read_bytes() == b"untouched"
        assert app.core.tools.all_tools() == []
        with closing(sqlite3.connect(paths.CHAT_DB)) as db:
            assert db.execute("SELECT count(*) FROM messages").fetchone()[0] == 4
            assert not db.execute("SELECT name FROM sqlite_master WHERE name='summaries'").fetchone()

        # 图片多模态透传 + vision_model 路由 + quote_text 引用动态尾区 + 斜杠命令不污染历史
        img_path = root / "tiny.png"
        img_path.write_bytes(b"\x89PNG\r\n\x1a\nfake")
        cfg["llm"]["vision_model"] = "vision-test"
        app = create_application()
        app.core.llm.complete = model
        await app.start()
        cmd_out = await app.engine.handle(InboundMessage(session, "/ext"))
        assert cmd_out.chunks and "未启用" in "".join(cmd_out.chunks)
        with closing(sqlite3.connect(paths.CHAT_DB)) as db:
            assert db.execute("SELECT count(*) FROM messages").fetchone()[0] == 4
        await app.engine.handle(InboundMessage(
            session, "看图", images=[str(img_path)], quote_text="昨晚说好周三出发"))
        assert model_used[-1] == "vision-test", model_used
        # 稳定前缀与历史未被 quote_text 改动，且整组 messages 仅 1 条 system
        assert sum(1 for m in calls[-1] if m["role"] == "system") == 1, calls[-1]
        assert calls[-1][0]["content"] == calls[0][0]["content"]
        assert calls[-1][1]["content"] == calls[1][1]["content"]
        user_msg = calls[-1][-1]["content"]
        assert isinstance(user_msg, list) and user_msg[0]["type"] == "text", user_msg
        assert "引用前文：昨晚说好周三出发" in user_msg[0]["text"], user_msg[0]
        assert "当前时间：" in user_msg[0]["text"], user_msg[0]
        assert "[现在]" not in user_msg[0]["text"], user_msg[0]
        assert user_msg[0]["text"].endswith("\n\n看图"), user_msg[0]
        assert user_msg[1]["image_url"]["url"].startswith("data:image/png;base64,"), user_msg[1]
        with closing(sqlite3.connect(paths.CHAT_DB)) as db:
            raw_rows = [r[0] for r in db.execute("SELECT content FROM messages").fetchall()]
            assert all("当前时间：" not in r and "引用前文：" not in r for r in raw_rows), raw_rows
        await app.engine.handle(InboundMessage(session, "纯文本"))
        assert model_used[-1] is None, model_used
        await app.stop()
        del cfg["llm"]["vision_model"]

        # 真流式段落实时推送（\n\n 立刻吐出首段，不等待整轮结束）
        app = create_application()
        await app.start()
        received = []
        mid_snapshot = []

        async def stream(messages, tools, on_text):
            await on_text("第一段说完啦！\n\n")
            mid_snapshot.append(list(received))
            await on_text("第二段")
            await on_text("结束。")
            return {"content": "第一段说完啦！\n\n第二段结束。"}

        app.core.llm.stream = stream

        async def enqueue(part):
            received.append(part)
            return "buffered"

        out = await app.engine.handle(InboundMessage(session, "流式"), on_sentence=enqueue, defer_history=True)
        assert mid_snapshot == [["第一段说完啦！"]], mid_snapshot
        assert received == ["第一段说完啦！", "第二段结束。"] and not out.chunks, (received, out.chunks)
        assert not (await app.core.interpret_intent(session, "test")).draw
        assert (await app.core.history(session))[-1]["role"] == "user"
        await app.core.record_delivery(session, "第一段说完啦！\n\n第二段结束。", references=(("qq:9", "第一段说完啦！\n\n第二段结束。"),))
        assert (await app.core.history(session))[-1]["content"] == "第一段说完啦！\n\n第二段结束。"

        # 时间戳前缀模仿双保险清洗（非流式 + 跨 chunk 流式 + 不误伤普通方括号）
        async def ts_complete(messages, tools, **kw):
            return {"content": "[2026-12-22 03:39] 周六下午三点。"}
        app.core.llm.complete = ts_complete
        ts_out = await app.engine.handle(InboundMessage(session, "几点？"))
        assert ts_out.chunks == ["周六下午三点。"], ts_out.chunks

        async def keep_bracket(messages, tools, **kw):
            return {"content": "[笑死] 今天好冷"}
        app.core.llm.complete = keep_bracket
        kb_out = await app.engine.handle(InboundMessage(session, "冷不冷"))
        assert kb_out.chunks == ["[笑死] 今天好冷"], kb_out.chunks

        ts_stream_sent = []
        async def ts_stream(messages, tools, on_text):
            await on_text("[")
            await on_text("2026-12-22 03:39] ")
            await on_text("第一段\n\n")
            await on_text("第二段")
            return {"content": "[2026-12-22 03:39] 第一段\n\n第二段"}
        app.core.llm.stream = ts_stream
        async def capture_ts(part):
            ts_stream_sent.append(part)
            return "buffered"
        await app.engine.handle(InboundMessage(session, "流式去戳"), on_sentence=capture_ts, defer_history=True)
        assert ts_stream_sent == ["第一段", "第二段"], ts_stream_sent
        await app.stop()
        sys.meta_path.remove(guard)
        print("PASS zero extensions, restart, cache-safe timestamps, vision, quote, streaming, slash cmd, absent business packages")
        cfg["extensions"]["enabled"] = ["core_memory", "md_memory", "recall_ext"]
        app = create_application()
        await app.start()
        bus = app.core.extensions
        assert set(bus.loaded()) == set(cfg["extensions"]["enabled"]), bus.health()
        assert bus.jobs() and bus.command_specs() and bus.tool_specs()
        await app.core.persist_inbound(session, "今天聊聊第一句里提过的蓝色的海")
        assert "蓝色的海" in await bus.call_tool(app.core, "recall", {"query": "蓝色的海"})
        view = {"owner": True, "session": session}
        await bus.call_tool(app.core, "core_mem_update", {"block":"user", "content":"测试偏好"})
        await bus.call_tool(app.core, "md_mem_save", {"title":"旅行", "content":"测试经历"})
        snapshot = await bus.state_operation("export")
        assert snapshot["core_memory"]["files"] and snapshot["md_memory"]["files"]
        await bus.state_operation("restore", snapshot)
        from app_core.storage.memory_port import MemoryItem
        port = app.core._memory_port()
        ref = await port.remember(MemoryItem("fact", "测试不可恢复的记录"))
        before_forget = await bus.state_operation("export")
        assert await port.recall("不可恢复")
        assert await port.forget(ref)
        await bus.state_operation("restore", before_forget)
        assert not await port.recall("不可恢复")
        assert ref not in str(await bus.state_operation("export"))
        import json
        import runpy
        exporter = runpy.run_path(str(Path(__file__).resolve().parents[1] / "export-subject.py"))
        sources = {key: root / "empty" / key for key in exporter["default_sources"]()}
        sources.update(extensions=paths.DATA / "extensions", chat_db=paths.CHAT_DB)
        parts, status = exporter["collect"](sources)
        assert not status["errors"], status
        assert json.loads(parts["extensions.json"]) == snapshot
        from app_core.storage import forget_policy
        await forget_policy.suppress(app.core, "测试偏好")
        assert "测试偏好" not in str(await bus.context(view))
        await app.stop()
        print("PASS example commands, tools, jobs, owner isolation, snapshot, mute")
        cfg["extensions"]["enabled"] = ["media", "web_ext", "ops_cmd", "draw_ext"]
        app = create_application()
        await app.start()
        try:
            assert set(app.core.extensions.loaded()) == set(cfg["extensions"]["enabled"]), app.core.extensions.health()
            assert all(app.channel_media())
            assert {"voice_send", "web_search", "draw_image"} <= app.core.tools.names()
            assert app.core.extensions.get_command("ping") is not None
            assert paths.MEM_DB.read_bytes() == b"untouched"
        finally:
            await app.stop()
        print("PASS opt-in media, web, ops_cmd and draw_ext lifecycle")

        # 0->1 自检、未配单价诚实估算与人格样例回归
        import aiosqlite as _aiosqlite
        import app_core.runtime as _rt_mod
        bad_cfg = {"admin": {"user_id": "0"}, "llm": {"api": "https://example.invalid/v1/chat/completions", "model": "unpriced-model"}, "extensions": {"enabled": []}}
        saved_persona = _rt_mod.PERSONA
        saved_err = config._load_error
        _rt_mod.PERSONA = root / "missing-persona.json"
        config._load_error = "bad yaml"
        try:
            diag_app = create_application()
            diag_app.core.admin_uid = ""
            diag_app.core.admin_ids = []
            diag_app.core.platform_owner_sessions = set()
            diag_app.core.reload_persona()
            issues = diag_app.core.config_issues()
            joined = "\n".join(issues)
            assert "解析失败" in joined and "主人身份" in joined and "人格文件异常" in joined, issues
            async with _aiosqlite.connect(paths.CHAT_DB) as udb:
                await udb.execute("CREATE TABLE IF NOT EXISTS usage (ts REAL, model TEXT, prompt_tokens INT, completion_tokens INT, latency_ms INT, purpose TEXT, cache_hit INT, cache_miss INT)")
                await udb.execute("INSERT INTO usage(ts, model, prompt_tokens, completion_tokens, latency_ms, purpose, cache_hit, cache_miss) VALUES (strftime('%s','now'), 'unpriced-model', 10000, 500, 120, 'chat', 5000, 5000)")
                await udb.commit()
            with patch.object(config, "load", return_value=bad_cfg):
                ust = await diag_app.core.usage_stats(7)
            assert ust["cost"] == 0.0 and ust["unpriced"] == ["unpriced-model"], ust
            await diag_app.stop()
        finally:
            config._load_error = saved_err
            _rt_mod.PERSONA = saved_persona
        stranger_txt = (CODE / "personas" / "stranger.json").read_text(encoding="utf-8")
        assert all(bad not in stranger_txt for bad in ("meme_send", "web_search", "0–8 点")), stranger_txt
        persona_ex = json.loads((CODE / "personas" / "persona.example.json").read_text(encoding="utf-8"))
        assert str(persona_ex.get("system_prompt") or "").strip(), persona_ex
        # 断流零输出温和兜底 + turn_journal 绑定真实扩展管理器 + audit 不可逆标记
        from app_core.storage import turn_journal as _tj
        cfg["extensions"]["enabled"] = ["web_ext", "draw_ext"]
        cfg["tools"]["require_approval"] = False
        app_fix = create_application()
        await app_fix.start()
        try:
            assert _tj.can_retry_effect("tool:web_search", "unknown") is True
            assert _tj.can_retry_effect("tool:draw_image", "unknown") is False
            async def _drop_stream(messages, tools, on_text, **kw):
                return {"content": "半截", "stream_finished": False}
            app_fix.core.llm.stream = _drop_stream
            drop_out = await app_fix.engine.handle(
                InboundMessage(session, "断流测试"), on_sentence=lambda _p: asyncio.sleep(0, result="buffered"), defer_history=True
            )
            assert drop_out.chunks == ["刚才那句没接上，再发我一次试试？"], drop_out.chunks
            from app_core.host import audit as _aud
            await app_fix.core.tools.execute(app_fix.core, "draw_image", {"prompt": ""}, session=session)
            last_row = _aud.recent(1)[-1]
            assert last_row.get("action") == "draw_image" and last_row.get("revertible") is False, last_row
        finally:
            await app_fix.stop()
        # FTS5 下推 before_id/roles 防滑窗热词饥饿 + tool_loop 补问轮断流标 stream_dropped
        from app_core.storage import history_fts as _hfts
        from app_core.host import tool_loop as _tloop
        fts_app = create_application()
        await fts_app.start()
        try:
            early_id = await fts_app.core.remember(session, "user", "很久以前聊过海边灯塔与旧相机")
            # 滑窗内灌入 40 条含同关键词的 assistant 消息，若未下推则 FTS 前 32 条全被过滤
            for i in range(40):
                await fts_app.core.remember(session, "assistant", f"最近重复提到海边灯塔第{i}次")
            async with _aiosqlite.connect(paths.CHAT_DB) as hdb:
                pushed = await _hfts.search_async(hdb, session, "海边灯塔", limit=5, before_id=early_id + 1, roles=("user",))
            assert any(r[0] == early_id for r in pushed), pushed

            tl_stats: dict = {}
            async def _always_tool(msgs, tools, cb=None):
                if tools:
                    return {"content": "", "tool_calls": [{"id": "t1", "function": {"name": "ro_ok", "arguments": "{}"}}]}
                return {"content": "残句", "stream_finished": False}
            class _RoTools:
                def all_tools(self): return [{"type": "function", "function": {"name": "ro_ok", "parameters": {}}}]
                def read_only_names(self): return {"ro_ok"}
                async def execute(self, *a, **kw): return "ok"
            res_tl = await _tloop.run(
                fts_app.core, [{"role": "user", "content": "hi"}], complete=_always_tool, stream=_always_tool,
                tools_mod=_RoTools(), tools_banned=set(), max_rounds=1, tool_timeout=1.0, total_timeout=3.0,
                on_live_delta=lambda _d: asyncio.sleep(0), stats=tl_stats,
            )
            assert res_tl == "" and tl_stats.get("stream_dropped") is True, (res_tl, tl_stats)
        finally:
            await fts_app.stop()
        print("PASS 0->1 config_issues, unpriced usage, persona samples, stream-drop fallback, FTS pushdown, and instance bindings")

    plugins = root / "examples"
    plugins.mkdir()
    for name in ("alpha", "beta"):
        (plugins / (name + ".py")).write_text(
            'def setup(ctx):\n    ctx.provide("memory", ctx.name)\n', encoding="utf8")
    (plugins / "consumer.py").write_text("""from app_core.host.extensions import ContextBlock
import asyncio
def setup(ctx):
    ctx.require("memory")
    async def slow(view):
        await asyncio.sleep(2)
    ctx.add_hook("before_prompt", slow)
    ctx.add_hook("collect_context", lambda view: [ContextBlock("low", 1), ContextBlock("high", 90)])
""", encoding="utf8")
    (plugins / "broken.py").write_text("""def setup(ctx):
    ctx.provide("bad", 1)
    raise ValueError("injected failure")
""", encoding="utf8")
    bus = ExtensionManager()
    for pick in ("alpha", "beta", "missing"):
        cfg = {"extensions": {"enabled": ["consumer", "alpha", "beta", "broken"],
                              "providers": {"memory":pick}, "timeout_seconds":0.05}}
        bus.load_all(app.core, cfg, plugins)
        assert bus.resolve("bad") is None
        if pick == "missing":
            assert not bus.resolve("memory") and "consumer" not in bus.loaded()
            continue
        assert bus.resolve("memory") == pick and bus.resolve("memory", 2) is None
        assert await bus.context(view, budget=17) == ("", "[consumer] high")
        assert bus.health()["consumer"] == "TimeoutError"
        assert await bus.context({"owner":False}) == ("", "")
    print("PASS provider selection, versions, dependency rejection, timeout isolation, priority")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as temp:
        asyncio.run(run(Path(temp)))
