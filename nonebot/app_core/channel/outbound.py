"""[orchestration] 语音 / 画图 / 朗读的公共编排：通道只提供发送回调。

为什么上移（2026-11-16）：QQ 与飞书两个插件各写了一遍 —— _speak_later 44/31 行、
_draw_later 33/30 行、_deliver_voice_reply 32/31 行、_read_aloud_requested 完全重复。
两版真正的差异只有两处：TTS 格式（silk / opus）和发送方法。接第三个通道不该再抄一遍。

契约：
- synth(seg) -> Path | None：合成一段音频（QQ 传 tts.synth，飞书传 tts.synth_opus）。
- send_voice(path) -> bool / send_image(path) -> bool / send_text(text)。
- record(text, kind)：写回历史的旁注（"这句话我也用语音说了一遍"）。
- 失败不抛：文字已经发出去了，语音/图是补充不是替代；失败要补一句并留痕。
"""
from __future__ import annotations

import asyncio
import inspect
import logging
from typing import Awaitable, Callable

from app_core.channel import pacing
from app_core.channel.delivery import DELIVERY_UNKNOWN, ConfirmedText, Receipt, is_delivered
from app_core.channel.message import Part
from app_core.storage import turn_journal

log = logging.getLogger("qqbot.outbound")

READ_ALOUD_KEYS = ("读一遍", "念一遍", "读一下", "念一下", "朗读", "照着读",
                   "照着念", "原样念", "一字不差")
READ_ALOUD_DIRECTIVE = ("【朗读模式】用户要求把下面这段文字原样念出来："
                        "逐字输出原文，不要改写、不要寒暄、不要加解释。\n\n")
DRAW_TRIGGERS = ("画一张", "画个", "画幅", "画一下", "帮我画", "给我画")

Synth = Callable[[str], Awaitable[object]]
Sender = Callable[[str], Awaitable[bool | Receipt]]
TextSender = Callable[[str], Awaitable[object]]
Recorder = Callable[[str, str], Awaitable[object]]
DeliveryRecorder = Callable[[str, tuple[tuple[str, str], ...]], Awaitable[object]]


def read_aloud_requested(text: str) -> bool:
    return any(k in (text or "") for k in READ_ALOUD_KEYS)


async def _safe_record(record: Recorder | None, text: str, kind: str) -> None:
    if record is None:
        return
    try:
        await record(text, kind)
    except Exception as e:  # noqa: BLE001
        log.debug("旁注写回失败：%s", e)


async def speak_later(*, text: str, synth: Synth, send_voice: Sender,
                      send_text: TextSender, record: Recorder | None = None,
                      tag: str = "") -> bool:
    """文字发完后补语音：按句切段逐段合成发送；失败补一句文字。

    与旧实现一致：只发语音、不重复文字；单段时 split_for_voice 原样返回，
    行为逐字节不变。
    """
    say = (text or "").strip()
    segments = pacing.split_for_voice(say)
    if not segments:
        return False
    ok = False
    unknown = False
    for seg in segments:
        try:
            audio = await synth(seg)
        except Exception:
            audio = None
        if not audio:
            break
        try:
            try:
                res = await send_voice(str(audio))
            except Exception:
                res = DELIVERY_UNKNOWN
            if res is DELIVERY_UNKNOWN:
                unknown = True
                break
            if not is_delivered(res):
                break
            ok = True
        finally:
            try:
                audio.unlink(missing_ok=True)  # type: ignore[attr-defined]
            except Exception:  # noqa: BLE001
                pass
    log.info("%s voice sent=%s unknown=%s %s 字 / %s 段", tag, ok, unknown, len(say), len(segments))
    if unknown:
        return ok
    if not ok:
        try:
            if is_delivered(await send_text("（语音没发出去，文字顶上）")):
                await _safe_record(record, "（语音没发出去，我补了一句文字）", "voice_fail")
        except Exception:
            pass
    else:
        await _safe_record(record, "（这句话我也用语音说了一遍）", "voice")
    return ok


async def draw_later(*, ask: str, generate, cleanup, send_image: Sender,
                     send_text: TextSender, record: Recorder | None = None,
                     tag: str = "") -> bool:
    """后台画图并发送；画不出来补一句，不打断主回复。"""
    try:
        path = await generate(ask)
        if not path:
            try:
                await send_text("这次没画出来，等下再试。")
            except Exception:  # noqa: BLE001
                pass
            await _safe_record(record, "（这次画图失败了，我跟他说明了）", "draw_fail")
            return False
        try:
            cleanup(path)
        except Exception:  # noqa: BLE001
            pass
        ok = await send_image(str(path))
        log.info("%s drawing sent=%s", tag, ok)
        if ok:
            await _safe_record(record, f"（我刚画了一张图发给他了：{ask[:40]}）", "draw")
        return ok
    except Exception as e:  # noqa: BLE001
        log.warning("%s 画图链路失败：%s: %s", tag, type(e).__name__, e)
        return False


