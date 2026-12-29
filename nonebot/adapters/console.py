"""ConsoleChannel：把引擎接到终端，验证「脱离 QQ/飞书也能从零到一跑起来」。

它是 app_core.channel.runner.Channel 的参考实现：只做 IO 原语，
会话循环（typing / 流式 / 跟随配置时限 / 分段节奏）全在 app_core.channel.runner 里。
直接运行：python nonebot/adapters/console.py
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

_NB_DIR = Path(__file__).resolve().parents[1]
if str(_NB_DIR) not in sys.path:
    sys.path.insert(0, str(_NB_DIR))

from app_core.host.command_types import CommandContext, default_registry
from app_core.channel.delivery import Capability
from app_core.engine import Engine, InboundMessage, OutboundMessage
from app_core.channel.runner import TurnRunner


class ConsoleChannel:
    def __init__(self, out=None, caps: Capability | None = None) -> None:
        self.out = out or sys.stdout
        self.caps = caps or Capability(
            name="console", max_text_chars=2000, max_parts=4, supports_images=True)

    async def send_text(self, session: str, text: str) -> bool:
        self.out.write(text + "\n")
        self.out.flush()
        return True

    async def send_image(self, session: str, path: str) -> bool:
        self.out.write(f"[图片] {path}\n")
        self.out.flush()
        return True

    forms = {"text", "image"}

    async def send_part(self, session: str, part) -> bool:
        """协议入口：终端只认文字和图片，语音降级由 runner 做。"""
        if part.form == "text":
            return await self.send_text(session, part.content)
        if part.form == "image":
            return await self.send_image(session, part.content)
        return False

    async def typing(self, session: str, on: bool) -> None:
        return None

    async def send(self, out: OutboundMessage) -> None:
        """整包发送（测试和一次性调用用；run() 走 runner 的流式）。"""
        for chunk in out.chunks:
            await self.send_text("", chunk)
        for path in out.images:
            await self.send_image("", path)

    async def run(self, engine: Engine, session: str | None = None) -> None:
        core = getattr(engine, "core", None)
        if not session:
            priv = core.private_session() if (core is not None and hasattr(core, "private_session")) else ""
            session = priv or "private:console"
        is_owner = bool(core.is_owner(session)) if (core is not None and hasattr(core, "is_owner")) else True
        deadline = float(getattr(core, "reply_deadline", 90)) if core is not None else 90.0
        stall = float(getattr(core, "reply_stall_seconds", 30)) if core is not None else 30.0
        runner = TurnRunner(engine, self, caps=self.caps, deadline=deadline, stall_seconds=stall)
        registry = default_registry(core) if core is not None else None
        issues = core.config_issues() if (core is not None and hasattr(core, "config_issues")) else []
        if issues:
            for issue in issues:
                self.out.write(f"⚠️ {issue}\n")
        self.out.write(f"console 模式（session={session}）；/help 看命令，/quit 退出。\n")
        self.out.flush()
        while True:
            try:
                line = await asyncio.to_thread(input, "你: ")
            except (EOFError, KeyboardInterrupt):
                break
            text = (line or "").strip()
            if text in ("/quit", "/exit", "exit"):
                break
            if not text:
                continue
            if registry is not None and text.startswith("/"):
                out = await registry.dispatch(text, CommandContext(session=session, is_owner=is_owner))
                if out is not None:
                    self.out.write(out + "\n")
                    self.out.flush()
                    continue
                if is_owner and text[1:2].isascii() and text[1:2].isalpha() and len(text.split()[0]) <= 24:
                    self.out.write("没认出这个命令，发 /help 看看能用的。\n")
                    self.out.flush()
                    continue
            await runner.run(InboundMessage(session=session, text=text))


async def _cli_main() -> None:
    from companion_core.factory import create_application

    app = create_application()
    await app.start()
    try:
        await ConsoleChannel().run(app.engine)
    finally:
        await app.stop()


if __name__ == "__main__":
    try:
        asyncio.run(_cli_main())
    except KeyboardInterrupt:
        pass
