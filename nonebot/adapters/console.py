"""ConsoleChannel：把引擎接到终端，验证「脱离 QQ/飞书也能从零到一跑起来」。

它是 app_core.channel.runner.Channel 的参考实现：只做 IO 原语，
会话循环（typing / 流式 / 跟随配置时限 / 分段节奏）全在 app_core.channel.runner 里。
直接运行：python nonebot/adapters/console.py
"""
from __future__ import annotations

import argparse
import asyncio
import os
import sys
from pathlib import Path

_NB_DIR = Path(__file__).resolve().parents[1]
if str(_NB_DIR) not in sys.path:
    sys.path.insert(0, str(_NB_DIR))

# 路径常量在 import 时绑定。只有直接运行源码入口才默认使用仓库根。
if __name__ == "__main__" and not os.environ.get("QQBOT_ROOT"):
    os.environ["QQBOT_ROOT"] = str(_NB_DIR.parent)

from app_core.host.command_types import CommandContext, default_registry
from app_core.channel.delivery import Capability
from app_core.engine import Engine, InboundMessage, OutboundMessage
from app_core.channel.runner import TurnRunner


def _init_local() -> None:
    """只补缺失文件。重复执行不会重置配置、人格或对话。"""
    from app_core import paths

    paths.DATA.mkdir(parents=True, exist_ok=True)
    for source, target in (
        (_NB_DIR / "config.example.yaml", paths.NB / "config.yaml"),
        (_NB_DIR / "personas/persona.example.json", paths.DATA / "persona.json"),
        (_NB_DIR / "personas/stranger.json", paths.DATA / "persona-stranger.json"),
    ):
        content = source.read_bytes()
        try:
            with target.open("xb") as f:
                f.write(content)
        except FileExistsError:
            print(f"保留已有文件 {target}")
        else:
            print(f"已创建 {target}")
    print("请检查 config.yaml 的 admin.user_id、llm.api、protocol、model 和 key_ref，再启动终端。")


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
        hint = "/help 看命令" if is_owner else "访客模式，配置主人身份后可使用 /help"
        self.out.write(f"console 模式（session={session}）；{hint}，/quit 退出。\n")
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
            try:
                if registry is not None and text.startswith("/"):
                    out = await registry.dispatch(text, CommandContext(session=session, is_owner=is_owner))
                    if out is not None:
                        await self.send_text(session, out)
                        continue
                    if is_owner and text[1:2].isascii() and text[1:2].isalpha() and len(text.split()[0]) <= 24:
                        await self.send_text(session, "没认出这个命令，发 /help 看看能用的。")
                        continue
                check = getattr(getattr(core, "llm", None), "credential_issue", None)
                if check and (issue := check()):
                    await self.send_text(session, issue)
                    continue
                await runner.run(InboundMessage(session=session, text=text, platform="console"))
            except TimeoutError:
                await self.send_text(session, "这次等得有点久。可以继续聊，或用 /ping 检查配置。")
            except Exception:
                await self.send_text(session, "这一轮没完成。先用 /ping 看看配置，有外部操作请先核实结果。")


async def _cli_main() -> None:
    from app_core import config
    from companion_core.factory import create_application

    parser = argparse.ArgumentParser(description="在终端与 Companion Bot 对话")
    parser.add_argument("--init", action="store_true", help="创建缺失的配置和人格样例后退出")
    if parser.parse_args().init:
        _init_local()
        return
    print(f"配置文件 {config.CONFIG_PATH}")
    if not config.CONFIG_PATH.is_file():
        parser.error("找不到 config.yaml。先用 --init 创建本地文件，或检查 QQBOT_ROOT。")
    config.load()
    if config.load_error():
        parser.error("config.yaml 解析失败，请修正后重新启动。")
    try:
        app = create_application()
    except (ValueError, TypeError) as exc:
        parser.error(f"请检查 config.yaml 的模型路由、内核及数值配置（{type(exc).__name__}）。")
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
