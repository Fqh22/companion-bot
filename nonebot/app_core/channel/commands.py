"""[orchestration] 给每次命令独立收集附件，由发出该命令的通道投递。"""
from __future__ import annotations

from contextvars import ContextVar
from dataclasses import dataclass, field

from app_core.channel.delivery import DELIVERY_UNKNOWN, is_delivered
from app_core.channel.message import Part


@dataclass
class CommandMedia:
    images: list[str] = field(default_factory=list)
    voices: list[str] = field(default_factory=list)


current_media: ContextVar[CommandMedia | None] = ContextVar("command_media", default=None)


async def dispatch(core, text: str, *, session: str, channel, speak, user_id: str = "") -> str | None:
    media = CommandMedia()
    token = current_media.set(media)
    try:
        result = await core.extensions.dispatch_text(
            text, session=session, user_id=user_id, is_owner=core.is_owner(session))
    except Exception:
        return "命令未正常完成。涉及写入时，请先用 /audit 核实结果。"
    finally:
        current_media.reset(token)
    if result is None:
        return None
    for path in media.images:
        try:
            receipt = await channel.send_part(session, Part("image", path))
        except Exception:
            receipt = DELIVERY_UNKNOWN
        if not is_delivered(receipt):
            result += ("\n图片送达情况不明，请先核实。" if receipt is DELIVERY_UNKNOWN
                       else "\n图片没能发送成功。")
    for line in media.voices:
        try:
            await speak(line, rewrite=False)
        except Exception:
            result += "\n语音送达情况不明，请先核实。"
    return result