async def deliver_voice_reply(*, buffered: list[str], synth: Synth, send_voice: Sender,
                              send_text: TextSender, record: Recorder | None = None,
                              mode: str = "voice", tag: str = "",
                              record_delivery: DeliveryRecorder | None = None,
                              on_delivery: Callable[[], None] | None = None) -> bool:
    """voice / voice_then_text 形态：先语音，按 mode 决定要不要再补文字。

    这些文本在通道层只是**缓冲**（没有投递），所以历史必须等这里真正发出
    语音或文字兜底后再写；两边都失败就一个字都不写。写的是实际说出口的
    正文，不是「我用语音说了一遍」这种旁注。
    """
    say = "".join(buffered).strip()
    if not say:
        return False
    references: list[tuple[str, str]] = []
    cursor = 0
    unknown = False
    try:
        accepts_seg = len(inspect.signature(send_voice).parameters) >= 2
    except (TypeError, ValueError):
        accepts_seg = False

    # 一旦某段合成或发送明确失败，余下各段依次改用文字，避免先收到第 3 段再补第 2 段。
    for seg in pacing.split_for_voice(say):
        pos = say.find(seg, cursor)
        if pos < 0:
            break
        try:
            audio = await synth(seg)
        except Exception as exc:
            log.warning("%s 合成不可用：%s", tag, type(exc).__name__)
            break
        if not audio:
            break
        try:
            result = await (send_voice(str(audio), seg) if accepts_seg else send_voice(str(audio)))
        except Exception:
            result = DELIVERY_UNKNOWN
        finally:
            try:
                audio.unlink(missing_ok=True)
            except (OSError, AttributeError):
                pass
        if not is_delivered(result):
            unknown = result is not False
            break
        cursor = pos + len(seg)
        if isinstance(result, Receipt) and result.reference:
            references.append((result.reference, seg))
        if on_delivery:
            on_delivery()

    spoken = say[:cursor]
    ok = not unknown
    if not unknown:
        repeat = mode == "voice_then_text" or not cursor
        fallback = list(buffered) if repeat else [say[cursor:].lstrip()]
        text_ok = []
        for part in fallback:
            if not part:
                continue
            try:
                receipt = await send_text(part)
            except Exception:
                receipt = DELIVERY_UNKNOWN
            if not is_delivered(receipt):
                ok = False
                break
            delivered = receipt.text if isinstance(receipt, Receipt) and receipt.text is not None else part
            text_ok.append(delivered)
            if isinstance(receipt, Receipt) and receipt.reference:
                references.append((receipt.reference, delivered))
            if on_delivery:
                on_delivery()
            if delivered != part:
                ok = False
                break
        text = "".join(text_ok).strip()
        if repeat:
            # 文字补发中断时，保留语音里已确认送达的较长前缀。
            spoken = max((spoken, text), key=len)
        elif text:
            spoken = say if ok else spoken + text
    ok = ok and bool(spoken)
    if spoken and record_delivery is not None:
        try:
            await record_delivery(spoken, tuple(references))
        except Exception as exc:
            log.warning("%s 语音投递入账失败：%s", tag, exc)
    elif spoken:
        await _safe_record(record, spoken, "voice")
    else:
        log.warning("%s 语音与文字兜底都没发出去，不写历史", tag)
    log.info("%s voice_reply mode=%s delivered_chars=%d ok=%s", tag, mode, len(spoken), ok)
    return ok


async def deliver_voice_turn(core, session: str, platform: str, channel,
                              timing, *, buffered: list[str], mode: str,
                              rewrite: bool, synthesize, speak, decision_voice: bool) -> None:
    if buffered and synthesize is not None:
        channel.defer_text = False
        await deliver_voice_reply(
            buffered=buffered,
            synth=lambda seg: synthesize(seg, mood={}, rewrite=rewrite),
            send_voice=lambda path, seg="": turn_journal.deliver(
                timing.rid, "voice", lambda: channel.send_part(session, Part("voice", path)), text=seg),
            send_text=lambda part: turn_journal.deliver(
                timing.rid, "text", lambda: channel.send_text(session, part), text=part),
            record_delivery=lambda part, refs: core.record_delivery(
                session, part, references=refs, turn_id=timing.rid),
            mode=mode, tag=f"[{platform}]",
            on_delivery=lambda: timing.mark("first_sent"))
    elif buffered:
        channel.defer_text = False
        for part in buffered:
            res = await turn_journal.deliver(
                timing.rid, "text", lambda p=part: channel.send_text(session, p), text=part)
            confirmed = ConfirmedText()
            if confirmed.add(part, res):
                timing.mark("first_sent")
                await core.record_delivery(
                    session, confirmed.parts[0],
                    references=tuple(confirmed.references), turn_id=timing.rid)
    elif decision_voice and channel.sent_text:
        spawn = getattr(core, "spawn_background", asyncio.create_task)
        spawn(speak("".join(channel.sent_text), rewrite=rewrite))
