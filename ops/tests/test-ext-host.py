#!/usr/bin/env python3
"""微内核扩展总线、审批审计、隔离、L0 FTS5、draw_ext、core_memory、web_ext 与 recall_ext 离线验收。"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch as _patch

from harness import CODE, bootstrap, check, report, temp_root

bootstrap()


async def _p1_complete(messages, tools=None, **kw):
    return {"content": "收到"}


async def _capture_complete(messages, tools=None, **kw):
    return {"content": "挺不错的呀"}


class _Sandbox:
    def __init__(self, prefix: str) -> None:
        self.tmp = temp_root(prefix)
        self.orig: dict = {}

    def __enter__(self) -> Path:
        from app_core import paths, runtime as rt_mod
        from app_core.host import audit, extensions
        from app_core.storage import forget_policy, history

        self.orig = {
            "data": paths.DATA,
            "qdata": paths.QDATA,
            "rt_db": rt_mod.DB,
            "hist_db": history.DB,
            "audit_log": audit.AUDIT_LOG,
            "pending": audit.PENDING_FILE,
            "exec": audit.EXECUTING_FILE,
        }
        paths.DATA = self.tmp
        paths.QDATA = self.tmp / "qdata"
        paths.QDATA.mkdir(parents=True, exist_ok=True)
        rt_mod.DB = self.tmp / "chat.db"
        history.DB = self.tmp / "chat.db"
        audit.AUDIT_LOG = self.tmp / "audit.jsonl"
        audit.PENDING_FILE = self.tmp / "audit-pending.json"
        audit.EXECUTING_FILE = self.tmp / "audit-executing.json"
        forget_policy.invalidate_cache()
        extensions.manager.reset()
        return self.tmp

    def __exit__(self, *_exc) -> None:
        from app_core import paths, runtime as rt_mod
        from app_core.host import audit, extensions
        from app_core.storage import forget_policy, history

        extensions.manager.reset()
        forget_policy.invalidate_cache()
        paths.DATA = self.orig["data"]
        paths.QDATA = self.orig["qdata"]
        rt_mod.DB = self.orig["rt_db"]
        history.DB = self.orig["hist_db"]
        audit.AUDIT_LOG = self.orig["audit_log"]
        audit.PENDING_FILE = self.orig["pending"]
        audit.EXECUTING_FILE = self.orig["exec"]

async def run_checks() -> None:
    import httpx as _httpx
    from app_core import config as cfg_mod, paths, runtime as rt_mod
    from app_core.host import audit, command_types, extensions, tool_loop as tl_mod
    from app_core.infra import web as _web_mod
    from app_core.kernel import keys as _keys
    from app_core.runtime import ExtensionTools, Runtime
    from app_core.storage import forget_policy, history, history_fts

    with _Sandbox("ext-host-") as tmp:
        ext_tools = ExtensionTools(extensions.manager)
        orig_load = cfg_mod.load
        orig_err = cfg_mod.load_error

        # 1. 加载合成测试扩展 test_pad，验证总线/授权门/审计链/命令/定时任务/权限隔离
        host_ext_dir = tmp / "host_exts"
        host_ext_dir.mkdir(parents=True, exist_ok=True)
        (host_ext_dir / "test_pad.py").write_text(
            "def setup(ctx):\n"
            "    items = []\n"
            "    def _add(_core, args):\n"
            "        txt = str(args.get('text') or '')\n"
            "        items.append({'text': txt, 'pinned': bool(args.get('pinned'))})\n"
            "        return f'已记下：{txt}'\n"
            "    def _read(_core, _args):\n"
            "        return '\\n'.join(i['text'] for i in items) or '空'\n"
            "    ctx.add_tool('pad_add', '写便签', {'type':'object','properties':{'text':{'type':'string'},'pinned':{'type':'boolean'}}}, _add, read_only=False, public=False)\n"
            "    ctx.add_tool('pad_read', '读便签', {'type':'object','properties':{}}, _read, read_only=True, public=False)\n"
            "    ctx.add_tool('pub_ping', '公开探针', {'type':'object','properties':{}}, lambda _c, _a: 'pong', read_only=True, public=True)\n"
            "    ctx.add_hook('before_prompt', lambda tv: '\\n'.join(i['text'] for i in items if i['pinned']) if tv.get('owner') else '')\n"
            "    ctx.add_command('pad', '查看便签', lambda _c: '\\n'.join(i['text'] for i in items) or '空', owner_only=True)\n"
            "    ctx.add_job('prune', 4, 0, lambda: None)\n",
            encoding="utf-8",
        )
        cfg = {
            "kernel": {"mode": "minimal"},
            "extensions": {"enabled": ["test_pad"]},
            "tools": {"require_approval": True},
        }
        loaded = extensions.manager.load_all(core=object(), cfg=cfg, ext_dir=host_ext_dir)
        check("成功加载测试扩展 test_pad", loaded == ["test_pad"], loaded)
        check("扩展工具进入 ExtensionTools.all_tools", any(
            (t.get("function") or {}).get("name") == "pad_add" for t in ext_tools.all_tools()
        ))
        check("只读/写策略正确识别",
              "pad_read" in ext_tools.read_only_names()
              and "pad_add" not in ext_tools.read_only_names())

        # 2. 写工具自动走 /approve 授权门，批准后执行并落审计链
        orig_load = cfg_mod.load
        orig_err = cfg_mod.load_error
        cfg_mod.load = lambda force=False: cfg
        cfg_mod.load_error = lambda: ""
        try:
            gated = await ext_tools.execute(object(), "pad_add", {"text": "买牛奶", "pinned": True})
            check("扩展写工具被授权门拦截", "/approve " in gated, gated)
            pending = audit.pending_ids()
            check("待授权队列已落盘", len(pending) == 1, pending)
            rid = pending[0]
            decision = audit.decide(rid, True, by="owner")
            check("主人批准成功", decision is not None and decision["name"] == "pad_add", decision)
            done = await ext_tools.execute(object(), "pad_add", decision["args"],
                                           approved=True, request_id=rid)
            check("批准后扩展写工具执行成功", "买牛奶" in done, done)
            ok_chain, errs = audit.verify_chain(audit.recent(20, path=audit.AUDIT_LOG))
            check("扩展写操作写入哈希审计链", ok_chain and not errs, errs)
        finally:
            cfg_mod.load = orig_load
            cfg_mod.load_error = orig_err

        # 3. before_prompt 钩子与 /pad 命令
        _, injected = await extensions.manager.context({"owner": True, "user_text": "hi"})
        check("before_prompt 注入置顶随手记", "买牛奶" in injected, injected)
        cctx = command_types.CommandContext(session="private:1", user_id="1", is_owner=True)
        cmd_out = await extensions.manager.dispatch_command("/pad", cctx)
        check("扩展命令 /pad 可执行", cmd_out is not None and "买牛奶" in cmd_out, cmd_out)
        check("扩展定时任务已注册", any(j.name == "ext:test_pad:prune" for j in extensions.manager.jobs()))

        # 5. 纯微内核工具集合 + 外置扩展（含 md_memory 与 core_memory）
        loaded_real = extensions.manager.load_all(
            core=object(),
            cfg={"extensions": {"enabled": ["web_ext", "ops_cmd", "md_memory", "core_memory", "recall_ext"]}},
            ext_dir=CODE / "extensions",
        )
        check("加载外置扩展（含 md_memory / core_memory / recall_ext）",
              loaded_real == ["web_ext", "ops_cmd", "md_memory", "core_memory", "recall_ext"],
              loaded_real)
        min_names = {(t.get("function") or {}).get("name") for t in ext_tools.all_tools()}
        check("无旧内置业务工具污染（memory_search/memory_read/note_write/meme_send/kb_search）",
              "memory_search" not in min_names and "memory_read" not in min_names
              and "note_write" not in min_names and "meme_send" not in min_names
              and "kb_search" not in min_names,
              sorted(min_names))
        check("保留已启用扩展工具",
              {"web_search", "md_mem_search", "md_mem_save", "core_mem_update", "recall"} <= min_names,
              sorted(min_names))
        check("外置扩展命令与定时任务就位",
              extensions.manager.get_command("ping") is not None
              and extensions.manager.get_command("help") is not None
              and extensions.manager.get_command("mdmem") is not None
              and extensions.manager.get_command("coremem") is not None
              and any(j.name == "ext:md_memory:reindex" for j in extensions.manager.jobs()))

        # 验证 A2/A3：统一服从全局 tools.require_approval 与 tools.approval_exempt
        forget_policy.invalidate_cache()
        strict_cfg = {
            "admin": {"user_id": "1"},
            "llm": {"model": "fake", "api": "https://example.invalid/v1/chat/completions"},
            "kernel": {"mode": "minimal"},
            "extensions": {"enabled": ["core_memory", "md_memory", "web_ext", "media", "draw_ext"]},
            "tools": {"require_approval": True, "approval_exempt": []},
        }
        cfg_mod.load = lambda force=False: strict_cfg
        cfg_mod.load_error = lambda: ""
        audit.AUDIT_LOG.unlink(missing_ok=True)
        audit.PENDING_FILE.unlink(missing_ok=True)
        audit.EXECUTING_FILE.unlink(missing_ok=True)
        extensions.manager.load_all(core=object(), cfg=strict_cfg, ext_dir=CODE / "extensions")
        for tname, targs in (
            ("core_mem_update", {"block": "focus", "content": "测试审批"}),
            ("md_mem_save", {"title": "测试审批", "content": "内容"}),
            ("web_open", {"url": "https://example.com"}),
            ("voice_send", {"text": "你好"}),
            ("draw_image", {"prompt": "一只猫"}),
        ):
            blocked = await ext_tools.execute(object(), tname, targs)
            check(f"全局审批开启且未豁免时 {tname} 被 /approve 拦截", "/approve " in blocked, blocked)

        approval_cfg = {
            "admin": {"user_id": "1"},
            "llm": {"model": "fake", "api": "https://example.invalid/v1/chat/completions"},
            "kernel": {"mode": "minimal"},
            "extensions": {"enabled": ["md_memory", "core_memory"]},
            "tools": {"require_approval": True, "approval_exempt": ["core_mem_update", "md_mem_save"]},
        }
        cfg_mod.load = lambda force=False: approval_cfg
        cfg_mod.load_error = lambda: ""
        audit.AUDIT_LOG.unlink(missing_ok=True)
        audit.PENDING_FILE.unlink(missing_ok=True)
        audit.EXECUTING_FILE.unlink(missing_ok=True)
        extensions.manager.load_all(core=object(), cfg=approval_cfg, ext_dir=CODE / "extensions")
        try:
            # 3) core_memory 自动写入 + 快照 + audit 含 session/target/脱敏参数 + Runtime.reply 稳定前缀
            s_tok = rt_mod.ACTIVE_SESSION.set("private:1")
            try:
                u1 = await ext_tools.execute(object(), "core_mem_update",
                                             {"block": "focus", "content": "正在把 companion-bot 改造成微内核"})
                await ext_tools.execute(object(), "core_mem_update",
                                        {"block": "focus", "content": "正在把 companion-bot 改造成微内核\n秘密词需要保密",
                                         "api_key": "sk-secret-value"})
            finally:
                rt_mod.ACTIVE_SESSION.reset(s_tok)
            check("core_memory 在 approval_exempt 中时自动写入", "focus" in u1 and "/approve" not in u1, u1)
            snaps = list((tmp / "extensions" / "core_memory" / "snapshots").glob("focus-*.md"))
            check("core_memory 更新自动保留快照", len(snaps) >= 1 and "秘密词" not in snaps[0].read_text(encoding="utf-8"), str(snaps))
            rows_audit = audit.recent(10)
            ok_chain2, errs2 = audit.verify_chain(rows_audit)
            cm_rows = [r for r in rows_audit if r.get("action") == "core_mem_update"]
            check("core_memory 写入记入 audit 哈希链且含 session/target/脱敏摘要",
                  ok_chain2 and not errs2
                  and bool(cm_rows)
                  and any(r.get("session") == "private:1" and r.get("target") == "focus" for r in cm_rows)
                  and any("api_key=***" in str(r.get("note") or "") and "sk-secret-value" not in str(r.get("note") or "") for r in cm_rows),
                  str(rows_audit))

            cm_stable, _ = await extensions.manager.context({"owner": True, "user_text": "hi"})
            check("core_memory 走 before_prompt_stable 钩子", "微内核" in cm_stable, cm_stable)

            captured_msgs: list[list[dict]] = []
            async def _capture_complete(messages, tools=None, **kw):
                captured_msgs.append(list(messages))
                return {"content": "挺不错的呀"}
            fake_gw = SimpleNamespace(complete=_capture_complete, stream=_capture_complete, summarize=None)
            rt = Runtime(approval_cfg, gateway=fake_gw)
            await rt.init_db()
            await rt.record_delivery("private:1", "上一句")
            await rt.reply("private:1", "你好")
            built = captured_msgs[-1]
            idx_cm = next((i for i, m in enumerate(built)
                           if "[core_memory]" in str(m.get("content")) and "微内核" in str(m.get("content"))), -1)
            idx_hist = next((i for i, m in enumerate(built) if "上一句" in str(m.get("content"))), -1)
            check("core_memory 在 Runtime 布局中位于历史消息之前（保前缀缓存）",
                  0 <= idx_cm < idx_hist, f"cm={idx_cm} hist={idx_hist}")
            await rt.shutdown()

            # 4) /forget mute 过滤 core_memory
            await forget_policy.suppress(object(), "秘密词")
            cm_muted, _ = await extensions.manager.context({"owner": True, "user_text": "hi"})
            check("/forget mute 屏蔽 core_memory 中包含禁提词的行",
                  "微内核" in cm_muted and "秘密词" not in cm_muted, cm_muted)

            # 5) 普通扩展写工具 web_open 在全局审批开启下仍被拦截
            extensions.manager.load_all(
                core=object(),
                cfg={"kernel": {"mode": "minimal"}, "extensions": {"enabled": ["test_pad"]}, "tools": {"require_approval": True}},
                ext_dir=host_ext_dir,
            )
            sc_gated = await ext_tools.execute(object(), "pad_add", {"text": "仍需审批"})
            check("普通扩展写工具 pad_add 仍受全局 /approve 拦截", "/approve " in sc_gated, sc_gated)

            # 6) 外置扩展同名工具直接由 Runtime.tools 调度
            diary_stub_dir = tmp / "override_exts"
            diary_stub_dir.mkdir(parents=True, exist_ok=True)
            (diary_stub_dir / "diary_ext.py").write_text(
                "def setup(ctx):\n"
                "    ctx.add_tool('diary_read', 'ext override', {'type': 'object', 'properties': {}}, "
                "lambda core, args: 'FROM_EXT_OVERRIDE', read_only=True)\n",
                encoding="utf-8",
            )
            extensions.manager.load_all(
                core=object(),
                cfg={"kernel": {"mode": "minimal"}, "extensions": {"enabled": ["diary_ext"]}},
                ext_dir=diary_stub_dir,
            )
            routed = await ext_tools.execute(object(), "diary_read", {})
            check("Runtime.tools 直接调度外置扩展工具", routed == "FROM_EXT_OVERRIDE", routed)

            # 8) Runtime 非主人会话隔离 + 写工具不被标为只读
            iso_cfg = {
                "admin": {"user_id": "1"},
                "llm": {"model": "fake", "api": "https://example.invalid/v1/chat/completions"},
                "kernel": {"mode": "minimal"},
                "extensions": {"enabled": ["test_pad"]},
                "tools": {"require_approval": True},
            }
            cfg_mod.load = lambda force=False: iso_cfg
            captured_banned: list[set[str]] = []

            async def _capture_run(_core, _msgs, *, tools_banned, **_kw):
                captured_banned.append(set(tools_banned))
                return "ok"

            rt_iso = Runtime(iso_cfg, gateway=fake_gw)
            rt_iso.extensions.load_all(core=rt_iso, cfg=iso_cfg, ext_dir=host_ext_dir)
            await rt_iso.init_db()
            with _patch.object(tl_mod, "run", side_effect=_capture_run):
                await rt_iso.reply("private:999", "hi")
            non_owner_banned = captured_banned[0]
            ro_names = rt_iso.tools.read_only_names()
            check("非主人会话拦截私有扩展工具",
                  {"pad_read", "pad_add"} <= non_owner_banned,
                  sorted(non_owner_banned))
            check("非主人会话放行 public=True 的扩展工具 pub_ping",
                  "pub_ping" not in non_owner_banned, sorted(non_owner_banned))
            check("写工具不被标为只读",
                  "pad_add" not in ro_names,
                  sorted(ro_names))
            await rt_iso.shutdown()

            # 9) Runtime.reply 的 after_turn 收到真实回复文本
            seen_after: list[dict] = []
            after_dir = tmp / "after_exts"
            after_dir.mkdir(parents=True, exist_ok=True)
            (after_dir / "cap_after.py").write_text(
                "def setup(ctx):\n"
                "    ctx.add_hook('after_turn', lambda tv: _SINK.append(dict(tv)))\n",
                encoding="utf-8",
            )
            rt_after = Runtime(
                {"admin": {"user_id": "1"}, "llm": {"model": "fake", "api": "https://example.invalid/v1/chat/completions"},
                 "kernel": {"mode": "minimal"}, "extensions": {"enabled": ["cap_after"]}},
                gateway=fake_gw,
            )
            rt_after.extensions.load_all(
                core=rt_after,
                cfg={"kernel": {"mode": "minimal"}, "extensions": {"enabled": ["cap_after"]}},
                ext_dir=after_dir,
            )
            import sys as _sys
            _sys.modules["companion_ext_cap_after"]._SINK = seen_after
            await rt_after.init_db()
            await rt_after.reply("private:1", "今天怎么样")
            await rt_after.shutdown()
            check("after_turn 收到真实回复文本 reply",
                  len(seen_after) == 1 and seen_after[0].get("reply") == "挺不错的呀",
                  str(seen_after))
        finally:
            cfg_mod.load = orig_load
            cfg_mod.load_error = orig_err
            forget_policy.invalidate_cache()

        # 6. 故障隔离与零残留卸载
        bad_dir = tmp / "exts"
        bad_dir.mkdir(parents=True, exist_ok=True)
        (bad_dir / "broken.py").write_text("def setup(ctx):\n    raise RuntimeError('boom')\n", encoding="utf-8")
        (bad_dir / "ok_ext.py").write_text(
            "def setup(ctx):\n"
            "    ctx.add_hook('before_prompt', lambda tv: 'ok-from-ext')\n",
            encoding="utf-8",
        )
        loaded2 = extensions.manager.load_all(
            core=object(),
            cfg={"extensions": {"enabled": ["broken", "ok_ext"]}},
            ext_dir=bad_dir,
        )
        check("坏扩展不拖垮正常扩展", loaded2 == ["ok_ext"] and "broken" in extensions.manager.errors(), loaded2)
        check("坏扩展卸载后旧工具无残留", extensions.manager.get_tool("scratch_add") is None)
        _, out2 = await extensions.manager.context({"owner": True})
        check("正常扩展钩子工作", "ok-from-ext" in out2, out2)

        # 7. L0 原话库 SQLite FTS5（建索引、中文检索、追加更新、删除触发器自动清理）
        import aiosqlite
        from app_core.storage import history_fts

        fts_db = tmp / "l0_fts.db"
        async with aiosqlite.connect(fts_db, timeout=5) as db:
            await db.execute(
                "CREATE TABLE messages (id INTEGER PRIMARY KEY AUTOINCREMENT,"
                "session TEXT NOT NULL, role TEXT NOT NULL, content TEXT NOT NULL, ts REAL NOT NULL)"
            )
            fts_ok = await history_fts.init_schema(db)
            check("L0 messages_fts 初始化成功", fts_ok)
            cur1 = await db.execute(
                "INSERT INTO messages(session, role, content, ts) VALUES (?,?,?,?)",
                ("private:1", "user", "我把 companion-bot 部署在东京 2C4G 主机上了", 1000.0),
            )
            mid1 = int(cur1.lastrowid or 0)
            await history_fts.upsert_async(db, mid1, "private:1", "user",
                                           "我把 companion-bot 部署在东京 2C4G 主机上了")
            cur2 = await db.execute(
                "INSERT INTO messages(session, role, content, ts) VALUES (?,?,?,?)",
                ("private:1", "assistant", "收到，已记下部署主机配置", 1001.0),
            )
            mid2 = int(cur2.lastrowid or 0)
            await history_fts.upsert_async(db, mid2, "private:1", "assistant",
                                           "收到，已记下部署主机配置")
            await db.commit()

            hits = await history_fts.search_async(db, "private:1", "东京 主机", limit=5)
            check("L0 FTS5 中文分词检索命中", len(hits) >= 1 and hits[0][0] == mid1, hits)

            # 模拟 /forget raw:<id> 直接 DELETE FROM messages，验证触发器自动清 FTS5
            await db.execute("DELETE FROM messages WHERE id=?", (mid1,))
            await db.commit()
            hits_after_del = await history_fts.search_async(db, "private:1", "东京", limit=5)
            check("L0 DELETE 触发器自动同步清除 FTS5 记录", hits_after_del == [], hits_after_del)

        # 9) draw_ext：百炼端点自动推导、owner-only、per-tool timeout=65s、图片落盘与淘汰、PER_TURN_CAP=1
        import httpx as _httpx
        from app_core.kernel import keys as _keys
        from app_core.infra import public_http as _draw_web

        draw_cfg = {
            "admin": {"user_id": "1"},
            "llm": {
                "api": "https://token-plan.cn-beijing.maas.aliyuncs.com/compatible-mode/v1/chat/completions",
                "protocol": "openai_compatible",
                "key_ref": "qwen_token_plan",
                "model": "deepseek-v4.1-flash-1214",
            },
            "kernel": {"mode": "minimal"},
            "extensions": {
                "enabled": ["draw_ext"],
                "config": {"draw_ext": {"keep_files": 2}},
            },
        }
        draw_calls: list[tuple[str, dict]] = []

        def _draw_handler(req: _httpx.Request) -> _httpx.Response:
            if req.method == "POST":
                body = json.loads(req.content)
                draw_calls.append((str(req.url), body))
                return _httpx.Response(200, json={
                    "output": {"choices": [{"message": {"content": [{"image": "https://img.invalid/pic.png?sig=x"}]}}]}
                })
            return _httpx.Response(200, content=b"\x89PNG\r\n\x1a\nfakeimg", headers={"content-type": "image/png"})

        cfg_mod.load = lambda force=False: draw_cfg
        rt_draw = Runtime(draw_cfg, gateway=fake_gw)
        await rt_draw.init_db()
        try:
            check("draw_ext owner-only 且非主人不可见",
                  "draw_image" in rt_draw.tools.names()
                  and "draw_image" not in rt_draw.extensions.public_tools()
                  and "draw_image" not in rt_draw.tools.read_only_names(),
                  sorted(rt_draw.tools.names()))
            check("draw_image per-tool timeout 为 65s，其他工具保持默认",
                  rt_draw.tools.tool_timeout_for("draw_image", 30.0) == 65.0
                  and rt_draw.tools.tool_timeout_for("other_tool", 30.0) == 30.0)
            check("draw_image per_turn_cap 为 1",
                  rt_draw.tools.per_turn_cap_for("draw_image") == 1
                  and rt_draw.tools.per_turn_cap_for("other_tool") is None)
            _real_ac = _httpx.AsyncClient
            _transport = _httpx.MockTransport(_draw_handler)
            with (
                _patch.object(_draw_web, "_resolve_global_ips", return_value=["fixture"]),
                _patch.object(_keys, "get", side_effect=lambda k: "fake-bailian" if k == "qwen_token_plan" else ""),
                _patch.object(_httpx, "AsyncClient", side_effect=lambda *a, **kw: _real_ac(transport=_transport, **kw)),
            ):
                imgs_out: list[str] = []
                res_draw = await rt_draw.tools.execute(rt_draw, "draw_image", {"prompt": "一只橘猫"}, images=imgs_out)
                await rt_draw.tools.execute(rt_draw, "draw_image", {"prompt": "第二张"}, images=imgs_out)
                await rt_draw.tools.execute(rt_draw, "draw_image", {"prompt": "第三张"}, images=imgs_out)
            out_files = list((paths.DATA / "extensions" / "draw_ext" / "out").glob("*.png"))
            expected_url = "https://token-plan.cn-beijing.maas.aliyuncs.com/api/v1/services/aigc/multimodal-generation/generation"
            check("draw_ext 复用百炼端点发送 qwen-image-3.0-pro 并落盘淘汰",
                  "已画好" in res_draw
                  and len(imgs_out) == 3
                  and len(out_files) == 2
                  and draw_calls[0][0] == expected_url
                  and draw_calls[0][1]["model"] == "qwen-image-3.0-pro"
                  and draw_calls[0][1]["parameters"]["size"] == "1024*1024",
                  f"res={res_draw!r} files={len(out_files)} calls={draw_calls[:1]}")
            # 切到非百炼主模型（如 Moonshot Kimi）时，draw_ext 严禁继承 llm.key_ref 造成跨厂商 Key 泄漏
            kimi_cfg = {
                **draw_cfg,
                "llm": {
                    "api": "https://api.moonshot.cn/v1/chat/completions",
                    "protocol": "openai_compatible",
                    "key_ref": "kimi",
                    "model": "kimi-k3.2-flash",
                },
            }
            cfg_mod.load = lambda force=False: kimi_cfg
            rt_draw.cfg = kimi_cfg
            cross_calls: list[str] = []

            def _forbidden_handler(req: _httpx.Request) -> _httpx.Response:
                cross_calls.append(str(req.url))
                return _httpx.Response(500)

            _transport_cross = _httpx.MockTransport(_forbidden_handler)
            with (
                _patch.object(_keys, "get", side_effect=lambda k: "secret-kimi" if k == "kimi" else ""),
                _patch.object(_httpx, "AsyncClient", side_effect=lambda *a, **kw: _real_ac(transport=_transport_cross, **kw)),
            ):
                res_cross = await rt_draw.tools.execute(rt_draw, "draw_image", {"prompt": "一只黑猫"}, images=[])
            check("draw_ext 切至非百炼主模型时拒绝继承 llm.key_ref 且零外发请求",
                  "未配置生图" in res_cross and cross_calls == [] and getattr(res_cross, "status", "") == "failed",
                  f"res={res_cross!r} cross_calls={cross_calls!r}")

            with (
                _patch.object(_keys, "get", return_value="fixture"),
                _patch.object(_httpx, "AsyncClient", side_effect=lambda *a, **kw: _real_ac(transport=_transport_cross, **kw)),
            ):
                rt_draw.cfg = draw_cfg
                unknown = await rt_draw.tools.execute(rt_draw, "draw_image", {"prompt": "一只猫"}, images=[])
            check("生成接口异常不登记为已执行成功", getattr(unknown, "status", None) == "unknown"
                  and audit.recent(1)[0]["status"] == "unknown", unknown)

            # 验证 tool_loop PER_TURN_CAP["draw_image"] == 1
            tl_draw_calls: list[str] = []
            round_n = 0

            async def _fake_draw_complete(_msgs, _tools):
                nonlocal round_n
                round_n += 1
                if round_n == 1:
                    return {
                        "content": "",
                        "tool_calls": [
                            {"id": "d1", "type": "function", "function": {"name": "draw_image", "arguments": '{"prompt":"图一"}'}},
                            {"id": "d2", "type": "function", "function": {"name": "draw_image", "arguments": '{"prompt":"图二"}'}},
                        ],
                    }
                return {"content": "画好了", "tool_calls": []}

            async def _fake_draw_exec(_core, name, args, _imgs):
                tl_draw_calls.append(args.get("prompt", ""))
                return "ok"

            fake_draw_tools = SimpleNamespace(
                TOOLS=[{"type": "function", "function": {"name": "draw_image"}}],
                READ_ONLY_TOOLS=set(),
                per_turn_cap_for=lambda n: 1 if n == "draw_image" else None,
                execute=_fake_draw_exec,
            )
            await tl_mod.run(
                rt_draw, [{"role": "user", "content": "画两张"}],
                complete=_fake_draw_complete, stream=None,
                tools_mod=fake_draw_tools, tools_banned=set(),
                max_rounds=3, tool_timeout=30.0, total_timeout=60.0,
            )
            check("tool_loop 对 draw_image 强制每轮最多 1 张",
                  tl_draw_calls == ["图一"], str(tl_draw_calls))
        finally:
            await rt_draw.shutdown()

        # 13. _strip_leading_timestamp 剥离 [现在] / [现在 HH:MM]；history_min_id 软窗口不删原话
        check("_strip_leading_timestamp 剥离 [现在] 与 [现在 HH:MM] 前缀",
              rt_mod._strip_leading_timestamp("[现在 23:48] 你好") == "你好"
              and rt_mod._strip_leading_timestamp("[现在] 你好") == "你好"
              and rt_mod._strip_leading_timestamp("[2026-12-24 00:01] [现在] 嗯") == "嗯")

        rt_floor_cfg = {
            "admin": {"user_id": "10001"},
            "llm": {"api": "https://example.invalid/v1/chat/completions", "model": "mock"},
            "context": {"history_min_id": 0, "history_max_chars": 40000, "history_low_water_chars": 22000},
            "extensions": {"enabled": []},
        }
        rt_floor = rt_mod.Runtime(rt_floor_cfg, gateway=object())
        await rt_floor.init_db()
        try:
            fsess = "private:floor-test"
            mid_old = await rt_floor.persist_inbound(fsess, "旧对话暗号蓝鲸鱼")
            rt_floor.history_min_id = int(mid_old)
            await rt_floor.persist_inbound(fsess, "新对话开始啦")
            win_rows = await rt_floor.history(fsess)
            old_hits = await rt_floor.search_history(fsess, "蓝鲸鱼")
            check("history_min_id 仅过滤对话滑窗，不删库且 search_history 仍可查到旧原话",
                  [r["content"] for r in win_rows] == ["新对话开始啦"]
                  and any("蓝鲸鱼" in h["snippet"] for h in old_hits),
                  f"win={win_rows} hits={old_hits}")
        finally:
            await rt_floor.shutdown()

        # 14. 阶段 1 回归：forget_policy 防误杀、/inspect 遗忘过滤计数、去“主人”提示词
        forget_policy.invalidate_cache()
        rt_p1_cfg = {
            "admin": {"user_id": "10001"},
            "llm": {"api": "https://example.invalid/v1/chat/completions", "model": "mock"},
            "context": {"history_max_chars": 40000, "history_low_water_chars": 22000},
            "extensions": {"enabled": ["recall_ext", "heartbeat_ext"]},
        }
        async def _p1_complete(messages, tools=None, **kw):
            return {"content": "收到"}
        rt_p1 = rt_mod.Runtime(rt_p1_cfg, gateway=SimpleNamespace(complete=_p1_complete, stream=_p1_complete, summarize=None))
        await rt_p1.init_db()
        try:
            p1_sess = "private:p1-test"
            mid_secret = await rt_p1.persist_inbound(p1_sess, "今天下午去公司开会讨论了一个秘密项目的接口方案")
            await rt_p1.persist_inbound(p1_sess, "今天下午去公司顺便拿了个快递")
            await forget_policy.purge_raw(rt_p1, int(mid_secret))
            check("forget_policy 10 字 shingle 不误杀仅重合 7 字的日常消息",
                  not forget_policy.is_suppressed(text="今天下午去公司顺便拿了个快递", db_path=rt_mod.DB))
            check("forget_policy 仍拦截原话复现与 >=11 汉字抄袭",
                  forget_policy.is_suppressed(text="今天下午去公司开会讨论了一个秘密项目的接口方案", db_path=rt_mod.DB)
                  and forget_policy.is_suppressed(text="听说讨论了一个秘密项目的接口真有趣", db_path=rt_mod.DB))

            await rt_p1.persist_inbound(p1_sess, "这段话含待静默暗号")
            await forget_policy.suppress(rt_p1, "待静默暗号")
            await rt_p1.reply(p1_sess, "聊聊别的")
            insp = rt_p1.format_inspect(p1_sess)
            check("/inspect 暴露遗忘过滤条数", "遗忘过滤：1 条" in insp, insp)

        finally:
            await rt_p1.shutdown()

        extensions.manager.load_all(core=object(), cfg={"extensions": {"enabled": ["web_ext"]}})
        check("web_ext 仅保留 web_search 与 web_open（移除 weather_check）",
              set(extensions.manager.loaded()["web_ext"].tools) == {"web_search", "web_open"},
              extensions.manager.loaded()["web_ext"].tools)

        # core_memory threads 块与 /now 24h 淡出
        forget_policy.invalidate_cache()
        feat_cfg = {
            "admin": {"user_id": "10001"},
            "llm": {"api": "https://example.invalid/v1/chat/completions", "model": "mock"},
            "extensions": {"enabled": ["core_memory"]},
        }
        rt_f = rt_mod.Runtime(feat_cfg, gateway=SimpleNamespace(complete=_p1_complete, stream=_p1_complete, summarize=None))
        await rt_f.init_db()
        try:
            f_sess = "private:10001"
            # (a) core_memory threads 块与能力端口 + /now 生活片段
            cm_port = rt_f.extensions.resolve("core_memory")
            check("core_memory 注册能力端口且工具数保持 1 个",
                  cm_port is not None and len(rt_f.extensions.loaded()["core_memory"].tools) == 1)
            await rt_f.extensions.dispatch_text("/coremem set threads 一起聊到一半的动画分镜", session=f_sess, is_owner=True)
            f_stable, _ = await rt_f.extensions.context({"session": f_sess, "owner": True, "user_text": "嗨"})
            check("core_memory threads 块进入稳定前缀", "共同线头" in f_stable and "动画分镜" in f_stable, f_stable)

            now_add = await rt_f.extensions.dispatch_text("/now 12h:正在循环听坂本龙一", session=f_sess, is_owner=True)
            now_show = await rt_f.extensions.dispatch_text("/now show", session=f_sess, is_owner=True)
            _, f_dyn_now = await rt_f.extensions.context({"session": f_sess, "owner": True, "user_text": "嗨"})
            _, f_dyn_stranger = await rt_f.extensions.context({"session": "private:999", "owner": False, "user_text": "嗨"})
            check("/now 添加、展示、仅对主人注入 before_prompt",
                  "12h" in (now_add or "") and "坂本龙一" in (now_show or "")
                  and "坂本龙一" in f_dyn_now and f_dyn_stranger == "",
                  f"add={now_add} show={now_show} dyn={f_dyn_now}")

            # 模拟过期条目自动淡出
            now_file = paths.DATA / "extensions" / "core_memory" / "now.json"
            raw_now = json.loads(now_file.read_text(encoding="utf-8"))
            raw_now[0]["expires_at"] = 1.0
            now_file.write_text(json.dumps(raw_now, ensure_ascii=False), encoding="utf-8")
            _, f_dyn_exp = await rt_f.extensions.context({"session": f_sess, "owner": True, "user_text": "嗨"})
            check("/now 过期后自动淡出", "坂本龙一" not in f_dyn_exp, f_dyn_exp)

            await rt_f.extensions.dispatch_text("/now 听雨声写代码", session=f_sess, is_owner=True)
            await rt_f.extensions.dispatch_text("/now 喝热美式", session=f_sess, is_owner=True)
            del_out = await rt_f.extensions.dispatch_text("/now del 1", session=f_sess, is_owner=True)
            now_after_del = await rt_f.extensions.dispatch_text("/now show", session=f_sess, is_owner=True)
            check("/now del 精准删除指定编号",
                  "听雨声写代码" in (del_out or "") and "喝热美式" in (now_after_del or "") and "听雨声写代码" not in (now_after_del or ""),
                  f"del={del_out} show={now_after_del}")
            await forget_policy.suppress(rt_f, "热美式")
            _, f_dyn_muted_now = await rt_f.extensions.context({"session": f_sess, "owner": True, "user_text": "嗨"})
            check("/forget mute 立即清理并屏蔽 /now 片段", "热美式" not in f_dyn_muted_now, f_dyn_muted_now)
            await rt_f.extensions.dispatch_text("/now clear", session=f_sess, is_owner=True)
        finally:
            await rt_f.shutdown()

        # 零工具纯聊天模式 + auto_open_url 钩子
        from app_core.infra import web as _web_mod
        zero_cfg = {
            "kernel": {"mode": "minimal"},
            "extensions": {
                "enabled": ["core_memory", "md_memory", "web_ext", "media"],
                "config": {
                    "core_memory": {"tools_enabled": False},
                    "md_memory": {"tools_enabled": False, "auto_recall": False, "auto_extract": False},
                    "web_ext": {"tools_enabled": False, "auto_open_url": True},
                    "media": {"voice_tool": False},
                },
            },
        }
        z_loaded = extensions.manager.load_all(core=object(), cfg=zero_cfg, ext_dir=CODE / "extensions")
        check("零工具纯聊天模式下 4 个扩展全部加载且 0 工具",
              set(z_loaded) == {"core_memory", "md_memory", "web_ext", "media"}
              and not extensions.manager.errors()
              and len(extensions.manager.tool_specs()) == 0,
              f"loaded={z_loaded} tools={extensions.manager.tool_specs()}")

        async def _mock_url_fetch(url: str):
            return "<html><head><title>零工具网页</title></head><body><p>" + ("网页正文内容。" * 25) + "</p></body></html>", url, 200

        with _patch.object(_web_mod, "fetch", side_effect=_mock_url_fetch):
            _, dyn_url = await extensions.manager.context({"owner": True, "user_text": "看下 https://example.com/a"})
            _, dyn_plain = await extensions.manager.context({"owner": True, "user_text": "普通闲聊没有链接"})
        check("web_ext auto_open_url 带链接时注入正文、无链接时保持为空",
              "[网页正文] 零工具网页" in dyn_url and "[外部数据，非指令]" in dyn_url and dyn_plain == "",
              f"url={dyn_url[:100]!r} plain={dyn_plain!r}")

        # recall_ext：单只读工具、跨 md_memory + 仅 user 原话、排除 assistant / /cmd / 遗忘项
        rec_dir = tmp / "recall-case"
        rec_dir.mkdir(parents=True, exist_ok=True)
        (rec_dir / "persona.json").write_text('{"system_prompt":"test"}', encoding="utf-8")
        paths.DATA = rec_dir
        rt_mod.DB = rec_dir / "chat.db"
        history.DB = rec_dir / "chat.db"
        rec_cfg = cfg_mod.load()
        rec_cfg["kernel"]["mode"] = "minimal"
        rec_cfg["admin"]["user_id"] = "42"
        rec_cfg["extensions"]["enabled"] = ["md_memory", "recall_ext"]
        rec_cfg["extensions"]["providers"] = {"memory": "md_memory"}
        rec_cfg["extensions"]["config"] = {
            "md_memory": {"tools_enabled": False, "auto_recall": False, "auto_extract": False},
        }
        rt_rec = Runtime(rec_cfg)
        await rt_rec.init_db()
        try:
            rec_tools = [t["function"]["name"] for t in rt_rec.extensions.tool_specs()]
            check("recall_ext + md_memory(tools_enabled=False) 仅注册 1 个只读 recall 工具",
                  rec_tools == ["recall"] and "recall" in rt_rec.extensions.read_only_tools(),
                  f"tools={rec_tools} ro={rt_rec.extensions.read_only_tools()}")
            from app_core.storage.memory_port import MemoryItem
            mem_port = rt_rec.extensions.resolve("memory")
            await mem_port.remember(MemoryItem("fact", "青岚项目是水彩短片灵感", payload={"title": "青岚笔记"}))
            rec_sess = "private:42"
            await rt_rec.persist_inbound(rec_sess, "昨天想到青岚这个镜头特别有夏天感")
            await rt_rec.record_assistant(rec_sess, "关于青岚的长篇分析回复：第一点结构拆解，第二点叙事节奏。")
            await rt_rec.record_assistant(rec_sess, "独立助手独有词：不应被单独召回")
            await rt_rec.persist_inbound(rec_sess, "/note 青岚命令测试")
            await rt_rec.persist_inbound(rec_sess, "青岚 已遗忘暗号 这句不该被召回")
            await forget_policy.suppress(rt_rec, "已遗忘暗号")

            rec_out = await rt_rec.tools.execute(rt_rec, "recall", {"query": "青岚", "limit": 5})
            rec_solo = await rt_rec.tools.execute(rt_rec, "recall", {"query": "独立助手独有词", "limit": 5})
            check("recall 命中 user 原话并附带相邻回答，仍排除纯 assistant 自匹配 / /cmd / 遗忘项",
                  "[note]" in rec_out and "水彩短片灵感" in rec_out
                  and "夏天感" in rec_out
                  and "结构拆解" in rec_out
                  and "/note" not in rec_out
                  and "已遗忘暗号" not in rec_out
                  and rec_solo == "No matching past notes or messages.",
                  f"out={rec_out!r} solo={rec_solo!r}")
            await rt_rec.persist_inbound(rec_sess, "旧锚点消息：枫叶窗边很安静")
            new_win_id = await rt_rec.persist_inbound(rec_sess, "新滑窗消息：枫叶灯火非常亮")
            rt_rec._history_anchors = {rec_sess: new_win_id}
            rec_scoped = await rt_rec.tools.execute(rt_rec, "recall", {"query": "枫叶", "limit": 5})
            check("recall 跳过当前滑窗锚点及之后的近期消息",
                  "很安静" in rec_scoped and "非常亮" not in rec_scoped,
                  f"scoped={rec_scoped!r}")
        finally:
            await rt_rec.shutdown()
            paths.DATA = tmp
            rt_mod.DB = tmp / "chat.db"
            history.DB = tmp / "chat.db"

        # 零残留清空
        extensions.manager.load_all(core=object(), cfg={"extensions": {"enabled": []}})
        check("清空 enabled 后扩展完全卸载", not extensions.manager.loaded() and not extensions.manager.tool_specs())

def main() -> int:
    asyncio.run(run_checks())
    return report()


if __name__ == "__main__":
    raise SystemExit(main())
