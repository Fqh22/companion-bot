#!/usr/bin/env python3
"""md_memory（取代链/FTS5/路径防护/禁提）、/digest 花园修剪、双向 related 与 weekly_digest 离线验收。"""
from __future__ import annotations

import asyncio
import json
import sqlite3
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
    import datetime as _dt2
    from app_core import config as cfg_mod, paths, runtime as rt_mod
    from app_core.channel import proactive_channels as _wd_pc
    from app_core.host import audit, extensions
    from app_core.runtime import ExtensionTools
    from app_core.storage import forget_policy
    from extensions import md_memory as md_mod2
    from extensions.md_memory import digest as _wd_digest

    with _Sandbox("ext-md-"):
        ext_tools = ExtensionTools(extensions.manager)
        orig_load = cfg_mod.load
        orig_err = cfg_mod.load_error
        approval_cfg = {
            "admin": {"user_id": "1"},
            "llm": {"model": "fake", "api": "https://example.invalid/v1/chat/completions"},
            "kernel": {"mode": "minimal"},
            "extensions": {"enabled": ["md_memory", "core_memory"]},
            "tools": {"require_approval": True, "approval_exempt": ["core_mem_update", "md_mem_save"]},
        }
        cfg_mod.load = lambda force=False: approval_cfg
        cfg_mod.load_error = lambda: ""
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
            rows_audit = audit.recent(10)
            ok_chain, errs = audit.verify_chain(rows_audit)
            md_rows = [r for r in rows_audit if r.get("action") == "md_mem_save"]
            check("md_memory 写入记入 audit 哈希链且含 session/target",
                  ok_chain and not errs
                  and any(r.get("session") == "private:1" and r.get("target") == old_id for r in md_rows)
                  and "部署主机" not in str(md_rows) and "线上跑在" not in str(md_rows),
                  str(rows_audit))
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
            await ext_tools.execute(object(), "md_mem_save",
                                    {"title": "秘密备忘", "content": "这里包含秘密词应该被屏蔽"})
            await forget_policy.suppress(object(), "秘密词")
            md_muted = await ext_tools.execute(object(), "md_mem_search", {"query": "秘密词"})
            md_listed = await extensions.manager.dispatch_text("/mdmem list", session="private:1", user_id="1", is_owner=True)
            check("/forget mute 屏蔽 md_memory 检索与列表",
                  "秘密词" not in md_muted and "秘密备忘" not in (md_listed or ""),
                  f"search={md_muted} list={md_listed}")
        finally:
            cfg_mod.load = orig_load
            cfg_mod.load_error = orig_err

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
                {"title": "第二条", "content": "另一个独立话题。", "tags": [], "supersedes": ""},
            ]}, ensure_ascii=False)]
            await rt_d.extensions.dispatch_text("/digest 7", session=d_sess, is_owner=True)
            await forget_policy.suppress(rt_d, "晚间禁提暗号")
            filtered = await rt_d.extensions.dispatch_text("/digest show", session=d_sess, is_owner=True)
            check("草稿禁提后不泄露标题或正文，保留后续编号",
                  "待禁提测试" not in filtered and "晚间禁提暗号" not in filtered
                  and "1. 已按遗忘规则隐藏" in filtered and "2. [新增] 第二条" in filtered, filtered)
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

        # 卡片盒双向 related 与 /digest 花园修剪 + weekly_digest
        forget_policy.invalidate_cache()
        feat_cfg = {
            "admin": {"user_id": "10001"},
            "llm": {"api": "https://example.invalid/v1/chat/completions", "model": "mock"},
            "extensions": {"enabled": ["core_memory", "md_memory"]},
        }
        feat_replies: list[str] = []

        async def _fake_feat_summary(messages, max_tokens=None, **kw):
            return feat_replies.pop(0) if feat_replies else '{"candidates":[]}'

        rt_f = rt_mod.Runtime(feat_cfg, gateway=SimpleNamespace(complete=_p1_complete, stream=_p1_complete, summarize=_fake_feat_summary))
        await rt_f.init_db()
        try:
            f_sess = "private:10001"
            cm_port = rt_f.extensions.resolve("core_memory")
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
            wd_replies[:] = [json.dumps({"candidates": [
                {"kind": "add", "title": "暂时没回执", "content": "未知结果测试", "tags": []}
            ]}, ensure_ascii=False)]
            async def _unknown(text):
                raise TimeoutError
            _wd_pc.register("qq", _unknown)
            unknown = await _wd_digest.run_weekly_draft(
                rt_wd, md_mod2._Store(wd_dir), wd_dir, now=_dt2.datetime(2026, 12, 27, 21, 0),
                weekday=6, channel="qq", fallback_channel="feishu",
                core_port=rt_wd.extensions.resolve("core_memory"))
            check("周报回执不明不向另一通道重复发送",
                  unknown["status"] == "unknown" and len(wd_sent) == 1, unknown)
        finally:
            _wd_pc.unregister("feishu")
            _wd_pc.unregister("qq")
            await rt_wd.shutdown()

        await _run_stage123_checks(rt_mod, paths, audit, forget_policy, md_mod2)


