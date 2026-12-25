"""End-to-end verification for NanobotBridge using real nanobot-ai Bus & BaseChannel."""
from __future__ import annotations

import asyncio
import os
import sqlite3
import sys
import tempfile
from contextlib import closing
from pathlib import Path
from typing import Any
from unittest.mock import patch

CODE = Path(os.getenv("QQBOT_CODE_DIR", Path(__file__).resolve().parents[1] / "nonebot"))
if str(CODE) not in sys.path:
    sys.path.insert(0, str(CODE))


async def _wait_until(pred, timeout: float = 5.0, step: float = 0.02) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not pred():
        if loop.time() >= deadline:
            raise AssertionError("timed out waiting for condition")
        await asyncio.sleep(step)


async def run_all(root: Path) -> None:
    os.environ["QQBOT_ROOT"] = str(root)
    os.environ["QQBOT_EXTENSIONS_DIR"] = str(CODE / "extensions")

    from nanobot.bus.delivery import ChannelNotReadyError
    from nanobot.bus.events import InboundMessage as NbInbound
    from nanobot.bus.events import OutboundMessage as NbOutbound
    from nanobot.bus.queue import MessageBus
    from nanobot.channels.base import BaseChannel
    from nanobot.channels.qq.streaming import UnconfirmedDeliveryError
    from nanobot.channels.registry import load_channel_plugin

    from adapters.nanobot import NanobotBridge, classify_send_error, split_quote_prefix
    from app_core import config, paths
    from app_core.delivery import DELIVERY_UNKNOWN
    from companion_core.factory import create_application

    # 1. 真实 nanobot 插件注册表发现与类加载
    available = NanobotBridge.available_channels()
    assert len(available) == 18, f"expected 18 channels, got {len(available)}: {available}"
    for required in ("napcat", "feishu", "telegram", "qq"):
        assert required in available, f"missing channel {required} in {available}"
        plugin = load_channel_plugin(required)
        assert plugin.name == required and plugin.runtime, plugin
    napcat_cls = load_channel_plugin("napcat").load_channel_class()
    assert issubclass(napcat_cls, BaseChannel), napcat_cls
    loaded_optional = []
    for opt in ("feishu", "telegram", "qq"):
        plugin = load_channel_plugin(opt)
        assert plugin.dependencies, f"expected optional SDK deps for {opt}"
        try:
            cls = plugin.load_channel_class()
            assert issubclass(cls, BaseChannel)
            loaded_optional.append(opt)
        except ModuleNotFoundError:
            pass
    print(f"PASS 1/7 plugin registry discovered {len(available)} channels; napcat loaded; optional SDK loaded={loaded_optional}")

    # 纯函数冒烟
    assert split_quote_prefix("[Reply to: 昨晚的计划]\n看下这张图") == ("看下这张图", "昨晚的计划")
    assert split_quote_prefix("[Reply to bot: 好的]\n继续") == ("继续", "好的")
    assert split_quote_prefix("[Reply to @alice: 嗨]\n在吗") == ("在吗", "嗨")
    assert split_quote_prefix("[重要] 今天开会") == ("[重要] 今天开会", None)
    assert classify_send_error(UnconfirmedDeliveryError("u")) is DELIVERY_UNKNOWN
    assert classify_send_error(TimeoutError("t")) is DELIVERY_UNKNOWN
    assert classify_send_error(ChannelNotReadyError("n")) is False

    class RecordingChannel(BaseChannel):
        def __init__(self, name: str, bus: MessageBus) -> None:
            self.name = name
            self.display_name = name
            super().__init__({"allow_from": ["*"]}, bus)
            self.sent: list[NbOutbound] = []
            self.behavior: Any = None
            self.started = False
            self.stopped = False

        async def start(self) -> None:
            self.started = True

        async def stop(self) -> None:
            self.stopped = True

        async def send(self, msg: NbOutbound) -> None:
            if self.behavior is not None:
                await self.behavior(msg, self.sent)
            self.sent.append(msg)

    paths.DATA.mkdir(parents=True, exist_ok=True)
    (paths.DATA / "persona.json").write_text('{"system_prompt":"owner-persona"}', encoding="utf8")
    (paths.DATA / "persona-stranger.json").write_text('{"system_prompt":"stranger-whale"}', encoding="utf8")

    cfg = config.load()
    cfg["kernel"]["mode"] = "minimal"
    cfg["extensions"]["enabled"] = []
    cfg["admin"]["user_id"] = "42"
    cfg["llm"]["vision_model"] = "vision-nb-test"
    cfg["chat"]["text_settle_seconds"] = 1.5
    cfg["chat"]["media_settle_seconds"] = 0.25
    cfg["chat"]["media_only_settle_seconds"] = 0.35
    cfg["nanobot_channels"] = {
        "max_text_chars": 4000,
        "owner_identities": [
            {"platform": "feishu", "user_id": "ou_owner"},
            {"platform": "telegram", "user_id": "777001"},
        ],
    }

    with patch.object(config, "load", return_value=cfg):
        app = create_application()
        bus = MessageBus()
        feishu_ch = RecordingChannel("feishu", bus)
        tg_ch = RecordingChannel("telegram", bus)
        bridge = NanobotBridge(app, cfg, bus=bus, channels={"feishu": feishu_ch, "telegram": tg_ch})

        calls: list[dict[str, Any]] = []
        handler_override: Any = None

        async def fake_stream(messages, tools, on_text, **kw):
            calls.append({"messages": messages, "model": kw.get("model")})
            if handler_override is not None:
                return await handler_override(messages, on_text, **kw)
            text = "收到啦"
            await on_text(text)
            return {"content": text}

        async def fake_complete(messages, tools=None, **kw):
            calls.append({"messages": messages, "model": kw.get("model")})
            return {"content": "收到啦"}

        app.core.llm.stream = fake_stream
        app.core.llm.complete = fake_complete

        await bridge.start()
        try:
            await _wait_until(lambda: feishu_ch.started and tg_ch.started)

            # 2. 跨平台单主体同一时间线 & 缓存稳定前缀
            await bus.publish_inbound(NbInbound(
                channel="feishu", sender_id="ou_owner", chat_id="oc_owner",
                content="我在飞书说第一句", metadata={"message_id": "f1"},
            ))
            await _wait_until(lambda: len(feishu_ch.sent) == 1)
            await bus.publish_inbound(NbInbound(
                channel="telegram", sender_id="777001", chat_id="777001",
                content="我换到TG说第二句", metadata={"message_id": "t1"},
            ))
            await _wait_until(lambda: len(tg_ch.sent) == 1)
            assert len(calls) == 2
            assert calls[0]["messages"][0]["content"] == calls[1]["messages"][0]["content"]
            assert "owner-persona" in calls[0]["messages"][0]["content"]
            hist_blob = " ".join(
                str(m.get("content", "")) for m in calls[1]["messages"][1:-1]
            )
            assert "我在飞书说第一句" in hist_blob, hist_blob
            assert "收到啦" in hist_blob, hist_blob
            print("PASS 2/7 cross-platform unified owner timeline & byte-stable prefix")

            # 3. 连发聚包 + \n\n 多气泡真流式
            feishu_ch.sent.clear()
            calls_before = len(calls)

            async def multi_bubble(messages, on_text, **kw):
                await on_text("第一句先发\n\n")
                await asyncio.sleep(0.05)
                await on_text("第二句紧跟")
                return {"content": "第一句先发\n\n第二句紧跟"}

            handler_override = multi_bubble
            await bus.publish_inbound(NbInbound(
                channel="feishu", sender_id="ou_owner", chat_id="oc_owner",
                content="等我一下我还没说完", metadata={"message_id": "f2"},
            ))
            await asyncio.sleep(0.08)
            await bus.publish_inbound(NbInbound(
                channel="feishu", sender_id="ou_owner", chat_id="oc_owner",
                content="就是这个意思", metadata={"message_id": "f3"},
            ))
            await _wait_until(lambda: len(feishu_ch.sent) == 2, timeout=6.0)
            assert len(calls) == calls_before + 1, f"expected 1 merged LLM call, got {len(calls) - calls_before}"
            assert [m.content for m in feishu_ch.sent] == ["第一句先发", "第二句紧跟"]
            def _assistant_latest():
                with closing(sqlite3.connect(paths.CHAT_DB)) as db:
                    return [r[0] for r in db.execute(
                        "SELECT content FROM messages WHERE session='private:42' AND role='assistant' ORDER BY id DESC LIMIT 1"
                    ).fetchall()]
            await _wait_until(lambda: _assistant_latest() == ["第一句先发第二句紧跟"], timeout=3.0)
            print("PASS 3/7 burst batching & \\n\\n multi-bubble streaming")

            # 4. 发送中补发抢占 (supersede)
            tg_ch.sent.clear()
            first_entered = asyncio.Event()
            first_cancelled = asyncio.Event()
            attempt_no = 0

            async def supersede_llm(messages, on_text, **kw):
                nonlocal attempt_no
                attempt_no += 1
                if attempt_no == 1:
                    first_entered.set()
                    try:
                        await asyncio.sleep(5.0)
                    except asyncio.CancelledError:
                        first_cancelled.set()
                        raise
                    return {"content": "旧回复绝不该发出"}
                await on_text("只回新补充")
                return {"content": "只回新补充"}

            handler_override = supersede_llm
            await bus.publish_inbound(NbInbound(
                channel="telegram", sender_id="777001", chat_id="777001",
                content="第一条先问", metadata={"message_id": "t2"},
            ))
            await asyncio.wait_for(first_entered.wait(), timeout=3.0)
            await bus.publish_inbound(NbInbound(
                channel="telegram", sender_id="777001", chat_id="777001",
                content="再补一条关键条件", metadata={"message_id": "t3"},
            ))
            await asyncio.wait_for(first_cancelled.wait(), timeout=3.0)
            await _wait_until(lambda: len(tg_ch.sent) == 1, timeout=5.0)
            assert [m.content for m in tg_ch.sent] == ["只回新补充"]
            print("PASS 4/7 mid-flight text supplement superseded stale turn")

            # 5. 引用剥离 + 图片多模态路由
            img_path = root / "sample.png"
            img_path.write_bytes(b"\x89PNG\r\n\x1a\nfake")
            feishu_ch.sent.clear()
            handler_override = None
            await bus.publish_inbound(NbInbound(
                channel="feishu", sender_id="ou_owner", chat_id="oc_owner",
                content="[Reply to: 昨晚的计划]\n看下这张图",
                media=[str(img_path)],
                metadata={"message_id": "f4", "parent_id": "f1"},
            ))
            await _wait_until(lambda: len(feishu_ch.sent) == 1, timeout=5.0)
            last_call = calls[-1]
            assert last_call["model"] == "vision-nb-test", last_call["model"]
            assert sum(1 for m in last_call["messages"] if m["role"] == "system") == 1, last_call["messages"]
            user_content = last_call["messages"][-1]["content"]
            assert isinstance(user_content, list), user_content
            assert "引用前文：昨晚的计划" in user_content[0]["text"], user_content[0]
            assert "[Reply to:" not in user_content[0]["text"], user_content[0]
            assert user_content[0]["text"].endswith("\n\n看下这张图"), user_content[0]
            assert user_content[1]["image_url"]["url"].startswith("data:image/png;base64,")
            print("PASS 5/7 quote stripping & image vision_model routing")

            # 6. 三态回执：DELIVERY_UNKNOWN 防重发防污染 + ChannelNotReadyError 允许重试
            tg_ch.sent.clear()
            unknown_attempts = 0

            async def fail_unknown(msg, sent_list):
                nonlocal unknown_attempts
                if msg.content == "未知送达文本":
                    unknown_attempts += 1
                    raise UnconfirmedDeliveryError("socket dropped after send")

            async def unknown_llm(messages, on_text, **kw):
                await on_text("未知送达文本")
                return {"content": "未知送达文本"}

            tg_ch.behavior = fail_unknown
            handler_override = unknown_llm
            await bus.publish_inbound(NbInbound(
                channel="telegram", sender_id="777001", chat_id="777001",
                content="测试未知回执", metadata={"message_id": "t4"},
            ))
            await _wait_until(lambda: unknown_attempts == 1 and len(tg_ch.sent) >= 1, timeout=5.0)
            await asyncio.sleep(0.15)
            assert unknown_attempts == 1, f"DELIVERY_UNKNOWN must not retry, got {unknown_attempts}"
            with closing(sqlite3.connect(paths.CHAT_DB)) as db:
                bad = db.execute(
                    "SELECT count(*) FROM messages WHERE content LIKE '%未知送达文本%'"
                ).fetchone()[0]
            assert bad == 0, f"unconfirmed text leaked into chat.db ({bad})"

            tg_ch.sent.clear()
            ready_attempts = 0

            async def fail_then_ok(msg, sent_list):
                nonlocal ready_attempts
                if msg.content == "重试后成功":
                    ready_attempts += 1
                    if ready_attempts == 1:
                        raise ChannelNotReadyError("channel reconnecting")

            async def retry_llm(messages, on_text, **kw):
                await on_text("重试后成功")
                return {"content": "重试后成功"}

            tg_ch.behavior = fail_then_ok
            handler_override = retry_llm
            await bus.publish_inbound(NbInbound(
                channel="telegram", sender_id="777001", chat_id="777001",
                content="测试显式失败重试", metadata={"message_id": "t5"},
            ))
            await _wait_until(lambda: len(tg_ch.sent) == 1, timeout=5.0)
            assert ready_attempts == 2, f"expected 1 retry (2 attempts), got {ready_attempts}"
            assert tg_ch.sent[0].content == "重试后成功"
            def _retry_saved():
                with closing(sqlite3.connect(paths.CHAT_DB)) as db:
                    return db.execute(
                        "SELECT count(*) FROM messages WHERE role='assistant' AND content='重试后成功'"
                    ).fetchone()[0]
            await _wait_until(lambda: _retry_saved() == 1, timeout=3.0)
            tg_ch.behavior = None
            handler_override = None
            print("PASS 6/7 DELIVERY_UNKNOWN blocks retry/pollution; ChannelNotReadyError retries once")

            # 7. 陌生人隔离 + /forget 命令不入历史
            tg_ch.sent.clear()
            with closing(sqlite3.connect(paths.CHAT_DB)) as db:
                before_cnt = db.execute("SELECT count(*) FROM messages").fetchone()[0]
            await bus.publish_inbound(NbInbound(
                channel="telegram", sender_id="stranger_999", chat_id="stranger_999",
                content="你好呀陌生人", metadata={"message_id": "s1"},
            ))
            await _wait_until(lambda: len(tg_ch.sent) == 1, timeout=5.0)
            stranger_call = calls[-1]["messages"]
            assert "stranger-whale" in stranger_call[0]["content"]
            assert "owner-persona" not in stranger_call[0]["content"]
            assert "我在飞书说第一句" not in str(stranger_call)

            tg_ch.sent.clear()
            await bus.publish_inbound(NbInbound(
                channel="telegram", sender_id="777001", chat_id="777001",
                content="/forget mute:测试词", metadata={"message_id": "t6"},
            ))
            await _wait_until(lambda: len(tg_ch.sent) == 1, timeout=5.0)
            assert "已处理" in tg_ch.sent[0].content, tg_ch.sent[0].content
            with closing(sqlite3.connect(paths.CHAT_DB)) as db:
                forget_leaks = db.execute(
                    "SELECT count(*) FROM messages WHERE content LIKE '%/forget%'"
                ).fetchone()[0]
                after_cnt = db.execute("SELECT count(*) FROM messages").fetchone()[0]
            assert forget_leaks == 0, forget_leaks
            # 只有陌生人一问一答（+2），/forget 不写入历史
            assert after_cnt == before_cnt + 2, (before_cnt, after_cnt)
            print("PASS 7/7 stranger persona/history isolation & /forget excluded from history")
        finally:
            await bridge.stop()
            assert feishu_ch.stopped and tg_ch.stopped


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="nb-bridge-test-") as tmp:
        asyncio.run(run_all(Path(tmp)))
    print("ALL 7 NANOBOT BRIDGE E2E SCENARIOS PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
