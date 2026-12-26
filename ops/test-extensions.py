#!/usr/bin/env python3
"""微内核扩展总线（四钩子）与受控写 MCP 离线验收。"""
from __future__ import annotations

import asyncio
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
CODE = HERE.parent / "nonebot"
if not (CODE / "app_core").is_dir():
    CODE = HERE.parent
sys.path.insert(0, str(CODE))

from harness import check, report  # noqa: E402


async def run_checks() -> None:
    from types import SimpleNamespace
    from unittest.mock import patch as _patch
    from app_core import audit, command_types, config as cfg_mod, extensions, forget_policy, history, paths, runtime as rt_mod, tool_loop as tl_mod
    from app_core.runtime import ExtensionTools, Runtime

    tmp = Path(tempfile.mkdtemp(prefix="ext-test-"))
    orig_data = paths.DATA
    orig_qdata = paths.QDATA
    orig_audit_log = audit.AUDIT_LOG
    orig_pending = audit.PENDING_FILE
    orig_exec = audit.EXECUTING_FILE
    orig_rt_db = rt_mod.DB
    orig_hist_db = history.DB
    paths.DATA = tmp
    paths.QDATA = tmp / "qdata"
    paths.QDATA.mkdir(parents=True, exist_ok=True)
    rt_mod.DB = tmp / "chat.db"
    history.DB = tmp / "chat.db"
    audit.AUDIT_LOG = tmp / "audit.jsonl"
    audit.PENDING_FILE = tmp / "audit-pending.json"
    audit.EXECUTING_FILE = tmp / "audit-executing.json"
    ext_tools = ExtensionTools(extensions.manager)

    try:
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
            # 1) md_memory 写入 -> 在 approval_exempt 内自动落盘不弹 /approve -> 增量索引不调用 unlink -> 取代链 -> 检索
            s_tok = rt_mod.ACTIVE_SESSION.set("private:1")
            try:
                s1 = await ext_tools.execute(object(), "md_mem_save",
                                             {"title": "部署主机", "content": "线上跑在 2C4G 云服务器", "tags": ["ops"]})
            finally:
                rt_mod.ACTIVE_SESSION.reset(s_tok)
            check("md_memory 在 approval_exempt 中时自动写入", "部署主机" in s1 and "/approve" not in s1, s1)
            old_id = s1.split("[", 1)[1].split("]", 1)[0]
            h1 = await ext_tools.execute(object(), "md_mem_search", {"query": "云服务器"})
            check("md_memory 中文 FTS5 检索命中", "2C4G" in h1, h1)

            with _patch.object(Path, "unlink", side_effect=AssertionError("save 不应调用 unlink")):
                s2 = await ext_tools.execute(
                    object(), "md_mem_save",
                    {"title": "部署主机", "content": "已升级为 4C8G 东京节点", "tags": ["ops"], "supersedes": old_id},
                )
            check("md_memory 连续保存走增量更新不触发 unlink", "已取代旧记忆" in s2 and "/approve" not in s2, s2)
            h2 = await ext_tools.execute(object(), "md_mem_search", {"query": "云服务器"})
            h3 = await ext_tools.execute(object(), "md_mem_search", {"query": "东京"})
            check("md_memory 取代链生效（旧条不再命中，新条可检索）", "2C4G" not in h2 and "4C8G" in h3, f"old={h2} new={h3}")
            rb = await extensions.manager.dispatch_text("/mdmem rebuild", session="private:1", user_id="1", is_owner=True)
            check("md_memory 事务内重建 FTS5 索引零丢失", rb is not None and "2 份" in rb, rb)

            # 2) md_memory 路径穿越防护
            trav_read = await ext_tools.execute(object(), "md_mem_read", {"id": "../core_memory/user"})
            trav_save = await ext_tools.execute(
                object(), "md_mem_save",
                {"title": "坏", "content": "坏", "supersedes": "../core_memory/user"},
            )
            check("md_memory 拦截 read 路径穿越", "非法" in trav_read, trav_read)
            check("md_memory 拦截 save(supersedes) 路径穿越", "非法" in trav_save, trav_save)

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
            md_rows = [r for r in rows_audit if r.get("action") == "md_mem_save"]
            check("core_memory 与 md_memory 写入均记入 audit 哈希链且含 session/target/脱敏摘要",
                  ok_chain2 and not errs2
                  and bool(cm_rows) and bool(md_rows)
                  and any(r.get("session") == "private:1" and r.get("target") == "focus" for r in cm_rows)
                  and any(r.get("session") == "private:1" and r.get("target") == "部署主机" for r in md_rows)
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

            # 4) /forget mute 过滤 core_memory 与 md_memory
            await ext_tools.execute(object(), "md_mem_save",
                                    {"title": "秘密备忘", "content": "这里包含秘密词应该被屏蔽"})
            await forget_policy.suppress(object(), "秘密词")
            cm_muted, _ = await extensions.manager.context({"owner": True, "user_text": "hi"})
            md_muted = await ext_tools.execute(object(), "md_mem_search", {"query": "秘密词"})
            md_listed = await extensions.manager.dispatch_text("/mdmem list", session="private:1", user_id="1", is_owner=True)
            check("/forget mute 屏蔽 core_memory 中包含禁提词的行",
                  "微内核" in cm_muted and "秘密词" not in cm_muted, cm_muted)
            check("/forget mute 屏蔽 md_memory 检索与列表",
                  "秘密词" not in md_muted and "秘密备忘" not in (md_listed or ""),
                  f"search={md_muted} list={md_listed}")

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
        import sqlite3
        from app_core import history_fts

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

        import json

        # 9) draw_ext：百炼端点自动推导、owner-only、per-tool timeout=65s、图片落盘与淘汰、PER_TURN_CAP=1
        import httpx as _httpx
        from app_core.kernel import keys as _keys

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

        # 12. heartbeat_ext：零工具污染、护栏、dry_run/live 投递、RSS 解析与 /heartbeat 命令
        import datetime as _dt
        from app_core import proactive_channels as _pc
        from app_core.delivery import Receipt as _Receipt

        hb_dir = tmp / "hb-test"
        hb_dir.mkdir(parents=True, exist_ok=True)
        hb_cfg = {
            "admin": {"user_id": "123456"},
            "feishu": {"enabled": True, "owner_open_id": "ou_test"},
            "llm": {"model": "fake", "api": "https://example.invalid/v1/chat/completions"},
            "extensions": {
                "enabled": ["heartbeat_ext"],
                "config": {
                    "heartbeat_ext": {
                        "dry_run": True,
                        "channel": "feishu",
                        "interval_minutes": 60,
                        "quiet_start": "23:30",
                        "quiet_end": "08:30",
                        "max_daily": 2,
                        "chat_cooldown_minutes": 20,
                        "unanswered_cooldown_hours": 12,
                        "sources": ["countdown", "feed_watch"],
                    }
                },
            },
        }
        sent_hb: list[tuple[str, str]] = []
        recorded_hb: list[tuple[str, str, str]] = []
        judge_calls: list[list[dict]] = []
        judge_reply_box = {"text": "刚看到个值得留意的事：订阅博客发了新文章。"}
        history_rows: list[dict] = []

        class _FakeHbCore:
            cfg = hb_cfg
            admin_uid = "123456"
            platform_owner_session = "feishu:ou_test"
            proactive_channels = _pc

            def is_owner(self, sess: str) -> bool:
                return sess in ("private:123456", "feishu:ou_test")

            def persona_for(self, _sess: str) -> dict:
                return {"system_prompt": "你是他熟悉的日常伙伴。"}

            async def history(self, _sess: str, max_items: int = 4):
                return history_rows[-max_items:]

            async def complete(self, messages, max_tokens=None):
                judge_calls.append(messages)
                return judge_reply_box["text"]

            async def record_assistant(self, sess: str, text: str, kind: str = "push"):
                recorded_hb.append((sess, text, kind))

            def spawn_background(self, coro):
                return asyncio.create_task(coro)

        async def _fake_feishu_send(text: str):
            sent_hb.append(("feishu", text))
            return _Receipt("feishu", "msg-hb-1")

        fake_hb_core = _FakeHbCore()
        loaded_hb = extensions.manager.load_all(core=fake_hb_core, cfg=hb_cfg, ext_dir=CODE / "extensions")
        check("heartbeat_ext 加载成功且注册零工具",
              loaded_hb == ["heartbeat_ext"]
              and len(extensions.manager.tool_specs()) == 0
              and extensions.manager.get_command("heartbeat") is not None,
              f"loaded={loaded_hb} tools={len(extensions.manager.tool_specs())}")

        import sys as _sys
        hb_mod = _sys.modules["companion_ext_heartbeat_ext"]
        hb_fw_mod = _sys.modules["companion_ext_heartbeat_ext.sources.feed_watch"]
        hb_engine_mod = _sys.modules["companion_ext_heartbeat_ext.engine"]

        # 验证 startup 钩子在异步主循环中正常工作，shutdown 可干净回收后台任务
        await extensions.manager.emit("startup", {})
        await extensions.manager.emit("shutdown", {})

        bal_in = (
            [hb_mod.base.Signal(id=f"f{i}", source="feed_watch", title=f"f{i}", summary="") for i in range(12)]
            + [hb_mod.base.Signal(id="c1", source="countdown", title="c1", summary="")]
            + [hb_mod.base.Signal(id="o1", source="other", title="o1", summary="")]
        )
        bal_out = hb_engine_mod._pick_balanced(bal_in, 6)
        check("heartbeat_ext _pick_balanced 避免单一高频源挤占其他信号源",
              {"c1", "o1"} <= {s.id for s in bal_out} and len(bal_out) == 6,
              [s.id for s in bal_out])

        parsed_rss = hb_fw_mod.parse_feed_xml(
            "<rss><channel><item><title>AI News</title><link>https://example.com/1</link>"
            "<description>&lt;b&gt;Release&lt;/b&gt;</description></item></channel></rss>"
        )
        check("heartbeat_ext RSS 解析去标签",
              len(parsed_rss) == 1 and parsed_rss[0]["title"] == "AI News" and parsed_rss[0]["summary"] == "Release",
              parsed_rss)

        # HeartbeatEngine 护栏：免打扰 / 无信号 / dry_run / SILENT / live 投递 / 去重 / 每日上限
        fake_sig = hb_mod.base.Signal(id="countdown:1:1", source="countdown", title="重要提醒", summary="请查收", ts="12-22 12:00")
        sig_box = {"items": [fake_sig]}

        class _FakeSrc:
            name = "countdown"

            async def collect(self, _st, *, now, force=False):
                return list(sig_box["items"]), []

        orig_load_hb = cfg_mod.load
        cfg_mod.load = lambda force=False: hb_cfg
        _pc.register("feishu", _fake_feishu_send)
        try:
            with _patch.object(hb_engine_mod, "build_sources", return_value=[_FakeSrc()]):
                eng = hb_engine_mod.HeartbeatEngine(
                    fake_hb_core, dict(hb_cfg["extensions"]["config"]["heartbeat_ext"]), hb_dir / "eng", extensions.log
                )
                r_quiet_1 = await eng.tick(now=_dt.datetime(2026, 12, 22, 23, 45))
                r_quiet_2 = await eng.tick(now=_dt.datetime(2026, 12, 23, 7, 0))
                check("heartbeat_ext 免打扰时段跳过且不调模型",
                      r_quiet_1["decision"] == "SKIPPED" and r_quiet_1["reason"] == "quiet_hours"
                      and r_quiet_2["decision"] == "SKIPPED" and not judge_calls,
                      f"{r_quiet_1} {r_quiet_2}")

                sig_box["items"] = []
                r_empty = await eng.tick(now=_dt.datetime(2026, 12, 22, 14, 0))
                check("heartbeat_ext 无信号时不调模型",
                      r_empty["decision"] == "NO_SIGNAL" and not judge_calls, r_empty)

                sig_box["items"] = [fake_sig]
                r_dry = await eng.tick(now=_dt.datetime(2026, 12, 22, 14, 10))
                check("heartbeat_ext dry_run 只记草稿不发飞书不写历史",
                      r_dry["decision"] == "DRY_RUN" and not sent_hb and not recorded_hb and len(judge_calls) == 1,
                      f"r={r_dry} sent={sent_hb} rec={recorded_hb}")

                # 去重生效：相同信号不再触发模型
                r_dedup = await eng.tick(now=_dt.datetime(2026, 12, 22, 15, 0))
                check("heartbeat_ext 去重生效（已见信号跳过）",
                      r_dedup["decision"] == "NO_SIGNAL" and len(judge_calls) == 1, r_dedup)

                # live + SILENT 不发送
                eng.ext_cfg["dry_run"] = False
                eng.ext_cfg["max_daily"] = 1
                judge_reply_box["text"] = "SILENT"
                sig_box["items"] = [hb_mod.base.Signal(id="countdown:1:2", source="countdown", title="水文", summary="无")]
                r_silent = await eng.tick(now=_dt.datetime(2026, 12, 22, 15, 30))
                check("heartbeat_ext SILENT 不发送飞书",
                      r_silent["decision"] == "SILENT" and not sent_hb and not recorded_hb, r_silent)

                # live 正常发送 + 回写历史 + 撞每日上限
                judge_reply_box["text"] = "快到期啦，顺手喊你看一下。"
                sig_box["items"] = [hb_mod.base.Signal(id="countdown:1:3", source="countdown", title="套餐到期", summary="明日")]
                r_live = await eng.tick(now=_dt.datetime(2026, 12, 22, 16, 0))
                r_cap = await eng.tick(now=_dt.datetime(2026, 12, 22, 17, 0))
                check("heartbeat_ext live 推送飞书、写回历史并受每日上限约束",
                      r_live["decision"] == "SENT" and len(sent_hb) == 1 and sent_hb[0][0] == "feishu"
                      and len(recorded_hb) == 1 and recorded_hb[0][2] == "proactive:heartbeat"
                      and r_cap["decision"] == "SKIPPED" and r_cap["reason"] == "daily_cap",
                      f"live={r_live} cap={r_cap} sent={sent_hb}")

                # /heartbeat 命令链路（status / pause / resume / run）
                c_status = await extensions.manager.dispatch_text(
                    "/heartbeat status", session="feishu:ou_test", user_id="ou_test", is_owner=True
                )
                c_pause = await extensions.manager.dispatch_text(
                    "/heartbeat pause", session="feishu:ou_test", user_id="ou_test", is_owner=True
                )
                c_resume = await extensions.manager.dispatch_text(
                    "/heartbeat resume", session="feishu:ou_test", user_id="ou_test", is_owner=True
                )
                c_run = await extensions.manager.dispatch_text(
                    "/heartbeat run", session="feishu:ou_test", user_id="ou_test", is_owner=True
                )
                check("heartbeat_ext /heartbeat 命令全链路可用",
                      c_status is not None and "Heartbeat 状态" in c_status and "chat_followup" in c_status
                      and c_pause == "Heartbeat 已暂停。"
                      and c_resume == "Heartbeat 已恢复。"
                      and c_run is not None and "DRY_RUN" in c_run,
                      f"status={c_status} run={c_run}")
        finally:
            _pc.unregister("feishu")
            cfg_mod.load = orig_load_hb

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

            rc_tool = rt_p1.extensions.get_tool("recall")
            rc_desc = (rc_tool.spec.get("function") or {}).get("description", "") if rc_tool else ""
            import logging as _logging
            from extensions.heartbeat_ext.engine import HeartbeatEngine
            hb_eng = HeartbeatEngine(rt_p1, {}, tmp / "hb_p1", _logging.getLogger("test.hb"))
            hb_msgs = hb_eng._build_judge_messages(p1_sess, _dt.datetime.now(), [], set(), [])
            check("recall 与 heartbeat_ext 模型提示词不含“主人”",
                  bool(rc_desc) and "主人" not in rc_desc and "主人" not in hb_msgs[0]["content"],
                  f"rc={rc_desc!r} hb={hb_msgs[0]['content']!r}")
        finally:
            await rt_p1.shutdown()

        # 15. 阶段 2 & 3 回归：web_ext 去 weather_check、/digest 人审轻沉淀
        from extensions import md_memory as md_mod2

        extensions.manager.load_all(core=object(), cfg={"extensions": {"enabled": ["web_ext"]}})
        check("web_ext 仅保留 web_search 与 web_open（移除 weather_check）",
              set(extensions.manager.loaded()["web_ext"].tools) == {"web_search", "web_open"},
              extensions.manager.loaded()["web_ext"].tools)

        # /digest 人审轻沉淀
        forget_policy.invalidate_cache()
        digest_cfg = {
            "admin": {"user_id": "10001"},
            "llm": {"api": "https://example.invalid/v1/chat/completions", "model": "mock"},
            "extensions": {"enabled": ["md_memory"]},
        }
        digest_replies = [
            json.dumps({"candidates": [
                {"title": "项目部署节点", "content": "已迁移至东京 4C8G 节点。", "tags": ["ops"], "supersedes": ""},
                {"title": "咖啡豆偏好", "content": "喜欢水洗耶加雪菲。", "tags": ["life"], "supersedes": ""},
            ]}, ensure_ascii=False),
        ]

        async def _fake_digest_summary(messages, max_tokens=None, **kw):
            return digest_replies.pop(0) if digest_replies else '{"candidates":[]}'

        rt_d = rt_mod.Runtime(digest_cfg, gateway=SimpleNamespace(complete=_p1_complete, stream=_p1_complete, summarize=_fake_digest_summary))
        await rt_d.init_db()
        try:
            d_sess = "private:10001"
            d_dir = paths.DATA / "extensions" / "md_memory"
            d_notes = d_dir / "notes"
            # 先清空可能由前面测试遗留的笔记
            for old_f in list(d_notes.glob("*.md")) if d_notes.exists() else []:
                old_f.unlink()
            md_rec_d = rt_d.extensions.loaded()["md_memory"]
            check("/digest 不增加 md_memory 工具数量（保持 3 个）", len(md_rec_d.tools) == 3, md_rec_d.tools)
            await rt_d.persist_inbound(d_sess, "我们把部署节点迁到了东京 4C8G")
            await rt_d.record_delivery(d_sess, "好的，记下了。")

            # 1) 生成草稿但不写 notes/*.md
            audit.AUDIT_LOG.unlink(missing_ok=True)
            old_meta = md_mod2._Store(d_dir).save("部署节点", "旧节点在广州 2C4G", tags=["ops"])
            digest_replies[:] = [json.dumps({"candidates": [
                {"title": "项目部署节点", "content": "已迁移至东京 4C8G 节点。", "tags": ["ops"], "supersedes": old_meta["id"]},
                {"title": "周末秘密暗号", "content": "周末要去秘密暗号咖啡馆。", "tags": ["life"], "supersedes": ""},
            ]}, ensure_ascii=False)]
            gen_out = await rt_d.extensions.dispatch_text("/digest 7", session=d_sess, is_owner=True)
            show_out = await rt_d.extensions.dispatch_text("/digest show", session=d_sess, is_owner=True)
            check("/digest 生成待确认候选且未直接写入 notes",
                  "项目部署节点" in (gen_out or "") and "项目部署节点" in (show_out or "")
                  and len(list(d_notes.glob("*.md"))) == 1,
                  f"gen={gen_out} notes={list(d_notes.glob('*.md'))}")

            # 2) keep 1：仅写入第 1 条，取代链生效并记入 audit.jsonl，同时清空未选第 2 条
            keep_out = await rt_d.extensions.dispatch_text("/digest keep 1", session=d_sess, is_owner=True)
            audit_rows_d = audit.recent(10)
            after_show = await rt_d.extensions.dispatch_text("/digest show", session=d_sess, is_owner=True)
            check("/digest keep 1 写入选中条目、取代旧条目、记录审计并清空草稿",
                  "项目部署节点" in (keep_out or "") and "已取代" in (keep_out or "")
                  and any(r.get("action") == "digest_keep" and r.get("session") == d_sess for r in audit_rows_d)
                  and "没有待确认" in (after_show or "")
                  and not any("秘密暗号" in f.read_text(encoding="utf-8") for f in d_notes.glob("*.md")),
                  f"keep={keep_out} audit={audit_rows_d} after={after_show}")

            # 3) 二次遗忘拦截：生成后执行 /forget mute 再 keep all
            digest_replies[:] = [json.dumps({"candidates": [
                {"title": "待禁提测试", "content": "这条包含晚间禁提暗号内容。", "tags": [], "supersedes": ""},
            ]}, ensure_ascii=False)]
            await rt_d.extensions.dispatch_text("/digest 7", session=d_sess, is_owner=True)
            await forget_policy.suppress(rt_d, "晚间禁提暗号")
            blocked_keep = await rt_d.extensions.dispatch_text("/digest keep all", session=d_sess, is_owner=True)
            check("/digest keep 二次校验拦截遗忘候选",
                  "拦截" in (blocked_keep or "")
                  and not any("晚间禁提暗号" in f.read_text(encoding="utf-8") for f in d_notes.glob("*.md")),
                  blocked_keep)

            # 4) /digest drop 清空待确认草稿
            digest_replies[:] = [json.dumps({"candidates": [
                {"title": "可丢弃草稿", "content": "只是试一下 drop。", "tags": [], "supersedes": ""},
            ]}, ensure_ascii=False)]
            await rt_d.extensions.dispatch_text("/digest 7", session=d_sess, is_owner=True)
            drop_out = await rt_d.extensions.dispatch_text("/digest drop", session=d_sess, is_owner=True)
            check("/digest drop 清空待确认草稿",
                  "已丢弃" in (drop_out or "")
                  and not (d_dir / "digest_pending.json").exists(),
                  drop_out)
        finally:
            await rt_d.shutdown()

        # 16. 创意功能批次回归：threads 块 + /now 24h 淡出 + 双向 related + /digest 花园修剪 + countdown/feed_watch
        forget_policy.invalidate_cache()
        feat_cfg = {
            "admin": {"user_id": "10001"},
            "llm": {"api": "https://example.invalid/v1/chat/completions", "model": "mock"},
            "extensions": {"enabled": ["core_memory", "md_memory", "heartbeat_ext"]},
        }
        feat_replies: list[str] = []

        async def _fake_feat_summary(messages, max_tokens=None, **kw):
            return feat_replies.pop(0) if feat_replies else '{"candidates":[]}'

        rt_f = rt_mod.Runtime(feat_cfg, gateway=SimpleNamespace(complete=_p1_complete, stream=_p1_complete, summarize=_fake_feat_summary))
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

            # (b) md_memory 卡片盒双向 related 链接
            fm_dir = paths.DATA / "extensions" / "md_memory"
            for old_f in list((fm_dir / "notes").glob("*.md")) if (fm_dir / "notes").exists() else []:
                old_f.unlink()
            fm_store = md_mod2._Store(fm_dir)
            n1 = fm_store.save("动画分镜思路", "偏好低饱和胶片质感", tags=["art"])
            n2 = fm_store.save("配乐参考", "想配克制的钢琴与环境音", tags=["music"], related=[n1["id"]])
            r1 = fm_store.read(n1["id"])
            r2 = fm_store.read(n2["id"])
            check("md_memory save(related=...) 自动双向挂链且 read 带出关联标题",
                  f"[{n2['id']}] 配乐参考" in r1 and f"[{n1['id']}] 动画分镜思路" in r2,
                  f"r1={r1}\nr2={r2}")

            # (c) /digest 花园修剪：新增(带 related) + 修剪归档(保留 as_of) + 更新共同线头
            audit.AUDIT_LOG.unlink(missing_ok=True)
            stale_n = fm_store.save("临时买票计划", "打算周末去城东展览", tags=["tmp"])
            await rt_f.persist_inbound(f_sess, "城东展览取消了，改成在家研究卡片盒和配乐")
            await rt_f.record_delivery(f_sess, "挺好，顺手把那段灵感留下来。")
            feat_replies[:] = [json.dumps({"candidates": [
                {"kind": "add", "title": "卡片盒整理习惯", "content": "喜欢用轻量双向链接串笔记", "tags": ["pkm"], "related": [n1["id"]]},
                {"kind": "prune", "target_id": stale_n["id"], "reason": "展览已取消"},
                {"kind": "thread", "content": "下次聊聊怎么把胶片色调和钢琴声搭在一起"},
            ]}, ensure_ascii=False)]
            g_out = await rt_f.extensions.dispatch_text("/digest 7", session=f_sess, is_owner=True)
            k_out = await rt_f.extensions.dispatch_text("/digest keep all", session=f_sess, is_owner=True)
            stale_hits = fm_store.search("城东展览")
            stale_asof = fm_store.search("城东展览", as_of="2099-01-01")
            r1_after = fm_store.read(n1["id"])
            f_threads_after = cm_port.read("threads")
            aud_actions = {r.get("action") for r in audit.recent(10)}
            check("/digest 花园修剪联动新增(related)、归档旧条与更新 threads 且零新增工具",
                  "[新增]" in (g_out or "") and "[修剪]" in (g_out or "") and "[线头]" in (g_out or "")
                  and "已写入" in (k_out or "") and "已归档" in (k_out or "") and "已更新共同线头" in (k_out or "")
                  and not stale_hits
                  and not stale_asof
                  and "卡片盒整理习惯" in r1_after
                  and "胶片色调和钢琴声" in f_threads_after
                  and {"digest_keep", "digest_prune", "digest_thread"} <= aud_actions
                  and len(rt_f.extensions.loaded()["md_memory"].tools) == 3,
                  f"g={g_out}\nk={k_out}\naud={aud_actions}\nthreads={f_threads_after}")
            # 归档条目退出活跃检索，但仍留在原 Markdown 供 as_of 回溯（验证 archive_reason 落盘）
            stale_raw = (fm_dir / "notes" / f"{stale_n['id']}.md").read_text(encoding="utf-8")
            check("digest_prune 归档保留原文件与 archive_reason", "archive_reason: 展览已取消" in stale_raw, stale_raw)

            # (d) heartbeat_ext: countdown 与 feed_watch
            import datetime as _dt2
            from extensions.heartbeat_ext.base import RESERVED_SLOTS as _RES, registered_source_names as _rsn
            from extensions.heartbeat_ext.sources.countdown import CountdownSource
            from extensions.heartbeat_ext.sources.feed_watch import FeedWatchSource
            check("countdown 与 feed_watch 已从预留空位移入正式注册表",
                  "countdown" in _rsn() and "feed_watch" in _rsn()
                  and "countdown" not in _RES and "feed_watch" not in _RES and "chat_followup" in _RES,
                  f"reg={_rsn()} res={sorted(_RES)}")

            now_cd = _dt2.datetime(2026, 12, 25, 10, 0)
            cd_src = CountdownSource({
                "items": [
                    {"name": "Token Plan 到期", "date": "2026-12-28", "remind_days": [7, 3, 1, 0], "note": "提前切路由"},
                    {"name": "远期续费", "date": "2027-01-10", "remind_days": [7, 3, 1, 0]},
                ]
            }, {})
            cd_sigs, cd_errs = await cd_src.collect({}, now=now_cd, force=False)
            cd_force, _ = await cd_src.collect({}, now=now_cd, force=True)
            check("countdown 平时精准命中 remind_days，force 预览 30 天内全部",
                  not cd_errs and len(cd_sigs) == 1 and "还剩 3 天" in cd_sigs[0].title and len(cd_force) == 2,
                  f"sigs={cd_sigs} force={cd_force} errs={cd_errs}")

            import httpx as _httpx
            sample_rss = (
                "<?xml version='1.0' encoding='UTF-8'?><rss version='2.0'><channel><title>Demo</title>"
                "<item><title>Fresh Post</title><link>https://blog.example.com/fresh</link>"
                "<description>Nice article</description><pubDate>Fri, 25 Dec 2026 08:00:00 GMT</pubDate></item>"
                "<item><title>Old Post</title><link>https://blog.example.com/old</link>"
                "<description>Stale</description><pubDate>Mon, 01 Dec 2025 08:00:00 GMT</pubDate></item>"
                "</channel></rss>"
            )
            def _feed_handler(req):
                return _httpx.Response(200, text=sample_rss)
            orig_async_client = _httpx.AsyncClient
            with _patch.object(_httpx, "AsyncClient", lambda **kw: orig_async_client(
                transport=_httpx.MockTransport(_feed_handler), **{k: v for k, v in kw.items() if k != "transport"}
            )):
                fw_src = FeedWatchSource({
                    "feeds": [
                        {"name": "DemoBlog", "url": "https://blog.example.com/rss.xml"},
                        {"name": "BadLocal", "url": "http://127.0.0.1:9999/feed"},
                    ],
                    "max_age_hours": 72,
                    "per_feed_limit": 3,
                }, {})
                fw_sigs, fw_errs = await fw_src.collect({}, now=_dt2.datetime(2026, 12, 25, 10, 0, tzinfo=_dt2.timezone.utc))
            check("feed_watch 抓取新鲜条目、过滤过期项并拒绝本机回环地址",
                  len(fw_sigs) == 1 and "Fresh Post" in fw_sigs[0].title
                  and any("BadLocal" in e for e in fw_errs),
                  f"sigs={fw_sigs} errs={fw_errs}")

            # (e) md_memory weekly_digest 定时草稿推送（默认关闭，开启后仅推送草稿、绝不自动落盘、无候选静默、支持回退通道）
            check("weekly_digest 默认关闭时不注册定时任务",
                  not any(j.name == "ext:md_memory:weekly_digest" for j in rt_f.extensions.jobs()))
        finally:
            await rt_f.shutdown()

        wd_cfg = {
            "admin": {"user_id": "10001"},
            "llm": {"api": "https://example.invalid/v1/chat/completions", "model": "mock"},
            "extensions": {
                "enabled": ["core_memory", "md_memory"],
                "config": {
                    "md_memory": {
                        "weekly_digest": {
                            "enabled": True,
                            "weekday": 6,
                            "hour": 21,
                            "minute": 0,
                            "days": 7,
                            "channel": "qq",
                            "fallback_channel": "feishu",
                        }
                    }
                },
            },
        }
        wd_calls = 0
        wd_replies: list[str] = []

        async def _fake_wd_summary(messages, max_tokens=None, **kw):
            nonlocal wd_calls
            wd_calls += 1
            return wd_replies.pop(0) if wd_replies else '{"candidates":[]}'

        rt_wd = rt_mod.Runtime(wd_cfg, gateway=SimpleNamespace(complete=_p1_complete, stream=_p1_complete, summarize=_fake_wd_summary))
        await rt_wd.init_db()
        wd_sent: list[tuple[str, str]] = []
        from app_core import proactive_channels as _wd_pc
        from extensions.md_memory import digest as _wd_digest
        try:
            check("weekly_digest 开启后注册定时任务且工具数保持 3 个",
                  any(j.name == "ext:md_memory:weekly_digest" for j in rt_wd.extensions.jobs())
                  and len(rt_wd.extensions.loaded()["md_memory"].tools) == 3)
            wd_sess = "private:10001"
            wd_dir = paths.DATA / "extensions" / "md_memory"
            for old_f in list((wd_dir / "notes").glob("*.md")) if (wd_dir / "notes").exists() else []:
                old_f.unlink()
            await rt_wd.persist_inbound(wd_sess, "最近在折腾每周记忆草稿")
            await rt_wd.record_delivery(wd_sess, "听起来很省心")

            async def _send_feishu(text: str):
                wd_sent.append(("feishu", text))
                return True

            _wd_pc.register("feishu", _send_feishu)
            _wd_pc.unregister("qq")

            # 非周日跳过（零模型调用）
            r_skip = await _wd_digest.run_weekly_draft(
                rt_wd, md_mod2._Store(wd_dir), wd_dir,
                now=_dt2.datetime(2026, 12, 25, 21, 0),  # 周五
                weekday=6, channel="qq", fallback_channel="feishu",
                core_port=rt_wd.extensions.resolve("core_memory"),
            )
            check("weekly_digest 非目标星期几直接跳过且零模型调用",
                  r_skip["status"] == "skip_weekday" and wd_calls == 0 and not wd_sent, r_skip)

            # 周日无候选静默
            wd_replies[:] = ['{"candidates":[]}']
            r_silent = await _wd_digest.run_weekly_draft(
                rt_wd, md_mod2._Store(wd_dir), wd_dir,
                now=_dt2.datetime(2026, 12, 27, 21, 0),  # 周日
                weekday=6, channel="qq", fallback_channel="feishu",
                core_port=rt_wd.extensions.resolve("core_memory"),
            )
            check("weekly_digest 无候选时保持静默",
                  r_silent["status"] == "silent" and not wd_sent, r_silent)

            # 周日有候选 -> qq 未注册自动回退飞书、不写入 notes/*.md、不污染 chat.db
            with sqlite3.connect(rt_mod.DB) as _con:
                cnt_before = _con.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
            wd_replies[:] = [json.dumps({"candidates": [
                {"kind": "add", "title": "周报自动草稿测试", "content": "周末定期发草稿让人确认", "tags": ["digest"]},
            ]}, ensure_ascii=False)]
            r_sent = await _wd_digest.run_weekly_draft(
                rt_wd, md_mod2._Store(wd_dir), wd_dir,
                now=_dt2.datetime(2026, 12, 27, 21, 0),
                weekday=6, channel="qq", fallback_channel="feishu",
                core_port=rt_wd.extensions.resolve("core_memory"),
            )
            with sqlite3.connect(rt_mod.DB) as _con:
                cnt_after = _con.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
            check("weekly_digest 推送草稿并支持回退飞书、不自动写 notes 或聊天记录",
                  r_sent["status"] == "sent" and r_sent["channel"] == "feishu"
                  and len(wd_sent) == 1 and "每周记忆花园草稿" in wd_sent[0][1]
                  and (wd_dir / "digest_pending.json").is_file()
                  and len(list((wd_dir / "notes").glob("*.md"))) == 0
                  and cnt_before == cnt_after,
                  f"res={r_sent} sent={wd_sent} cnt={cnt_before}->{cnt_after}")
        finally:
            _wd_pc.unregister("feishu")
            _wd_pc.unregister("qq")
            await rt_wd.shutdown()

        # 零工具纯聊天模式 + auto_open_url 钩子
        from app_core import web as _web_mod
        zero_cfg = {
            "kernel": {"mode": "minimal"},
            "extensions": {
                "enabled": ["core_memory", "md_memory", "web_ext", "media"],
                "config": {
                    "core_memory": {"tools_enabled": False},
                    "md_memory": {"tools_enabled": False, "auto_recall": False, "auto_extract": False},
                    "web_ext": {"tools_enabled": False, "auto_weather": False, "auto_open_url": True},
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
            from app_core.memory_port import MemoryItem
            mem_port = rt_rec.extensions.resolve("memory")
            await mem_port.remember(MemoryItem("fact", "青岚项目是水彩短片灵感", payload={"title": "青岚笔记"}))
            rec_sess = "private:42"
            await rt_rec.persist_inbound(rec_sess, "昨天想到青岚这个镜头特别有夏天感")
            await rt_rec.record_assistant(rec_sess, "关于青岚的长篇分析回复：第一点结构拆解，第二点叙事节奏。")
            await rt_rec.persist_inbound(rec_sess, "/note 青岚命令测试")
            await rt_rec.persist_inbound(rec_sess, "青岚 已遗忘暗号 这句不该被召回")
            await forget_policy.suppress(rt_rec, "已遗忘暗号")

            rec_out = await rt_rec.tools.execute(rt_rec, "recall", {"query": "青岚", "limit": 5})
            check("recall 返回 md_memory 笔记和 user 原话，排除 assistant / /cmd / 遗忘项",
                  "[note]" in rec_out and "水彩短片灵感" in rec_out
                  and "夏天感" in rec_out
                  and "长篇分析回复" not in rec_out
                  and "/note" not in rec_out
                  and "已遗忘暗号" not in rec_out,
                  rec_out)
        finally:
            await rt_rec.shutdown()
            paths.DATA = tmp
            rt_mod.DB = tmp / "chat.db"
            history.DB = tmp / "chat.db"

        # 零残留清空
        extensions.manager.load_all(core=object(), cfg={"extensions": {"enabled": []}})
        check("清空 enabled 后扩展完全卸载", not extensions.manager.loaded() and not extensions.manager.tool_specs())
    finally:
        extensions.manager.reset()
        paths.DATA = orig_data
        paths.QDATA = orig_qdata
        rt_mod.DB = orig_rt_db
        history.DB = orig_hist_db
        audit.AUDIT_LOG = orig_audit_log
        audit.PENDING_FILE = orig_pending
        audit.EXECUTING_FILE = orig_exec


def main() -> int:
    asyncio.run(run_checks())
    return report()


if __name__ == "__main__":
    raise SystemExit(main())
