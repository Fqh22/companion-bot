#!/usr/bin/env python3
"""适配器冒烟：FakeChannel 记录、ConsoleChannel 输出。"""
from __future__ import annotations

import asyncio
import io
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
OPS = HERE.parent
REPO_OR_DEPLOY = OPS.parent
CODE = REPO_OR_DEPLOY / "nonebot"
if not (CODE / "app_core").is_dir():
    CODE = REPO_OR_DEPLOY
sys.path.insert(0, str(CODE))
sys.path.insert(0, str(REPO_OR_DEPLOY))

from adapters.console import ConsoleChannel  # noqa: E402
from adapters.fake import FakeChannel  # noqa: E402
from app_core.engine import Engine, InboundMessage, OutboundMessage  # noqa: E402

from harness import check, report  # noqa: E402


class FakeCore:
    async def reply(self, session, text, images=None, on_sentence=None,
                    store_text=None, **kw):
        return ["收到", "第二句"], ["img.png"]


class FakeEngine:
    async def handle(self, msg, on_sentence=None, **kw):
        return OutboundMessage(chunks=["假回复"], images=[])


async def main():
    ch = FakeChannel()
    await ch.send(OutboundMessage(chunks=["a", "b"], images=["x.png"]))
    check("FakeChannel 记录一条", len(ch.sent) == 1)
    check("FakeChannel 内容完整", ch.sent[0].chunks == ["a", "b"]
          and ch.sent[0].images == ["x.png"])

    out = await Engine(FakeCore()).handle(InboundMessage(session="s", text="hi"))
    await ch.send(out)
    check("Engine -> Channel 文本", ch.sent[-1].chunks == ["收到", "第二句"])
    check("Engine -> Channel 图片", ch.sent[-1].images == ["img.png"])

    check("ConsoleChannel 有 console capability",
          ConsoleChannel(io.StringIO()).caps.name == "console")

    buf = io.StringIO()
    await ConsoleChannel(buf).send(OutboundMessage(chunks=["在"], images=["a.jpg"]))
    text = buf.getvalue()
    check("ConsoleChannel 打印文本", "在" in text, text)
    check("ConsoleChannel 打印图片", "[图片] a.jpg" in text, text)

    # 默认会话与主人判定跟随 core，且 config_issues 会在启动提示中展示
    class _MetaCore:
        reply_deadline = 90
        reply_stall_seconds = 30
        extensions = None
        def private_session(self):
            return "private:local-owner"
        def is_owner(self, sess):
            return sess == "private:local-owner"
        def config_issues(self):
            return ["未配置人格文件"]

    out_buf = io.StringIO()
    ch2 = ConsoleChannel(out_buf)
    fake_eng = FakeEngine()
    fake_eng.core = _MetaCore()
    old_stdin = sys.stdin
    sys.stdin = io.StringIO("")
    try:
        import adapters.console as _console_mod
        orig_reg = _console_mod.default_registry
        _console_mod.default_registry = lambda _c: None
        try:
            await ch2.run(fake_eng)
        finally:
            _console_mod.default_registry = orig_reg
    finally:
        sys.stdin = old_stdin
    banner = out_buf.getvalue()
    check("ConsoleChannel 默认会话跟随 core.private_session", "session=private:local-owner" in banner, banner)
    check("ConsoleChannel 启动打印 config_issues 提醒", "未配置人格文件" in banner, banner)


if __name__ == "__main__":
    asyncio.run(main())
    raise SystemExit(report())
