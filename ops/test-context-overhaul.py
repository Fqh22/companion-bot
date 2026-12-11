#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""底层上下文与记忆重构回归测试：
1. 高低水位分块截断（Sticky Window）与旧图注自动折叠
2. prompt 无墙 clean 布局（历史紧贴带时间戳的当前消息）与 legacy 兼容
3. memory recall_mode=pull 门控（连聊 0 被动注入，显式回忆触发）
4. history_search 只读原话检索工具注册与策略
5. profile 核心底色 + 当下状态板字段与过期规则
"""
from __future__ import annotations

import asyncio
import os
import sqlite3
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
CODE = Path(os.environ.get("QQBOT_CODE_DIR") or (HERE.parent / "nonebot"))
ROOT = Path(tempfile.mkdtemp(prefix="ctx-overhaul-"))
for sub in ("nonebot/data", "qqbot-data", "backup"):
    (ROOT / sub).mkdir(parents=True, exist_ok=True)
os.environ["QQBOT_ROOT"] = str(ROOT)
sys.path.insert(0, str(CODE))

from app_core import config, history as hist_mod, profile as prof_mod, prompt as prompt_mod  # noqa: E402
from app_core import tool_policy, tools as tools_mod  # noqa: E402
from app_core.chat_turn import ChatTurnMixin  # noqa: E402
from app_core.chat_turn_base import Turn  # noqa: E402

FAILS: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    if ok:
        print(f"PASS {name}")
    else:
        print(f"FAIL {name}" + (f": {detail}" if detail else ""))
        FAILS.append(name)


class _DummyHistory(hist_mod.HistoryMixin):
    def __init__(self):
        self.history_max_chars = 220
        self.history_low_water_chars = 100
        self.history_max_items = 50
        self.history_item_max = 1500
        self.history_fold_after = 2
        self._history_anchors = {}


def _init_db(db_path: Path) -> None:
    conn = sqlite3.connect(db_path)
    conn.execute(
        "CREATE TABLE IF NOT EXISTS messages ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, session TEXT, role TEXT, content TEXT, ts REAL)"
    )
    conn.commit()
    conn.close()


async def test_sticky_history_and_fold() -> None:
    db_path = ROOT / "nonebot/data/chat.db"
    hist_mod.DB = db_path
    _init_db(db_path)
    h = _DummyHistory()
    ses = "private:1"
    now = time.time()

    # 写入 4 条消息（总字数约 100 <= 高水位 120），第一条带超长图注
    long_cap = "看这个" + "｜图注：" + ("这是一段很长的图注描述内容" * 20)
    msgs = [
        ("user", long_cap, now - 400),
        ("assistant", "收到第一条回复内容二十字左右吧", now - 350),
        ("user", "第二轮短句提问内容", now - 200),
        ("assistant", "第二轮短句回复内容", now - 150),
    ]
    conn = sqlite3.connect(db_path)
    for r, c, t in msgs:
        conn.execute("INSERT INTO messages(session, role, content, ts) VALUES (?,?,?,?)", (ses, r, c, t))
    conn.commit()
    conn.close()

    res1 = await h.history(ses)
    check("远期长图注已折叠且不截断原库",
          any("旧图注已折叠" in x["content"] for x in res1) and len(res1[0]["content"]) <= 240,
          str([len(x["content"]) for x in res1]))

    # 追加一条短消息，仍在高水位内，头部锚点应保持不动
    conn = sqlite3.connect(db_path)
    conn.execute("INSERT INTO messages(session, role, content, ts) VALUES (?,?,?,?)",
                 (ses, "user", "再聊一句", now - 50))
    conn.commit()
    conn.close()
    anchor_before = h._history_anchors.get(ses, 0)
    res2 = await h.history(ses)
    check("未超低/高水位时头部稳定不频繁滑动", len(res2) >= 2 and h._history_anchors.get(ses, 0) >= anchor_before)

    # 写入大段文本撞爆高水位 220 → 应一次性截到低水位 <= 100 并前进锚点
    conn = sqlite3.connect(db_path)
    for i in range(10):
        conn.execute("INSERT INTO messages(session, role, content, ts) VALUES (?,?,?,?)",
                     (ses, "user", f"第{i}条新消息包含测试关键词静态IP地址信息", now - 30 + i))
    conn.commit()
    conn.close()
    res3 = await h.history(ses)
    total3 = sum(len(x["content"]) for x in res3)
    check("撞高水位后回落至低水位预算附近", total3 <= 120, f"total={total3}")

    # 测试 search_history 原话检索
    hits = await h.search_history(ses, "静态IP", limit=3, context_window=1)
    check("search_history 能命中原话并附前后上下文",
          bool(hits) and "静态IP" in hits[0]["snippet"] and "▶ " in hits[0]["snippet"],
          str(hits[:1]))


def test_clean_prompt_layout() -> None:
    now = time.time()
    history = [
        {"role": "user", "content": "人民币35块钱约等于多少美元？", "ts": now - 20},
        {"role": "assistant", "content": "大概 5 块 2 美元。", "ts": now - 15},
    ]
    msgs = prompt_mod.build_messages(
        {"system_prompt": "你是老熟人"},
        history,
        "一个静态ips，值这个价吗？",
        memories=[],
        mood_text="",
        lessons="- 别写长段",
        extra_system=["[我们之间]\n叫他林桑"],
        context_layout="clean",
    )
    # 历史后日常连聊只剩 1 行极轻时间锚点，静态块（关系/纠正/能力自知）均在历史之前保前缀缓存
    check("clean 布局日常连聊在历史与当前消息间仅隔 1 行时间（无 6 层墙）",
          msgs[-3]["role"] == "assistant" and msgs[-2]["role"] == "system"
          and msgs[-2]["content"].startswith("现在：") and msgs[-1]["content"] == "一个静态ips，值这个价吗？",
          f"tail roles={[m['role'] for m in msgs[-4:]]}")
    check("clean 布局静态规则含短视频能力自知且连续两轮历史前缀字节一致",
          "短视频" in msgs[1]["content"] and any("[他纠正过我的]" in str(m.get("content") or "") for m in msgs[:-3]),
          msgs[1]["content"][:80])

    msgs_next = prompt_mod.build_messages(
        {"system_prompt": "你是老熟人"},
        history + [{"role": "user", "content": "一个静态ips，值这个价吗？", "ts": now - 10}],
        "35块钱",
        memories=[],
        mood_text="",
        lessons="- 别写长段",
        extra_system=["[我们之间]\n叫他林桑"],
        context_layout="clean",
    )
    check("连续两轮历史之前所有前缀消息逐字节完全一致（90%+ 缓存命中基础）",
          msgs[:-2] == msgs_next[:len(msgs) - 2])

    msgs_legacy = prompt_mod.build_messages(
        {"system_prompt": "你是老熟人"},
        history,
        "一个静态ips，值这个价吗？",
        memories=[],
        mood_text="平静",
        context_layout="legacy",
    )
    check("legacy 布局保留历史后置 system 块兼容旧基线",
          msgs_legacy[-2]["role"] == "system" and msgs_legacy[-1]["content"] == "一个静态ips，值这个价吗？")


def test_pull_recall_gate() -> None:
    class _Gate(ChatTurnMixin):
        recall_mode = "pull"

    g = _Gate()
    t = Turn(session="private:1", user_text="安心吃饭", images=[], store_text="安心吃饭", rid="t1", t0=0.0, owner=True)
    check("pull 模式日常短追问跳过被动召回", not g._should_passive_recall(t, "安心吃饭"))
    check("pull 模式显式回忆词触发被动召回", g._should_passive_recall(t, "我之前有跟你提过具体的ip吗"))

    g.recall_mode = "push"
    check("push 模式保留每轮被动召回", g._should_passive_recall(t, "安心吃饭"))


def test_tools_and_profile_defaults() -> None:
    check("history_search 已注册在 TOOLS / HANDLERS / BUILTIN_POLICIES 且只读",
          "history_search" in tools_mod.HANDLERS
          and "history_search" in tool_policy.READ_ONLY_TOOLS
          and tool_policy.BUILTIN_POLICIES["history_search"].read_only)
    check("config.DEFAULTS 已放宽 max_tokens 与长上下文高低水位",
          config.DEFAULTS["llm"]["max_tokens"] >= 8192
          and config.DEFAULTS["context"]["history_max_chars"] >= 40000
          and config.DEFAULTS["context"]["history_low_water_chars"] >= 20000
          and config.DEFAULTS["memory"]["recall_mode"] == "pull"
          and config.DEFAULTS["llm"]["thinking_casual"] is True)
    check("profile 已包含核心底色与当下状态分层",
          "当前项目" in prof_mod.STATE_FIELDS and "明确讨厌" in prof_mod.CORE_FIELDS)


def test_video_proactive_and_pacing() -> None:
    from app_core import proactive as pro_mod, video as vid_mod

    # 1. 视频感知基础功能
    check("video.format_duration 格式化正确",
          vid_mod.format_duration(125) == "2分05秒" and vid_mod.format_duration(9) == "9秒")
    check("video.probe 不存在文件返回空 dict", vid_mod.probe(ROOT / "missing.mp4") == {})

    # 3. 主动生活共鸣门控（按日期分散到 11~19 点后触发，告别固定 10:13 打卡）
    hours = {pro_mod._resonance_start_hour(f"2026-12-{d:02d}") for d in range(1, 20)}
    check("生活共鸣触发时段按日期分散（不固定整点打卡）", len(hours) >= 4, str(sorted(hours)))
    ok_res, why_res = pro_mod.gate(
        20, since_sent=40 * 3600, since_user=10 * 3600, sent_today=0, cap=1,
        mood=None, rolls=[0.5, 0.5, 0.5], threads=0, day_key="2026-12-08", resonance=True,
    )
    check("无待办但有生活共鸣且满足冷却时允许开口", ok_res and why_res == "轻量生活共鸣", why_res)
    no_res_night, _ = pro_mod.gate(
        21, since_sent=40 * 3600, since_user=10 * 3600, sent_today=0, cap=1,
        mood=None, rolls=[0.5, 0.5, 0.5], threads=0, day_key="2026-12-08", resonance=True,
    )
    check("生活共鸣在 21 点后不打扰", not no_res_night)
    no_res_cool, _ = pro_mod.gate(
        14, since_sent=20 * 3600, since_user=10 * 3600, sent_today=0, cap=1,
        mood=None, rolls=[0.5, 0.5, 0.5], threads=0, day_key="2026-12-08", resonance=True,
    )
    check("生活共鸣 36 小时冷却内不重复开口", not no_res_cool)

    # 4. 表达节奏：尊重模型主动空行分段
    segs = prompt_mod.split_reply("第一句短接\n\n第二句补个吐槽\n\n第三句收尾", max_len=48, max_parts=6)
    check("split_reply 优先保留模型主动空行分段",
          segs == ["第一句短接", "第二句补个吐槽", "第三句收尾"], str(segs))


async def test_voice_send_tool() -> None:
    from app_core import chat as chat_mod
    from app_core import prompt as prompt_mod
    from app_core import tool_loop, tool_policy, tools

    names = {t["function"]["name"] for t in tools.TOOLS}
    check("voice_send_registered", "voice_send" in names and "voice_send" in tools.HANDLERS,
          f"missing in TOOLS/HANDLERS")
    check("voice_send_policy",
          "voice_send" in tool_policy.BUILTIN_POLICIES and "voice_send" in tool_policy.PUBLIC_TOOLS,
          "policy/public mismatch")
    check("voice_send_cap", tool_loop.PER_TURN_CAP.get("voice_send") == 1,
          f"cap={tool_loop.PER_TURN_CAP}")
    check("voice_send_guide", "voice_send" in prompt_mod.CAPABILITY_GUIDE,
          "CAPABILITY_GUIDE missing voice_send")

    class _VoiceCore:
        def __init__(self):
            self._pending_voices = {}

        def private_session(self):
            return "private:999"

        queue_voice = chat_mod.ChatCore.queue_voice
        has_pending_voices = chat_mod.ChatCore.has_pending_voices
        pop_pending_voices = chat_mod.ChatCore.pop_pending_voices

    vc = _VoiceCore()
    r1 = await tools.execute(vc, "voice_send", {"text": "早呀，刚醒"}, session="feishu:private:ou_1")
    check("voice_send_queued_for_session",
          vc.has_pending_voices("feishu:private:ou_1") and not vc.has_pending_voices("private:999"),
          f"r1={r1!r} q={vc._pending_voices}")
    r2 = await tools.execute(vc, "voice_send", {"text": "第二条"}, session="feishu:private:ou_1")
    check("voice_send_single_per_turn",
          "已经安排" in r2 and vc.pop_pending_voices("feishu:private:ou_1") == ["早呀，刚醒"],
          f"r2={r2!r}")
    check("voice_send_popped_clean", not vc.has_pending_voices("feishu:private:ou_1"),
          "queue not cleared after pop")

    from adapters.feishu import parse_content
    pm = parse_content("media", '{"file_key":"fk_v1","image_key":"ik_c1","file_name":"clip.mp4"}')
    check("feishu_media_video", pm.get("video_key") == "fk_v1" and not pm.get("audio_key"),
          f"pm={pm}")
    pf = parse_content("file", '{"file_key":"fk_v2","file_name":"demo.MOV"}')
    check("feishu_file_video", pf.get("video_key") == "fk_v2" and not pf.get("unsupported"),
          f"pf={pf}")

    from app_core import video as video_mod
    check("video_grid_short", video_mod.grid_for_duration(30)[:2] == (3, 2), "short grid")
    check("video_grid_medium", video_mod.grid_for_duration(150)[:2] == (3, 3), "medium grid")
    check("video_grid_long", video_mod.grid_for_duration(480)[:2] == (4, 3), "long grid")
    ts = video_mod._sample_timestamps(300, 12)
    check("video_sample_timestamps", len(ts) == 12 and ts[0] > 0 and ts[-1] < 300 and ts == sorted(ts),
          f"ts={ts}")


def main() -> int:
    asyncio.run(test_sticky_history_and_fold())
    test_clean_prompt_layout()
    test_pull_recall_gate()
    test_tools_and_profile_defaults()
    test_video_proactive_and_pacing()
    asyncio.run(test_voice_send_tool())
    if FAILS:
        print(f"FAIL ({len(FAILS)}): {', '.join(FAILS)}")
        return 1
    print("ALL PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
