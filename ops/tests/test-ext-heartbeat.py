#!/usr/bin/env python3
"""heartbeat_ext（引擎护栏、/heartbeat、countdown、feed_watch 与提示词无“主人”）离线验收。"""
from __future__ import annotations

import asyncio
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
    import datetime as _dt
    import logging as _logging
    import httpx as _httpx
    from app_core import config as cfg_mod, runtime as rt_mod
    from app_core.channel import proactive_channels as _pc
    from app_core.channel.delivery import Receipt as _Receipt
    from app_core.host import extensions
    from extensions.heartbeat_ext.base import RESERVED_SLOTS as _RES, registered_source_names as _rsn
    from extensions.heartbeat_ext.engine import HeartbeatEngine
    from extensions.heartbeat_ext.sources.countdown import CountdownSource
    from extensions.heartbeat_ext.sources.feed_watch import FeedWatchSource

    with _Sandbox("ext-hb-") as tmp:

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

                # 模型判断期间的暂停、聊天和遗忘优先于主动发送。
                e = hb_engine_mod.HeartbeatEngine(fake_hb_core, eng.ext_cfg, hb_dir / "race", extensions.log)
                now = _dt.datetime(2026, 12, 22, 17, 30)
                async def pause_in_judge(*a, **kw):
                    e.set_paused(True)
                    return "提醒"
                with _patch.object(fake_hb_core, "complete", pause_in_judge):
                    r = await e.tick(now=now)
                check("裁判期间暂停生效，旧轮次不覆盖暂停或吞掉信号",
                      r["reason"] == "paused" and e.store.load()["paused"]
                      and not e.store.load()["seen"] and len(sent_hb) == 1, r)
                e.set_paused(False)
                async def inbound_in_judge(*a, **kw):
                    history_rows.append({"role": "user", "ts": now.timestamp()})
                    return "提醒"
                with _patch.object(fake_hb_core, "complete", inbound_in_judge):
                    r = await e.tick(now=now)
                history_rows.clear()
                check("裁判期间开始聊天不插话", r["reason"] == "recent_chat" and len(sent_hb) == 1, r)
                with _patch.object(hb_engine_mod.inflight, "busy", return_value=True):
                    r = await e.tick(now=now)
                check("长语音正在投递不插话", r["reason"] == "recent_chat", r)
                with _patch.object(hb_engine_mod, "is_suppressed", side_effect=lambda text: "套餐" in text):
                    before = len(judge_calls)
                    r = await e.tick(now=now)
                check("禁提信号不进入裁判上下文", r["decision"] == "NO_SIGNAL" and len(judge_calls) == before, r)
                with _patch.object(hb_engine_mod, "is_suppressed", side_effect=lambda text: "喊你" in text):
                    r = await e.tick(now=now)
                check("生成的禁提内容不投递", r["reason"] == "suppressed" and len(sent_hb) == 1, r)
                with _patch.object(_pc, "send", side_effect=TimeoutError):
                    r = await e.tick(now=now)
                    again = await e.tick(now=now)
                check("投递结果不明保留配额、不写成功历史、不重发",
                      r["decision"] == "UNKNOWN" and again["reason"] == "daily_cap"
                      and len(recorded_hb) == 1, r)
                e.store.state_path.write_text("{bad-json", encoding="utf-8")
                r = await e.tick(now=now)
                check("状态损坏暂停且保留原文件", r["reason"] == "invalid_state"
                      and e.store.state_path.read_text(encoding="utf-8") == "{bad-json", r)
                e.set_paused(False)
                with _patch.object(fake_hb_core, "record_assistant", side_effect=OSError):
                    r = await e.tick(now=now)
                    again = await e.tick(now=now)
                check("手动恢复时留存损坏原件，已投递但历史写失败也不重复推送",
                      list(e.store.data_dir.glob("state.damaged-*.json")) and r["decision"] == "SENT"
                      and r["errors"] and again["reason"] == "daily_cap" and len(sent_hb) == 2, r)
                with _patch.object(fake_hb_core, "is_owner", return_value=False):
                    r = await e.tick(now=now)
                check("无可信身份时停用主动发送", r["reason"] == "no_owner", r)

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

        # countdown 与 feed_watch
        check("countdown 与 feed_watch 已从预留空位移入正式注册表",
              "countdown" in _rsn() and "feed_watch" in _rsn()
              and "countdown" not in _RES and "feed_watch" not in _RES and "chat_followup" in _RES,
              f"reg={_rsn()} res={sorted(_RES)}")

        now_cd = _dt.datetime(2026, 12, 25, 10, 0)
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
        with _patch("app_core.infra.public_http._resolve_global_ips", return_value=["fixture"]), \
                _patch.object(_httpx, "AsyncClient", lambda **kw: orig_async_client(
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
            fw_sigs, fw_errs = await fw_src.collect({}, now=_dt.datetime(2026, 12, 25, 10, 0, tzinfo=_dt.timezone.utc))
        check("feed_watch 抓取新鲜条目、过滤过期项并拒绝本机回环地址",
              len(fw_sigs) == 1 and "Fresh Post" in fw_sigs[0].title
              and any("BadLocal" in e for e in fw_errs),
              f"sigs={fw_sigs} errs={fw_errs}")

        # 传入本地 naive datetime 时须按本地时区换算 UTC，不直接贴 UTC 导致偏移
        local_naive = _dt.datetime(2026, 12, 25, 10, 0)
        expected_utc = local_naive.astimezone(_dt.timezone.utc)
        edge_pub = expected_utc - _dt.timedelta(hours=1)
        edge_rss = (
            "<?xml version='1.0' encoding='UTF-8'?><rss version='2.0'><channel><title>TZ</title>"
            f"<item><title>Edge Fresh</title><link>https://blog.example.com/edge</link>"
            f"<pubDate>{edge_pub.strftime('%a, %d %b %Y %H:%M:%S GMT')}</pubDate></item></channel></rss>"
        )
        with _patch("app_core.infra.public_http._resolve_global_ips", return_value=["fixture"]), \
                _patch.object(_httpx, "AsyncClient", lambda **kw: orig_async_client(
            transport=_httpx.MockTransport(lambda _req: _httpx.Response(200, text=edge_rss)),
            **{k: v for k, v in kw.items() if k != "transport"},
        )):
            tz_src = FeedWatchSource({"feeds": [{"name": "TZBlog", "url": "https://blog.example.com/tz.xml"}], "max_age_hours": 2}, {})
            tz_sigs, _ = await tz_src.collect({}, now=local_naive)
        check("feed_watch 传入 naive 本地时间按本机时区换算 UTC", len(tz_sigs) == 1 and "Edge Fresh" in tz_sigs[0].title, str(tz_sigs))

        # recall 与 heartbeat_ext 模型提示词不含“主人”
        rt_p1_cfg = {
            "admin": {"user_id": "10001"},
            "llm": {"api": "https://example.invalid/v1/chat/completions", "model": "mock"},
            "context": {"history_max_chars": 40000, "history_low_water_chars": 22000},
            "extensions": {"enabled": ["recall_ext", "heartbeat_ext"]},
        }
        rt_p1 = rt_mod.Runtime(rt_p1_cfg, gateway=SimpleNamespace(complete=_p1_complete, stream=_p1_complete, summarize=None))
        await rt_p1.init_db()
        try:
            p1_sess = "private:p1-test"
            rc_tool = rt_p1.extensions.get_tool("recall")
            rc_desc = (rc_tool.spec.get("function") or {}).get("description", "") if rc_tool else ""
            hb_eng = HeartbeatEngine(rt_p1, {}, tmp / "hb_p1", _logging.getLogger("test.hb"))
            hb_msgs = hb_eng._build_judge_messages(p1_sess, _dt.datetime.now(), [], set(), [])
            check("recall 与 heartbeat_ext 模型提示词不含“主人”",
                  bool(rc_desc) and "主人" not in rc_desc and "主人" not in hb_msgs[0]["content"],
                  f"rc={rc_desc!r} hb={hb_msgs[0]['content']!r}")
        finally:
            await rt_p1.shutdown()

def main() -> int:
    asyncio.run(run_checks())
    return report()


if __name__ == "__main__":
    raise SystemExit(main())