async def _run_stage123_checks(rt_mod, paths, audit, forget_policy, md_mod2) -> None:
    from extensions.md_memory import shadow as shadow_mod

    forget_policy.invalidate_cache()
    s_cfg = {
        "admin": {"user_id": "10001"},
        "llm": {"api": "https://example.invalid/v1/chat/completions", "model": "mock"},
        "extensions": {
            "enabled": ["core_memory", "md_memory", "recall_ext"],
            "providers": {"memory": "md_memory"},
            "config": {
                "md_memory": {
                    "auto_recall": "shadow",
                    "shadow_llm": True,
                    "mention_cooldown_hours": 48,
                    "topic_index": True,
                    "idle_digest": {"enabled": True, "idle_minutes": 10, "min_messages": 2, "days": 3},
                }
            },
        },
    }
    s_replies: list[str] = []

    async def _fake_sum(messages, max_tokens=None, **kw):
        return s_replies.pop(0) if s_replies else '{"candidates":[]}'

    rt_s = rt_mod.Runtime(s_cfg, gateway=SimpleNamespace(complete=_p1_complete, stream=_p1_complete, summarize=_fake_sum))
    await rt_s.init_db()
    try:
        sess = "private:10001"
        m_dir = paths.DATA / "extensions" / "md_memory"
        for old_f in list((m_dir / "notes").glob("*.md")) if (m_dir / "notes").exists() else []:
            old_f.unlink()
        (m_dir / "recall_shadow.jsonl").unlink(missing_ok=True)
        (m_dir / "idle_digest_state.json").unlink(missing_ok=True)
        (m_dir / "digest_pending.json").unlink(missing_ok=True)
        store = md_mod2._Store(m_dir)

        check("md_memory 扩展仍保持 3 个工具", len(rt_s.extensions.loaded()["md_memory"].tools) == 3)

        # 1) 元数据往返：kind / status / sensitive / confidence + mark_resolved + MarkdownPort.recall
        m_on = store.save("设计面试准备", "周五参加设计面试", kind="ongoing", confidence=0.85)
        store.save("倾诉沟通习惯", "难过时希望先被倾听不要说教", kind="habit")
        store.save("家庭矛盾记录", "曾因换工作与家里发生争执", kind="sensitive")
        s_on = store.search("设计面试")
        check("元数据写入与检索透传 kind/status/confidence/sensitive",
              s_on and s_on[0]["kind"] == "ongoing" and s_on[0]["status"] == "active"
              and abs(s_on[0]["confidence"] - 0.85) < 1e-6
              and store.search("家庭矛盾")[0]["sensitive"] is True,
              str(s_on))
        port = rt_s._memory_port()
        recalled_sens = await port.recall("家庭矛盾", ("fact",), 5)
        check("MarkdownPort.recall 透传 payload.sensitive",
              bool(recalled_sens) and recalled_sens[0].payload.get("sensitive") is True,
              str(recalled_sens))

        # 2) topic_index 注入活跃非敏感主题，隐藏敏感条
        stable, _ = await rt_s.extensions.context({"owner": True, "session": sess, "user_text": "你好"})
        check("topic_index 仅暴露非敏感主题并提示按需查阅",
              "设计面试准备（进行中）" in stable and "家庭矛盾记录" not in stable and "recall" in stable,
              stable)

        # 3) auto_recall: "shadow" 零注入 + 双写规则与 LLM 对比 + /mdmem shadow + /forget 脱敏
        s_replies[:] = ['{"action":"silent","ref":""}']
        _, dynamic = await rt_s.extensions.context({"owner": True, "session": sess, "user_text": "我那场设计面试是哪天"})
        # 等待 spawn_background 完成影子 LLM 对比
        for _ in range(30):
            if (m_dir / "recall_shadow.jsonl").exists():
                break
            await asyncio.sleep(0.05)
        shadow_out = await rt_s.extensions.dispatch_text("/mdmem shadow", session=sess, is_owner=True)
        check("shadow 模式零注入并记录规则与语用裁判分歧",
              "设计面试" not in dynamic
              and "零注入聊天" in (shadow_out or "")
              and "mention=1" in (shadow_out or "")
              and "分歧 1/1" in (shadow_out or ""),
              f"dyn={dynamic!r}\nshadow={shadow_out}")
        for expected, invalid in enumerate(("", "{}", '{"action":"mention","ref":"missing"}'), 2):
            s_replies[:] = [invalid]
            await rt_s.extensions.context({"owner": True, "session": sess, "user_text": "设计面试是哪天"})
            for _ in range(50):
                if len((m_dir / "recall_shadow.jsonl").read_text(encoding="utf8").splitlines()) >= expected:
                    break
                await asyncio.sleep(0.02)
        report_text = shadow_mod.summarize_shadow(m_dir, store=store)
        check("裁判空响应与非法结果不伪装成分歧率中的一致样本",
              "分歧 1/1" in report_text and "empty=1" in report_text and "invalid=2" in report_text
              and "query_preview" not in (m_dir / "recall_shadow.jsonl").read_text(encoding="utf8"), report_text)
        # 冷却期 Tracker 写入/读取/过期
        cd = shadow_mod.CooldownTracker(m_dir, ttl_hours=48)
        cd.touch(m_on["id"], now_ts=1000.0)
        check("CooldownTracker 冷却期生效并按时过期",
              m_on["id"] in cd.active_refs(now_ts=2000.0)
              and m_on["id"] not in cd.active_refs(now_ts=1000.0 + 49 * 3600))
        # /forget mute 脱敏 shadow 日志
        await forget_policy.suppress(rt_s, "设计面试")
        shadow_mod.redact_shadow(m_dir)
        shadow_after = await rt_s.extensions.dispatch_text("/mdmem shadow", session=sess, is_owner=True)
        check("forgotten 后清理 recall_shadow.jsonl 中的禁提样本",
              "暂无记忆影子评估记录" in (shadow_after or ""), str(shadow_after))
        forget_policy.invalidate_cache()
        # 重置内存中已写入的忘却规则，使用独立测试关键词继续验证
        await forget_policy.suppress(rt_s, "无关占位禁提词")
        # 注意上面 suppress 的"设计面试"仍持久化在 forgotton 表中，改用新标题测试 resolve 与 recall_ext
        m_proj = store.save("装修跟进", "正在推进客厅灯光装修", kind="ongoing")
        await rt_s.persist_inbound(sess, "客厅灯光装修全部搞定了")
        await rt_s.record_delivery(sess, "太好了，这阵子辛苦了。")
        audit.AUDIT_LOG.unlink(missing_ok=True)
        s_replies[:] = [json.dumps({"candidates": [
            {"kind": "resolve", "target_id": m_proj["id"], "reason": "客厅灯光已完工"},
            {"kind": "add", "title": "周末咖啡习惯", "content": "周末早上喜欢喝无糖拿铁", "memory_kind": "preference"},
        ]}, ensure_ascii=False)]
        d_gen = await rt_s.extensions.dispatch_text("/digest 7", session=sess, is_owner=True)
        d_keep = await rt_s.extensions.dispatch_text("/digest keep all", session=sess, is_owner=True)
        proj_hits = store.search("客厅灯光")
        aud_acts = {r.get("action") for r in audit.recent(10)}
        check("/digest resolve 完结降权并保留可检索、写入 memory_kind 与审计",
              "[完结]" in (d_gen or "") and "（长期偏好）" in (d_gen or "")
              and "已标记完结" in (d_keep or "")
              and proj_hits and proj_hits[0]["status"] == "resolved"
              and store.search("无糖拿铁")[0]["kind"] == "preference"
              and {"digest_resolve", "digest_keep"} <= aud_acts,
              f"gen={d_gen}\nkeep={d_keep}\nhits={proj_hits}\naud={aud_acts}")

        # 4) recall_ext 克制标签（sensitive / resolved / habit）
        from app_core.runtime import ExtensionTools
        et = ExtensionTools(rt_s.extensions)
        r_sens = await et.execute(rt_s, "recall", {"query": "家庭矛盾"})
        r_res = await et.execute(rt_s, "recall", {"query": "客厅灯光"})
        r_hab = await et.execute(rt_s, "recall", {"query": "倾诉沟通习惯"})
        check("recall_ext 为敏感/已完结/习惯笔记附加克制前缀",
              "敏感·除非对方主动细问否则勿展开" in r_sens
              and "已完结·背景参考" in r_res
              and "相处习惯·隐式顺从勿复述" in r_hab,
              f"sens={r_sens}\nres={r_res}\nhab={r_hab}")

        # 5) IdleStager：不写正式笔记、 respecter min_messages/pending/idle、NOOP 不重复触发
        stager = shadow_mod.IdleStager(m_dir, idle_minutes=10, min_messages=2, days=3)
        notes_before = len(list((m_dir / "notes").glob("*.md")))
        stager._last_turn_ts[sess] = 1000.0
        r_idle = await stager.maybe_stage(rt_s, store, sess, now_ts=1200.0)
        check("IdleStager 未满空闲时长跳过", r_idle["status"] == "skip_idle", str(r_idle))
        await rt_s.persist_inbound(sess, "今天中午吃了碗热汤面")
        await rt_s.record_delivery(sess, "听起来很暖胃。")
        before = stager._load_state()
        for broken in ("", '{"candidates":[', '{}', '{"candidates":[{}]}', '{"candidates":[]} trailing'):
            s_replies[:] = [broken]
            failed = await stager.maybe_stage(rt_s, store, sess, now_ts=2000.0)
            check("空闲摘要损坏保留水位 " + repr(broken),
                  failed["status"] == "error" and stager._load_state() == before, str(failed))
        s_replies[:] = ['{"candidates":[]}']
        r_noop = await stager.maybe_stage(rt_s, store, sess, now_ts=2000.0)
        r_few = await stager.maybe_stage(rt_s, store, sess, now_ts=2500.0)
        check("IdleStager NOOP 推进水位且无新消息不重复触发",
              r_noop["status"] == "noop" and r_few["status"] == "skip_few",
              f"noop={r_noop} few={r_few}")
        await rt_s.persist_inbound(sess, "以后聊工作压力想先安静吐槽")
        await rt_s.record_delivery(sess, "嗯，我先听着。")
        s_replies[:] = [json.dumps({"candidates": [
            {"kind": "add", "title": "工作压力沟通", "content": "聊工作压力时先倾听", "memory_kind": "habit"},
        ]}, ensure_ascii=False)]
        r_staged = await stager.maybe_stage(rt_s, store, sess, now_ts=3000.0)
        r_pend = await stager.maybe_stage(rt_s, store, sess, now_ts=3500.0)
        check("IdleStager 仅写入待确认草稿不落正式笔记，且已有草稿时跳过",
              r_staged["status"] == "staged" and r_pend["status"] == "skip_pending"
              and (m_dir / "digest_pending.json").exists()
              and len(list((m_dir / "notes").glob("*.md"))) == notes_before,
              f"staged={r_staged} pend={r_pend}")

        # 6) 链路断点回归验证：confidence=0.0、sensitive="false"、resolved 排序、remember 对称、
        #    habit->style 同步、同批冲突拦截、after_id 防僵尸复活、preserve_pending、
        #    长消息 raw/间接触发 mute 清理 shadow 与冷却、延迟冷却与 YAML null 容错
        await _run_chain_hardening_checks(rt_s, m_dir, store, sess, paths, audit, forget_policy, md_mod2, s_replies)
    finally:
        await rt_s.shutdown()


