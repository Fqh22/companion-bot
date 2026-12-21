"""独立无 NoneBot 启动入口：以 nanobot-ai 作为多平台通道外设驱动 companion-bot。

用法：
  python nonebot/run_nanobot.py --list-channels
  python nonebot/run_nanobot.py
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import signal
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from adapters.nanobot import NanobotBridge


async def _serve() -> int:
    from app_core import config
    from companion_core.factory import create_application

    cfg = config.load()
    app = create_application()
    bridge = NanobotBridge(app, cfg)
    if not bridge.channels:
        logging.warning("nanobot_channels.channels 中没有启用的通道，将仅维持内核运行。")

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig_name in ("SIGINT", "SIGTERM"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                loop.add_signal_handler(sig, stop_event.set)
            except NotImplementedError:
                pass

    await bridge.start()
    logging.info("NanobotBridge 已启动，已挂载通道：%s", ", ".join(bridge.channels) or "（无）")
    try:
        await stop_event.wait()
    except (KeyboardInterrupt, asyncio.CancelledError):
        pass
    finally:
        await bridge.stop()
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="使用 nanobot 通道启动 companion-bot（无 NoneBot）")
    parser.add_argument(
        "--list-channels",
        action="store_true",
        help="列出当前环境可发现的 nanobot 通道并退出",
    )
    parser.add_argument(
        "--check-config",
        action="store_true",
        help="脱敏检查当前配置与通道依赖状态并退出",
    )
    args = parser.parse_args(argv)
    if args.list_channels:
        for name in NanobotBridge.available_channels():
            print(name)
        return 0
    if args.check_config:
        from app_core import config

        for line in NanobotBridge.diagnose_config(config.load()):
            print(line)
        return 0
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    try:
        return asyncio.run(_serve())
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
