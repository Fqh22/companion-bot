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
    from app_core import audit, commands, config as cfg_mod, extensions, forget_policy, history, paths, runtime as rt_mod, tool_loop as tl_mod
    from app_core.runtime import ExtensionTools, Runtime
    from extensions.mcp_connector import client as mcp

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
        # 1. 加载内置参考扩展 scratchpad
        cfg = {
            "kernel": {"mode": "minimal"},
            "extensions": {
                "enabled": ["scratchpad"],
                "config": {"scratchpad": {"max_items": 5, "ttl_days": 7}},
            },
            "tools": {"require_approval": True},
        }
        loaded = extensions.manager.load_all(core=object(), cfg=cfg, ext_dir=CODE / "extensions")
        check("成功加载 scratchpad 扩展", loaded == ["scratchpad"], loaded)
        check("扩展工具进入 ExtensionTools.all_tools", any(
            (t.get("function") or {}).get("name") == "scratch_add" for t in ext_tools.all_tools()
        ))
        check("只读/写策略正确识别",
              "scratch_read" in ext_tools.read_only_names()
              and "scratch_add" not in ext_tools.read_only_names())

        # 2. 写工具自动走 /approve 授权门，批准后执行并落审计链
        orig_load = cfg_mod.load
        orig_err = cfg_mod.load_error
        cfg_mod.load = lambda force=False: cfg
        cfg_mod.load_error = lambda: ""
        try:
            gated = await ext_tools.execute(object(), "scratch_add", {"text": "买牛奶", "pinned": True})
            check("扩展写工具被授权门拦截", "/approve " in gated, gated)
            pending = audit.pending_ids()
            check("待授权队列已落盘", len(pending) == 1, pending)
            rid = pending[0]
            decision = audit.decide(rid, True, by="owner")
            check("主人批准成功", decision is not None and decision["name"] == "scratch_add", decision)
            done = await ext_tools.execute(object(), "scratch_add", decision["args"],
                                           approved=True, request_id=rid)
            check("批准后扩展写工具执行成功", "买牛奶" in done, done)
            ok_chain, errs = audit.verify_chain(audit.recent(20, path=audit.AUDIT_LOG))
            check("扩展写操作写入哈希审计链", ok_chain and not errs, errs)
        finally:
            cfg_mod.load = orig_load
            cfg_mod.load_error = orig_err

        # 3. before_prompt 钩子与 /scratch 命令
        injected = await extensions.manager.run_before_prompt({"owner": True, "user_text": "hi"})
        check("before_prompt 注入置顶随手记", "买牛奶" in injected, injected)
        cctx = commands.CommandContext(session="private:1", user_id="1", is_owner=True)
        cmd_out = await extensions.manager.dispatch_command("/scratch", cctx)
        check("扩展命令 /scratch 可执行", cmd_out is not None and "买牛奶" in cmd_out, cmd_out)
        check("扩展定时任务已注册", any(j.name == "ext:scratchpad:prune" for j in extensions.manager.jobs()))

        # 4. 受控写 MCP（fail-closed：默认需授权）
        mcp_cfg = {
            "enabled": True,
            "servers": [{
                "name": "demo",
                "command": sys.executable,
                "args": ["-c", "pass"],
                "tools": [
                    {"name": "ping", "read_only": True, "description": "读"},
                    {"name": "mutate", "read_only": False, "description": "写"},
                ],
            }],
        }
        mcp.set_config(mcp_cfg)
        cfg_mod.load = lambda force=False: {"kernel": {"mode": "minimal"}, "tools": {"require_approval": True}, "mcp": mcp_cfg}
        cfg_mod.load_error = lambda: ""
        try:
            specs = mcp.tool_specs(mcp_cfg)
            names = [n for n, _, _ in specs]
            check("MCP 同时注册白名单读写工具",
                  names == ["mcp__demo__ping", "mcp__demo__mutate"], names)
            check("写 MCP 识别为副作用且默认需授权",
                  mcp.is_side_effect("mcp__demo__mutate") and mcp.requires_approval("mcp__demo__mutate"))
            extensions.manager.load_all(
                core=object(),
                cfg={"kernel": {"mode": "minimal"}, "extensions": {"enabled": ["mcp_connector"]}},
                ext_dir=CODE / "extensions",
            )
            mcp_gated = await ext_tools.execute(object(), "mcp__demo__mutate", {"k": "v"})
            check("写 MCP 未授权时被 /approve 拦截", "/approve " in mcp_gated, mcp_gated)
        finally:
            cfg_mod.load = orig_load
            cfg_mod.load_error = orig_err
            mcp.set_config(None)

        # 5. 纯微内核工具集合 + 外置扩展（含 md_memory 与 core_memory）
        loaded_real = extensions.manager.load_all(
            core=object(),
            cfg={"extensions": {"enabled": ["scratchpad", "web_ext", "ops_cmd", "md_memory", "core_memory"]}},
            ext_dir=CODE / "extensions",
        )
        check("加载外置扩展（含 md_memory / core_memory）",
              loaded_real == ["scratchpad", "web_ext", "ops_cmd", "md_memory", "core_memory"],
              loaded_real)
        min_names = {(t.get("function") or {}).get("name") for t in ext_tools.all_tools()}
        check("无旧内置业务工具污染（memory_search/memory_read/note_write/meme_send/kb_search）",
              "memory_search" not in min_names and "memory_read" not in min_names
              and "note_write" not in min_names and "meme_send" not in min_names
              and "kb_search" not in min_names,
              sorted(min_names))
        check("保留已启用扩展工具",
              {"scratch_add", "web_search", "md_mem_search", "md_mem_save", "core_mem_update"} <= min_names,
              sorted(min_names))
        check("外置扩展命令与定时任务就位",
              extensions.manager.get_command("ping") is not None
              and extensions.manager.get_command("help") is not None
              and extensions.manager.get_command("mdmem") is not None
              and extensions.manager.get_command("coremem") is not None
              and any(j.name == "ext:scratchpad:prune" for j in extensions.manager.jobs())
              and any(j.name == "ext:md_memory:reindex" for j in extensions.manager.jobs()))

        # 验证 A2：tools.require_approval=True 时，core_mem_update / md_mem_save 自动落盘+快照+审计链
        # 而 scratch_add 与写 MCP 仍强制 /approve
        forget_policy.invalidate_cache()
        approval_cfg = {
            "admin": {"user_id": "1"},
            "llm": {"model": "fake", "api": "https://example.invalid/v1/chat/completions"},
            "kernel": {"mode": "minimal"},
            "extensions": {"enabled": ["scratchpad", "meme_ext", "md_memory", "core_memory"]},
            "tools": {"require_approval": True},
        }
        cfg_mod.load = lambda force=False: approval_cfg
        cfg_mod.load_error = lambda: ""
        audit.AUDIT_LOG.unlink(missing_ok=True)
        audit.PENDING_FILE.unlink(missing_ok=True)
        audit.EXECUTING_FILE.unlink(missing_ok=True)
        try:
            # 1) md_memory 写入 -> 自动落盘不弹 /approve -> 增量索引不调用 unlink -> 取代链 -> 检索
            s1 = await ext_tools.execute(object(), "md_mem_save",
                                         {"title": "部署主机", "content": "线上跑在 2C4G 云服务器", "tags": ["ops"]})
            check("md_memory 开启全局审批后仍自动写入", "部署主机" in s1 and "/approve" not in s1, s1)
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

            # 3) core_memory 自动写入 + 快照 + Runtime.reply 中稳定前缀位于历史之前
            u1 = await ext_tools.execute(object(), "core_mem_update",
                                         {"block": "focus", "content": "正在把 companion-bot 改造成微内核"})
            check("core_memory 开启全局审批后仍自动写入", "focus" in u1 and "/approve" not in u1, u1)
            await ext_tools.execute(object(), "core_mem_update",
                                    {"block": "focus", "content": "正在把 companion-bot 改造成微内核\n秘密词需要保密"})
            snaps = list((tmp / "extensions" / "core_memory" / "snapshots").glob("focus-*.md"))
            check("core_memory 更新自动保留快照", len(snaps) >= 1 and "秘密词" not in snaps[0].read_text(encoding="utf-8"), str(snaps))
            rows_audit = audit.recent(10)
            ok_chain2, errs2 = audit.verify_chain(rows_audit)
            check("core_memory 与 md_memory 写入均记入 audit 哈希链",
                  ok_chain2 and not errs2
                  and any(r.get("action") == "core_mem_update" for r in rows_audit)
                  and any(r.get("action") == "md_mem_save" for r in rows_audit),
                  str([r.get("action") for r in rows_audit]))

            cm_stable = await extensions.manager.run_before_prompt_stable({"owner": True, "user_text": "hi"})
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
            cm_muted = await extensions.manager.run_before_prompt_stable({"owner": True, "user_text": "hi"})
            md_muted = await ext_tools.execute(object(), "md_mem_search", {"query": "秘密词"})
            md_listed = await extensions.manager.dispatch_text("/mdmem list", session="private:1", user_id="1", is_owner=True)
            check("/forget mute 屏蔽 core_memory 中包含禁提词的行",
                  "微内核" in cm_muted and "秘密词" not in cm_muted, cm_muted)
            check("/forget mute 屏蔽 md_memory 检索与列表",
                  "秘密词" not in md_muted and "秘密备忘" not in (md_listed or ""),
                  f"search={md_muted} list={md_listed}")

            # 5) scratch_add 在全局审批开启下仍被拦截
            sc_gated = await ext_tools.execute(object(), "scratch_add", {"text": "仍需审批"})
            check("普通扩展写工具 scratch_add 仍受全局 /approve 拦截", "/approve " in sc_gated, sc_gated)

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

            # 7) meme_ext 统计正确读取嵌套 hits
            from extensions.meme_ext import meme as meme_mod
            extensions.manager.load_all(
                core=object(),
                cfg={"kernel": {"mode": "minimal"}, "extensions": {"enabled": ["meme_ext"]}},
                ext_dir=CODE / "extensions",
            )
            with _patch.object(meme_mod, "stats", return_value={
                "total": 12, "hits": {"semantic": 7, "category": 3, "none": 2},
            }):
                mstats = await extensions.manager.dispatch_text(
                    "/meme_ext_stats", session="private:1", user_id="1", is_owner=True)
            check("meme_ext 统计正确读取 hits 子字典",
                  mstats is not None and "语义命中 7" in mstats and "分类回退 3" in mstats and "未命中 2" in mstats,
                  mstats)

            # 8) Runtime 非主人会话隔离 + 写工具不被标为只读
            iso_cfg = {
                "admin": {"user_id": "1"},
                "llm": {"model": "fake", "api": "https://example.invalid/v1/chat/completions"},
                "kernel": {"mode": "minimal"},
                "extensions": {"enabled": ["scratchpad", "meme_ext", "md_memory", "core_memory", "mcp_connector"]},
                "tools": {"require_approval": True},
                "mcp": mcp_cfg,
            }
            mcp.set_config(mcp_cfg)
            cfg_mod.load = lambda force=False: iso_cfg
            captured_banned: list[set[str]] = []

            async def _capture_run(_core, _msgs, *, tools_banned, **_kw):
                captured_banned.append(set(tools_banned))
                return "ok"

            rt_iso = Runtime(iso_cfg, gateway=fake_gw)
            await rt_iso.init_db()
            with _patch.object(tl_mod, "run", side_effect=_capture_run):
                await rt_iso.reply("private:999", "hi")
            non_owner_banned = captured_banned[0]
            ro_names = rt_iso.tools.read_only_names()
            check("非主人会话拦截私有扩展与全部 MCP 工具",
                  {"md_mem_search", "md_mem_read", "md_mem_save", "core_mem_update",
                   "scratch_read", "scratch_add", "mcp__demo__ping", "mcp__demo__mutate"} <= non_owner_banned,
                  sorted(non_owner_banned))
            check("非主人会话放行 public=True 的扩展工具 meme_send",
                  "meme_send" not in non_owner_banned, sorted(non_owner_banned))
            check("写工具不被标为只读",
                  not ({"scratch_add", "md_mem_save", "core_mem_update", "mcp__demo__mutate"} & ro_names),
                  sorted(ro_names))
            await rt_iso.shutdown()
            mcp.set_config(None)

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
            mcp.set_config(None)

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
        out2 = await extensions.manager.run_before_prompt({"owner": True})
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

        # 8. 旧记忆幂等迁移脚本（profile.json + livingmemory.db + chat.db -> core_memory / md_memory / L0 FTS5）
        import importlib.util
        import json

        mig_spec = importlib.util.spec_from_file_location("_test_mig_v2", HERE / "migrate-memory-v2.py")
        mig_mod = importlib.util.module_from_spec(mig_spec)
        mig_spec.loader.exec_module(mig_mod)

        mig_data = tmp / "mig_data"
        mig_qdata = tmp / "mig_qdata"
        (mig_qdata / "workspace" / "learn").mkdir(parents=True, exist_ok=True)
        mig_data.mkdir(parents=True, exist_ok=True)
        (mig_qdata / "workspace" / "learn" / "profile.json").write_text(
            json.dumps({
                "fields": {
                    "明确讨厌": "讨厌啰嗦的废话开场白",
                    "审美与偏好": "喜欢极简黑白灰界面",
                    "当前项目": "companion-bot 微内核改造" + "长" * 60,
                    "职业与求职": "正在探索 AI Agent 与个人软件工程方向" + "忙" * 60,
                }
            }, ensure_ascii=False),
            encoding="utf-8",
        )
        with sqlite3.connect(mig_qdata / "livingmemory.db") as mcon:
            mcon.execute(
                "CREATE TABLE documents (id INTEGER PRIMARY KEY AUTOINCREMENT,"
                "doc_id TEXT UNIQUE, text TEXT, metadata TEXT, created_at REAL, updated_at REAL)"
            )
            mcon.execute(
                "INSERT INTO documents(doc_id, text, metadata, created_at, updated_at) VALUES (?,?,?,?,?)",
                ("doc-active-1", "偏好手冲耶加雪菲，不加糖不加奶",
                 json.dumps({
                     "status": "active", "importance": 0.9, "category": "preference",
                     "type": "insight", "source_msg_ids": [12, 15],
                 }, ensure_ascii=False),
                 1700000000.0, 1700000000.0),
            )
            mcon.execute(
                "INSERT INTO documents(doc_id, text, metadata, created_at, updated_at) VALUES (?,?,?,?,?)",
                ("doc-deleted-2", "已删除的旧测试记忆",
                 json.dumps({"status": "deleted", "importance": 0.9}, ensure_ascii=False),
                 1700000000.0, 1700000000.0),
            )
            mcon.commit()
        with sqlite3.connect(mig_data / "chat.db") as ccon:
            ccon.execute(
                "CREATE TABLE messages (id INTEGER PRIMARY KEY AUTOINCREMENT,"
                "session TEXT NOT NULL, role TEXT NOT NULL, content TEXT NOT NULL, ts REAL NOT NULL)"
            )
            ccon.execute(
                "INSERT INTO messages(session, role, content, ts) VALUES (?,?,?,?)",
                ("private:1", "user", "旧库里的咖啡偏好原话", 1700000000.0),
            )
            ccon.commit()

        dry = mig_mod.run_migration(data_dir=mig_data, qdata_dir=mig_qdata, apply=False)
        check("迁移脚本 dry-run 不写入文件",
              dry["profile"]["blocks_found"] == 3 and dry["livingmemory"]["docs_found"] == 1
              and not (mig_data / "extensions").exists(), dry)

        applied = mig_mod.run_migration(
            data_dir=mig_data, qdata_dir=mig_qdata, apply=True, max_block_chars=100,
        )
        check("迁移脚本 apply 成功迁移画像、活跃记忆与 L0 FTS5，并告警超长块",
              applied["profile"]["blocks_written"] == 3
              and applied["profile"]["blocks_truncated"] == 1
              and applied["livingmemory"]["docs_written"] == 1
              and applied["livingmemory"]["indexed"] == 1
              and applied["l0_fts"] == 1, applied)
        mig_note = (mig_data / "extensions" / "md_memory" / "notes" / "legacy-doc-active-1.md").read_text(encoding="utf-8")
        check("迁移脚本保留 memory_type 与 source_msg_ids",
              "memory_type: insight" in mig_note and "source_msg_ids:" in mig_note and "- 12" in mig_note and "- 15" in mig_note,
              mig_note)
        check("core_memory 三块内容正确分流",
              "废话开场白" in (mig_data / "extensions" / "core_memory" / "style.md").read_text(encoding="utf-8")
              and "微内核改造" in (mig_data / "extensions" / "core_memory" / "focus.md").read_text(encoding="utf-8")
              and "黑白灰" in (mig_data / "extensions" / "core_memory" / "user.md").read_text(encoding="utf-8"))

        rerun = mig_mod.run_migration(data_dir=mig_data, qdata_dir=mig_qdata, apply=True)
        check("迁移脚本重复执行保持幂等（跳过已有条目）",
              rerun["profile"]["blocks_written"] == 0 and rerun["profile"]["blocks_skipped"] == 3
              and rerun["livingmemory"]["docs_written"] == 0 and rerun["livingmemory"]["docs_skipped"] == 1,
              rerun)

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
