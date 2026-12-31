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

def main() -> int:
    asyncio.run(run_checks())
    return report()


if __name__ == "__main__":
    raise SystemExit(main())