async def _run_chain_hardening_checks(rt_s, m_dir, store, sess, paths, audit, forget_policy, md_mod2, s_replies) -> None:
    from extensions.md_memory import digest as digest_mod, digest_rules, shadow as shadow_mod
    from extensions.md_memory.idle_stager import IdleStager
    from app_core.storage.memory_port import MemoryItem
    from app_core.runtime import ACTIVE_INBOUND_ID

    # a) confidence=0.0 与 sensitive="false" 字符串规范化
    m_zero = store.save("零置信测试", "不确定是否要去成都开会", confidence=0.0, sensitive="false")
    h_zero = store.search("成都开会")
    check("confidence=0.0 不被洗白且 sensitive='false' 不误判为 True",
          h_zero and h_zero[0]["confidence"] == 0.0 and h_zero[0]["sensitive"] is False,
          str(h_zero))

    # b) search 与 topic_index 中 active 排在 resolved 前面
    m_res_top = store.save("旧搬家事务", "旧搬家事务记录 alpha", kind="ongoing", status="resolved")
    m_act_top = store.save("新搬家事务", "新搬家事务记录 alpha", kind="ongoing", status="active")
    ordered = store.search("搬家事务", limit=1)
    t_idx = shadow_mod.render_topic_index(store, limit=12)
    check("store.search 与 topic_index 优先展示 active 而非 resolved",
          ordered and ordered[0]["id"] == m_act_top["id"]
          and t_idx.find("新搬家事务") < t_idx.find("旧搬家事务"),
          f"ordered={ordered}\nidx={t_idx}")

    # c) MarkdownPort.remember 对称透传元数据
    port = rt_s._memory_port()
    rem_id = await port.remember(MemoryItem(
        "fact", "偏爱清晨手冲乌龙", confidence=0.6,
        payload={"title": "茶饮偏好", "kind": "preference", "status": "active", "sensitive": "false"},
    ))
    rem_hit = [x for x in store.search("手冲乌龙", limit=5) if x["id"] == rem_id]
    check("MarkdownPort.remember 对称保存元数据",
          rem_hit and rem_hit[0]["kind"] == "preference" and rem_hit[0]["confidence"] == 0.6
          and rem_hit[0]["sensitive"] is False,
          str(rem_hit))

    # d) digest_rules 拦截同批 prune X + add(supersedes=X) 冲突 & "sensitive": "false"
    norm = digest_rules.normalize_candidates(
        [
            {"kind": "prune", "target_id": m_zero["id"], "reason": "取消"},
            {"kind": "add", "title": "取代冲突", "content": "新的成都安排", "supersedes": m_zero["id"]},
            {"kind": "add", "title": "正常笔记", "content": "普通生活记录内容", "sensitive": "false", "confidence": 0.0},
        ],
        active_by_id={m_zero["id"]: store.get_items([m_zero["id"]])[0]},
        existing_items=[], cur_threads="", store=store, core_port=None, source_ids=set(),
    )
    check("digest_rules 拦截同批 prune+supersedes 冲突并规范化 sensitive/confidence",
          len(norm) == 2 and norm[0]["kind"] == "prune"
          and norm[1]["title"] == "正常笔记" and not norm[1].get("sensitive") and norm[1].get("confidence") == 0.0,
          str(norm))

    # e) /digest drop 推进水位，防止已丢弃草稿在 IdleStager 里僵尸复活 + habit 同步 core_memory/style.md
    (m_dir / "digest_pending.json").unlink(missing_ok=True)
    cm_port = rt_s.extensions.resolve("core_memory")
    await rt_s.extensions.dispatch_text("/coremem clear style", session=sess, is_owner=True)
    await rt_s.persist_inbound(sess, "我以后难过时希望你先陪着听我说")
    await rt_s.record_delivery(sess, "好，我记住啦。")
    s_replies[:] = [json.dumps({"candidates": [
        {"kind": "add", "title": "难过倾听习惯", "content": "难过时先陪着听我说，不要急着讲道理", "memory_kind": "habit"},
    ]}, ensure_ascii=False)]
    await digest_mod.generate(rt_s, store, m_dir, sess, days=7, core_port=cm_port)
    audit.AUDIT_LOG.unlink(missing_ok=True)
    k_habit = await asyncio.to_thread(digest_mod.keep, store, m_dir, "all", session=sess, core_port=cm_port)
    style_now = cm_port.read("style")
    aud_h = {r.get("action") for r in audit.recent(10)}
    check("/digest keep habit 同步写入 core_memory/style.md 并记审计",
          "已同步至常驻 style" in k_habit and "不要急着讲道理" in style_now and "digest_style" in aud_h,
          f"k={k_habit}\nstyle={style_now}\naud={aud_h}")

    # 验证 drop 推进水位后 IdleStager 不会重新抓旧消息
    await rt_s.persist_inbound(sess, "昨天晚上看了场展览")
    await rt_s.record_delivery(sess, "感觉怎么样？")
    s_replies[:] = [json.dumps({"candidates": [
        {"kind": "add", "title": "看展随记", "content": "昨晚看了一场展览", "memory_kind": "milestone"},
    ]}, ensure_ascii=False)]
    await digest_mod.generate(rt_s, store, m_dir, sess, days=7, core_port=cm_port)
    digest_mod.drop(m_dir)
    stager2 = IdleStager(m_dir, idle_minutes=0, min_messages=2, days=3)
    res_after_drop = await stager2.maybe_stage(rt_s, store, sess, core_port=cm_port)
    check("digest drop 推进水位后 IdleStager 不再重提旧消息",
          res_after_drop["status"] == "skip_few", str(res_after_drop))

    # preserve_pending 不覆盖已有手动草稿
    s_replies[:] = [json.dumps({"candidates": [
        {"kind": "add", "title": "手动草稿", "content": "手动生成的待审项"},
    ]}, ensure_ascii=False)]
    await rt_s.persist_inbound(sess, "手动触发一句")
    await rt_s.record_delivery(sess, "好。")
    await digest_mod.generate(rt_s, store, m_dir, sess, days=7, core_port=cm_port)
    s_replies[:] = [json.dumps({"candidates": [
        {"kind": "add", "title": "后台草稿", "content": "不应覆盖手动草稿"},
    ]}, ensure_ascii=False)]
    pres_msg = await digest_mod.generate(rt_s, store, m_dir, sess, days=7, core_port=cm_port, preserve_pending=True)
    shown_pres = digest_mod.show(m_dir, sess)
    check("preserve_pending 保护现有草稿不被后台覆盖",
          "保留原草稿" in pres_msg and "手动草稿" in shown_pres and "后台草稿" not in shown_pres,
          f"msg={pres_msg}\nshow={shown_pres}")
    digest_mod.drop(m_dir)

    # f) shadow 日志：长消息 raw 遗忘 + 间接触发 mute 笔记词遗忘 + CooldownTracker.prune_suppressed
    (m_dir / "recall_shadow.jsonl").unlink(missing_ok=True)
    long_mid = await rt_s.persist_inbound(sess, "这是一段非常非常长的测试消息" * 6 + "尾部独有秘语")
    m_indirect = store.save("隐秘钢琴考级", "下周要参加隐秘钢琴考级", kind="ongoing")
    tok = ACTIVE_INBOUND_ID.set(long_mid)
    try:
        from types import SimpleNamespace as _NS
        fake_ctx = _NS(core=rt_s, data_dir=m_dir)
        from extensions.md_memory.policy import Decision
        await shadow_mod.evaluate_shadow(
            fake_ctx, "这是一段非常非常长的测试消息" * 6 + "尾部独有秘语",
            [], [MemoryItem("fact", "隐秘钢琴考级", ref=m_indirect["id"])],
            rule_decision=Decision("mention", "隐秘钢琴考级", m_indirect["id"]),
            store=store,
        )
    finally:
        ACTIVE_INBOUND_ID.reset(tok)
    cd2 = shadow_mod.CooldownTracker(m_dir, ttl_hours=48)
    cd2.touch(m_indirect["id"])
    await forget_policy.suppress(rt_s, "隐秘钢琴考级")
    shadow_mod.redact_shadow(m_dir, store=store)
    cd2.prune_suppressed(store=store)
    check("mute 笔记关键词可清理间接触发的 shadow 记录与冷却表",
          "暂无记忆影子评估记录" in shadow_mod.summarize_shadow(m_dir, store=store)
          and m_indirect["id"] not in cd2.active_refs(),
          f"shadow={shadow_mod.summarize_shadow(m_dir, store=store)} cd={cd2.active_refs()}")

    # 长消息 raw 遗忘（依赖 msg_id）
    long_mid2 = await rt_s.persist_inbound(sess, "长文本前缀" * 20 + "不可截断尾词")
    tok2 = ACTIVE_INBOUND_ID.set(long_mid2)
    try:
        await shadow_mod.evaluate_shadow(
            _NS(core=rt_s, data_dir=m_dir), "长文本前缀" * 20 + "不可截断尾词",
            [], [MemoryItem("fact", "普通备忘", ref=m_res_top["id"])],
            rule_decision=Decision("mention", "普通备忘", m_res_top["id"]),
            store=store,
        )
    finally:
        ACTIVE_INBOUND_ID.reset(tok2)
    await forget_policy.purge_raw(rt_s, long_mid2, session=sess)
    shadow_mod.redact_shadow(m_dir, store=store)
    check("长消息 /forget raw:<id> 按 msg_id 清理 shadow 日志",
          "暂无记忆影子评估记录" in shadow_mod.summarize_shadow(m_dir, store=store),
          shadow_mod.summarize_shadow(m_dir, store=store))

    # g) YAML null / 非法数值不撞崩 md_memory 加载
    null_cfg = {
        "admin": {"user_id": "10001"},
        "llm": {"api": "https://example.invalid/v1/chat/completions", "model": "mock"},
        "extensions": {
            "enabled": ["md_memory"],
            "config": {
                "md_memory": {
                    "mention_cooldown_hours": None,
                    "auto_extract_every": "bad",
                    "idle_digest": {"enabled": True, "idle_minutes": None, "min_messages": "oops", "days": None},
                }
            },
        },
    }
    rt_null = None
    from app_core import runtime as rt_mod2
    rt_null = rt_mod2.Runtime(null_cfg, gateway=SimpleNamespace(complete=_p1_complete, stream=_p1_complete))
    await rt_null.init_db()
    try:
        check("YAML null/非法数值配置不撞崩 md_memory 扩展",
              "md_memory" in rt_null.extensions.loaded() and "md_memory" not in rt_null.extensions.errors(),
              str(rt_null.extensions.errors()))
    finally:
        await rt_null.shutdown()

    # h) live 模式延迟冷却：空回复不落冷却，有回复才落冷却
    live_cfg = {
        "admin": {"user_id": "10001"},
        "llm": {"api": "https://example.invalid/v1/chat/completions", "model": "mock"},
        "extensions": {
            "enabled": ["md_memory"],
            "config": {"md_memory": {"auto_recall": "live", "mention_cooldown_hours": 48}},
        },
    }
    rt_live = rt_mod2.Runtime(live_cfg, gateway=SimpleNamespace(complete=_p1_complete, stream=_p1_complete))
    await rt_live.init_db()
    try:
        m_live = store.save("周末爬香山", "计划周末去香山看红叶", kind="ongoing")
        cd_live = shadow_mod.CooldownTracker(m_dir, ttl_hours=48)
        cd_live.path.unlink(missing_ok=True)
        _, dyn_live = await rt_live.extensions.context(
            {"owner": True, "session": sess, "user_text": "周末去香山看红叶怎么走", "rid": "r-fail"}
        )
        await rt_live.extensions.emit("after_turn", {"owner": True, "session": sess, "user_text": "周末去香山看红叶怎么走", "rid": "r-fail", "reply": ""})
        not_cooled = m_live["id"] not in cd_live.active_refs()
        await rt_live.extensions.context(
            {"owner": True, "session": sess, "user_text": "周末去香山看红叶怎么走", "rid": "r-ok"}
        )
        await rt_live.extensions.emit("after_turn", {"owner": True, "session": sess, "user_text": "周末去香山看红叶怎么走", "rid": "r-ok", "reply": "早点出门人少"})
        check("只生成或只提供记忆不冷却", m_live["id"] not in cd_live.active_refs())
        await rt_live.record_delivery(sess, "早点出门人少", reply_rid="r-ok")
        check("已送达但未提到记忆不冷却", m_live["id"] not in cd_live.active_refs())
        await rt_live.record_delivery(sess, "香山看红叶最好早点去。", reply_rid="r-ok")
        check("已送达未复述后立即清理待确认项，后续同名投递不冷却", m_live["id"] not in cd_live.active_refs())
        await rt_live.extensions.context(
            {"owner": True, "session": sess, "user_text": "周末去香山看红叶怎么走", "rid": "r-real"}
        )
        await rt_live.record_delivery(sess, "香山看红叶最好早点去。", reply_rid="unrelated")
        check("其他轮次的送达不冷却本轮", m_live["id"] not in cd_live.active_refs())
        await rt_live.record_delivery(sess, "香山看红叶最好早点去。", reply_rid="r-real")
        cooled = m_live["id"] in cd_live.active_refs()
        check("live 模式延迟冷却：空回复不冷却，同轮送达并提及才冷却",
              "香山" in dyn_live and not_cooled and cooled,
              f"dyn={dyn_live!r} not_cooled={not_cooled} cooled={cooled}")
    finally:
        await rt_live.shutdown()

def main() -> int:
    asyncio.run(run_checks())
    return report()


if __name__ == "__main__":
    raise SystemExit(main())
