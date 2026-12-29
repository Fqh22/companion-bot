"""feishu 插件：飞书长连接 → 内核（只和飞书主人私聊）。

长连接走 WebSocket 接收事件（无需公网 IP）；3 秒内 ack、后台跑一轮，
对话编排交给 app_core.channel.runner（跟随配置时限、分段与会话锁）。
身份只认 config.feishu.owner_open_id，会话共用 config.owner_session()（QQ/飞书同份记忆）。
语音走 opus（silk 仅在需要时转码）；入站语音下载后转 wav 走 ASR。
"""
from __future__ import annotations

import asyncio
import time
import json
import tempfile
import threading
from datetime import datetime
from functools import partial
from pathlib import Path

import lark_oapi as lark
from lark_oapi.api.im.v1 import (
    CreateFileRequest,
    CreateFileRequestBody,
    CreateImageRequest,
    CreateImageRequestBody,
    CreateMessageRequest,
    CreateMessageRequestBody,
    GetMessageResourceRequest,
)
from nonebot import get_driver, logger

from app_core import config, paths
from app_core.infra.files import parse, remember_pending
from app_core.channel.inbound_turns import InboundTurns
from app_core.channel.turn import Turn
from app_core.channel.delivery import BUFFERED, Capability, DeliveryResult, Receipt
from app_core.channel.seen import BoundedSeen
from app_core.channel.runner import request_supersede, run_private_turn, send_delivery, voice_reply_mode
from adapters.feishu import parse_content, to_inbound

# 和 QQ 共用宿主启动的同一个应用。
from companion_core import shared_application

_application = shared_application()
core = _application.core
engine = _application.engine
asr, tts = _application.channel_media()

driver = get_driver()

# 飞书文本消息上限远大于 QQ；这里给个保守值，超长由 CAP 截断
FEISHU_CAPS = Capability(name="feishu", max_text_chars=4000, max_parts=6,
                         supports_images=True)

_cfg = (config.load().get("feishu") or {})
ENABLED = bool(_cfg.get("enabled", False))
OWNER = str(_cfg.get("owner_open_id") or "").strip()
MAX_CHARS = int(_cfg.get("max_text_chars", 4000) or 4000)
# 语音回复形态（和 QQ 同一套配置）：旧行为 / 先语音再文字 / 只语音
_CHAT_CFG = (config.load().get("chat") or {})
VOICE_REPLY_MODE = voice_reply_mode(_CHAT_CFG)

_client: "lark.Client | None" = None
_loop: asyncio.AbstractEventLoop | None = None
# 有界去重：超过 500 条只淘汰最旧的，不再 clear() 连刚收到的 ID 一起清掉。
_seen = BoundedSeen(500)
_chat_of: dict[str, str] = {}
_SAVE = paths.DATA / "files"
# 主动消息要用 chat_id，但 `_chat_of` 以前只在内存里（重启就丢）。
# 落一份 open_id → chat_id，主人先跟 bot 说过话才能主动发。
_CHAT_MAP = paths.DATA / "feishu-chats.json"


def _load_chat_map() -> None:
    try:
        if _CHAT_MAP.exists():
            d = json.loads(_CHAT_MAP.read_text(encoding="utf-8"))
            if isinstance(d, dict):
                _chat_of.update({str(k): str(v) for k, v in d.items()})
    except Exception as e:  # noqa: BLE001
        logger.debug(f"[feishu] 会话映射读取失败：{e}")

def _save_chat_map() -> None:
    try:
        _CHAT_MAP.parent.mkdir(parents=True, exist_ok=True)
        tmp = _CHAT_MAP.with_suffix(".tmp")
        tmp.write_text(json.dumps(_chat_of, ensure_ascii=False, indent=1),
                       encoding="utf-8")
        tmp.replace(_CHAT_MAP)
    except Exception as e:  # noqa: BLE001
        logger.debug(f"[feishu] 会话映射保存失败：{e}")


async def _send_proactive(text: str):
    """主动给主人发一条飞书消息（#14）。没有会话映射就不硬猜 chat_id。

    成功要写回历史——和 QQ 的 `_send` 一样，否则下一轮它不知道自己主动说过话。
    """
    if not _client or not OWNER or not (text or "").strip():
        return False
    # 与入站共用同一个会话解析：QQ+飞书共用 private:<QQ> 时，主动消息必须
    # 写进那条会话，否则用户紧接着回复，模型读的历史里没有上一句。
    session = config.owner_session() or f"feishu:{OWNER}"
    chat_id = (_chat_of.get(session) or _chat_of.get(f"feishu:{OWNER}")
               or _chat_of.get(OWNER))
    if not chat_id:
        logger.warning("[feishu] 还没有会话映射，主动消息跳过（需主人先发一条消息）")
        return False
    ok = await asyncio.to_thread(
        _send_message, chat_id, "text", {"text": text})
    return Receipt("feishu", ok if isinstance(ok, str) else "") if ok else False


def _creds() -> tuple[str, str]:
    """从 keys.json 的 feishu 字段读 app_id/app_secret（不进仓库）。"""
    from app_core.kernel import keys

    feishu = keys.section("feishu")
    return (str(feishu.get("app_id") or "").strip(),
            str(feishu.get("app_secret") or "").strip())


def _new_client(app_id: str, app_secret: str) -> lark.Client:
    return lark.Client.builder().app_id(app_id).app_secret(app_secret).build()


def _send_message(chat_id: str, msg_type: str, content: dict) -> bool | str:
    body = (CreateMessageRequestBody.builder()
            .receive_id(chat_id)
            .msg_type(msg_type)
            .content(json.dumps(content, ensure_ascii=False))
            .build())
    req = (CreateMessageRequest.builder()
           .receive_id_type("chat_id")
           .request_body(body)
           .build())
    resp = _client.im.v1.message.create(req)
    if getattr(resp, "code", 0) != 0:
        logger.warning(f"[feishu] 发送失败 type={msg_type} code={getattr(resp, 'code', '?')} "
                       f"msg={getattr(resp, 'msg', '?')}")
        return False
    return str(getattr(getattr(resp, "data", None), "message_id", "") or "") or True


def _upload_image(path: Path) -> str:
    with path.open("rb") as f:
        body = (CreateImageRequestBody.builder()
                .image_type("message")
                .image(f)
                .build())
        req = CreateImageRequest.builder().request_body(body).build()
        resp = _client.im.v1.image.create(req)
    if getattr(resp, "code", 0) != 0 or not getattr(resp, "data", None):
        logger.warning(f"[feishu] 图片上传失败 code={getattr(resp, 'code', '?')} "
                       f"msg={getattr(resp, 'msg', '?')}")
        return ""
    return str(resp.data.image_key or "")


def _upload_file(path: Path, file_type: str, name: str, duration: int = 0) -> str:
    with path.open("rb") as f:
        b = (CreateFileRequestBody.builder()
             .file_type(file_type)
             .file_name(name)
             .duration(int(duration))
             .file(f)
             .build())
        req = CreateFileRequest.builder().request_body(b).build()
        resp = _client.im.v1.file.create(req)
    if getattr(resp, "code", 0) != 0 or not getattr(resp, "data", None):
        logger.warning(f"[feishu] 文件上传失败 type={file_type} "
                       f"code={getattr(resp, 'code', '?')} msg={getattr(resp, 'msg', '?')}")
        return ""
    return str(resp.data.file_key or "")


def _download_resource(message_id: str, file_key: str, kind: str) -> bytes:
    req = (GetMessageResourceRequest.builder()
           .message_id(message_id)
           .file_key(file_key)
           .type(kind)
           .build())
    resp = _client.im.v1.message_resource.get(req)
    data = getattr(resp, "file", None)
    if hasattr(data, "read"):
        data = data.read()
    return bytes(data or b"")


def _save_image(message_id: str, image_key: str) -> Path | None:
    data = _download_resource(message_id, image_key, "image")
    if not data:
        return None
    ext = ".jpg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        ext = ".png"
    elif data[:4] == b"GIF8":
        ext = ".gif"
    elif data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        ext = ".webp"
    _SAVE.mkdir(parents=True, exist_ok=True)
    out = _SAVE / f"feishu-{message_id[-12:]}-{image_key[-8:]}{ext}"
    out.write_bytes(data)
    return out


async def _load_image(message_id: str, image_key: str) -> str | None:
    path = await asyncio.to_thread(_save_image, message_id, image_key)
    return str(path) if path else None


def _audio_duration_ms(path: Path) -> int:
    return tts.audio_duration_ms(path)


def _silk_to_opus(silk: Path) -> tuple[Path, int] | None:
    """QQ 的 silk -> 飞书要的 opus；返回 (路径, 时长毫秒)。"""
    return tts.silk_to_opus(silk)


def _save_file(message_id: str, file_key: str, file_name: str = "file") -> Path | None:
    data = _download_resource(message_id, file_key, "file")
    if not data or len(data) > 20 * 1024 * 1024:
        return None
    safe_name = Path(str(file_name or "file")).name.replace("..", "_").strip() or "file"
    _SAVE.mkdir(parents=True, exist_ok=True)
    out = _SAVE / f"feishu-{message_id[-12:]}-{safe_name}"
    out.write_bytes(data)
    return out


def _audio_to_wav(message_id: str, file_key: str) -> Path | None:
    data = _download_resource(message_id, file_key, "file")
    if not data:
        return None
    fd, name = tempfile.mkstemp(prefix="feishu-", suffix=".opus")
    import os
    os.close(fd)
    raw = Path(name)
    raw.write_bytes(data)
    try:
        wav = asr.to_wav(raw)
        return wav
    finally:
        raw.unlink(missing_ok=True)


class FeishuChannel:
    """飞书通道：IO 原语 + 能力声明，会话循环交给 app_core.runner。"""

    forms = {"text", "image", "voice"}

    def __init__(self, session: str, chat_id: str, defer_text: bool = False) -> None:
        self.session = session
        self.chat_id = chat_id
        self.sent_text: list[str] = []
        self.defer_text = defer_text
        self.buffered: list[str] = []

    async def send_part(self, session: str, part) -> DeliveryResult:
        if part.form == "text":
            return await self.send_text(session, part.content)
        if part.form in ("image", "drawing"):
            return await self.send_image(session, part.content)
        if part.form == "voice":
            return await self.send_voice(session, part.content)
        return False

    async def send_text(self, session: str, text: str) -> DeliveryResult:
        text = (text or "").strip()
        if not text:
            return False
        if self.defer_text:
            # 已缓冲 ≠ 已送达，也 ≠ 发送失败。返回 BUFFERED：不要再补发，
            # 历史等语音/文字兜底真正成功后再写。
            self.buffered.append(text)
            return BUFFERED
        ok = await asyncio.to_thread(
            _send_message, self.chat_id, "text", {"text": text[:MAX_CHARS]})
        if not ok:
            return False
        sent = text[:MAX_CHARS]
        self.sent_text.append(sent)
        return Receipt("feishu", ok if isinstance(ok, str) else "", sent)

    async def send_image(self, session: str, path: str) -> bool:
        p = Path(path)
        if not p.exists():
            logger.warning(f"[feishu] 图片不存在：{p}")
            return False
        key = await asyncio.to_thread(_upload_image, p)
        if not key:
            return False
        return await asyncio.to_thread(
            _send_message, self.chat_id, "image", {"image_key": key})

    async def send_voice(self, session: str, path: str) -> bool | Receipt:
        p = Path(path)
        if not p.exists():
            logger.warning(f"[feishu] 语音不存在：{p}")
            return False
        own = False
        if p.suffix.lower() == ".opus":
            # Breeze 直出的 opus：不再解 silk、不再重编码（少一次有损转码）
            opus = p
            duration = await asyncio.to_thread(_audio_duration_ms, p)
        else:
            conv = await asyncio.to_thread(_silk_to_opus, p)
            if not conv:
                return False
            opus, duration = conv
            own = True
        try:
            key = await asyncio.to_thread(
                _upload_file, opus, "opus", "voice.opus", duration)
            if not key:
                return False
            result = await asyncio.to_thread(
                _send_message, self.chat_id, "audio",
                {"file_key": key, "duration": duration})
            return Receipt("feishu", result if isinstance(result, str) else "") if result else False
        finally:
            if own:
                opus.unlink(missing_ok=True)

    async def send_progress(self, session: str, text: str) -> bool:
        return bool(await asyncio.to_thread(_send_message, self.chat_id, "text", {"text": text}))

    async def typing(self, session: str, on: bool) -> None:
        # 飞书机器人没有「正在输入」；保持空实现，编排层不用关心
        return None


async def _speak_later(session: str, chat_id: str, text: str,
                       rewrite: bool = True) -> None:
    """文字发完后补一条语音。公共编排在 app_core/outbound.py。"""
    if tts is None:
        return
    from app_core.channel import outbound

    ch = FeishuChannel(session="", chat_id=chat_id)
    await outbound.speak_later(
        text=text,
        synth=lambda seg: tts.synth_opus(seg, mood=None, rewrite=rewrite),
        send_voice=lambda p: ch.send_voice("", p),
        send_text=lambda t: ch.send_text("", t),
        record=lambda text, kind: core.record_assistant(session, text, kind=kind),
        tag="[feishu]",
    )


async def _draw_later(session: str, chat_id: str, ask: str) -> None:
    """画图功能已精简，保留回调签名兼容 runner。"""
    return None


async def _load_voice(message_id: str, file_key: str) -> str:
    wav = await asyncio.to_thread(_audio_to_wav, message_id, file_key)
    if not wav:
        return ""
    try:
        result = await asr.transcribe(wav)
        return str(result.get("text") or "").strip()
    finally:
        wav.unlink(missing_ok=True)


async def _handle_owner_command(raw_cmd: str, session: str, chat_id: str, open_id: str) -> bool:
    if raw_cmd == "/approve" or raw_cmd.startswith("/approve "):
        rid = raw_cmd[len("/approve"):].strip().split()[0] if raw_cmd[len("/approve"):].strip() else ""
        if not rid:
            reply_txt = "用法：/approve <id>（/audit 看最近的记录）"
        else:
            item = core.audit.decide(rid, True, by="owner")
            if not item:
                reply_txt = "没有这个待授权请求（可能已过期或已处理）。"
            else:
                out_images: list[str] = []
                out = await core.tools.execute(
                    core, str(item["name"]), dict(item.get("args") or {}),
                    images=out_images, approved=True,
                    request_id=rid, session=str(item.get("session") or session),
                )
                ch = FeishuChannel(session=session, chat_id=chat_id)
                for img in out_images:
                    p = Path(img)
                    if p.exists():
                        await ch.send_image(session, str(p))
                reply_txt = f"已批准并执行：{item['name']}\n{out[:200]}"
        await asyncio.to_thread(_send_message, chat_id, "text", {"text": reply_txt})
        return True
    if raw_cmd == "/audit":
        rows = core.audit.recent(8)
        if not rows:
            reply_txt = "还没有审计记录。写类工具执行后会记一条。"
        else:
            ok, errors = core.audit.verify_chain(rows)
            lines = [f"最近 {len(rows)} 条副作用："]
            for r in rows:
                try:
                    ts = datetime.fromtimestamp(float(r.get("ts") or 0)).strftime("%m-%d %H:%M")
                except Exception:  # noqa: BLE001
                    ts = "—"
                flag = "可回滚" if r.get("revertible") else "不可回滚"
                lines.append(
                    f"{ts} {str(r.get('status')):8} {r.get('action', '')} "
                    f"{str(r.get('target') or '')[:24]} [{flag}] {r.get('actor', '')}"
                )
            lines.append("哈希链：" + ("完整" if ok else "异常 " + "; ".join(errors)[:80]))
            pend = core.audit.pending_ids()
            if pend:
                lines.append("待授权：" + ", ".join(pend[:5]) + "（/approve <id>）")
            reply_txt = "\n".join(lines)
        await asyncio.to_thread(_send_message, chat_id, "text", {"text": reply_txt})
        return True
    ext_reply = (
        core.extensions.status_text() if raw_cmd == "/ext"
        else await core.extensions.dispatch_text(
            raw_cmd, session=session, user_id=str(open_id), is_owner=True)
    )
    if ext_reply is not None:
        await asyncio.to_thread(_send_message, chat_id, "text", {"text": ext_reply})
        return True
    if raw_cmd[1:2].isascii() and raw_cmd[1:2].isalpha() and len(raw_cmd.split()[0]) <= 24:
        await asyncio.to_thread(_send_message, chat_id, "text", {"text": "没认出这个命令，发 /help 看看能用的。"})
        return True
    return False


async def _try_capture_inbox(msg, session: str, open_id: str, mid: str, text: str,
                             loaders: tuple, voice_loader, file_payload, saved_file_path: Path | None,
                             file_name: str) -> bool:
    inbox = core.extensions.resolve("inbox")
    is_reply = bool(getattr(msg, "parent_id", None))
    if inbox is None or not inbox.should_capture(
        text=text, has_images=bool(loaders), has_voice=bool(voice_loader),
        has_file=bool(file_payload), is_reply=is_reply,
    ):
        return False
    _chat_of[session] = str(msg.chat_id)
    _chat_of[f"feishu:{open_id}"] = str(msg.chat_id)
    _save_chat_map()
    image_paths = [p for p in [await fn() for fn in loaders] if p]
    voice_text = await voice_loader() if voice_loader else ""
    _, summary = await inbox.capture(
        text=text, image_paths=image_paths, voice_text=voice_text,
        file_path=str(saved_file_path) if saved_file_path else "",
        file_name=file_name if file_payload else "",
        file_body=file_payload[1] if file_payload else "",
        message_id=mid,
    )
    await asyncio.to_thread(_send_message, msg.chat_id, "text", {"text": summary})
    return True


async def _load_feishu_file(chat_id: str, mid: str, file_key: str, file_name: str):
    fpath = await asyncio.to_thread(_save_file, mid, file_key, file_name)
    if not fpath or not fpath.is_file():
        await asyncio.to_thread(_send_message, chat_id, "text", {"text": "文件没拿到，可能太大了（上限 20MB）或者格式不支持"})
        return None, None
    remember_pending(fpath, file_name)
    try:
        body, note = await asyncio.wait_for(asyncio.to_thread(parse, fpath), timeout=60)
    except asyncio.TimeoutError:
        await asyncio.to_thread(_send_message, chat_id, "text", {"text": "文件解析超时了，换个小点的或者直接发文本吧"})
        return None, None
    if not body.strip():
        await asyncio.to_thread(_send_message, chat_id, "text", {"text": f"读不了这个文件：{note or '内容为空'}"})
        return None, None
    logger.info(f"[feishu] file {file_name} -> {len(body)} chars ({note})")
    return fpath, (file_name, body, note)


async def _handle(data) -> None:
    """处理一条飞书事件（3 秒内返回由 _on_event 保证，这里是后台任务）。"""
    received = time.monotonic()
    try:
        event = data.event
        msg = event.message
        sender = event.sender
        if msg.chat_type != "p2p":
            logger.info(f"[feishu] 群消息忽略（chat_type={msg.chat_type}）")
            return
        open_id = str(getattr(sender.sender_id, "open_id", "") or "")
        if not OWNER or open_id != OWNER:
            logger.info(f"[feishu] 非主人消息忽略 open_id={open_id[:10]}")
            return
        mid = str(msg.message_id or "")
        if mid and not _seen.add(mid):
            return

        parsed = parse_content(msg.message_type, msg.content)
        text = str(parsed["text"] or "")
        loaders = list(partial(_load_image, mid, key) for key in parsed["image_keys"])
        voice_loader = partial(_load_voice, mid, parsed["audio_key"]) if parsed["audio_key"] else None
        file_key = str(parsed.get("file_key") or "")
        file_name = str(parsed.get("file_name") or "file")
        if parsed.get("unsupported") == "video":
            await asyncio.to_thread(_send_message, msg.chat_id, "text", {"text": "暂不支持解析短视频，可以发关键帧截图或文字给我。"})
            return
        if not asr and voice_loader:
            await asyncio.to_thread(_send_message, msg.chat_id, "text", {"text": "当前未启用语音媒体扩展，请发送文字或图片。"})
            return
        file_payload: tuple[str, str, str] | None = None
        saved_file_path: Path | None = None
        if file_key:
            saved_file_path, file_payload = await _load_feishu_file(msg.chat_id, mid, file_key, file_name)
            if file_payload is None:
                return
        loaders = tuple(loaders)
        if not text and not loaders and voice_loader is None and file_payload is None:
            await asyncio.to_thread(
                _send_message, msg.chat_id, "text",
                {"text": "这条消息我暂时读不了（%s）" % (parsed["unsupported"] or msg.message_type)})
            return

        session = config.owner_session() or f"feishu:{open_id}"
        if text and not loaders and voice_loader is None and file_payload is None and text.strip().startswith("/"):
            if await _handle_owner_command(text.strip(), session, msg.chat_id, open_id):
                return
        if await _try_capture_inbox(
            msg, session, open_id, mid, text, loaders, voice_loader, file_payload, saved_file_path, file_name
        ):
            return
        media = "文件" if file_payload else "语音" if voice_loader else "图片" if loaders else ""
        spec = None
        if media:
            spec = {
                "platform": "feishu",
                "chat_id": str(msg.chat_id),
                "message_id": mid,
                "image_keys": list(parsed["image_keys"]),
                "audio_key": parsed["audio_key"],
            }
        if not await core.stage_inbound(session, f"feishu:{msg.chat_id}", mid, text,
                                        media=media, attachment_spec=spec):
            return
        try:
            core.note_user_active(session)
        except Exception:  # noqa: BLE001
            pass
        _chat_of[session] = str(msg.chat_id)
        _chat_of[f"feishu:{open_id}"] = str(msg.chat_id)
        _save_chat_map()
        _turns.submit((session, str(msg.chat_id)), Turn(
            texts=[text] if text else [],
            file=file_payload,
            meta={"received_at": received, "event_id": mid, "user_id": open_id,
                  "reply_to": getattr(msg, "parent_id", None)}), image_loaders=loaders,
                      voice_loader=voice_loader)
    except Exception as e:  # noqa: BLE001
        logger.warning(f"[feishu] 接收失败：{e!r}")


async def _recover_feishu_media(spec: dict) -> dict | None:
    mid = str(spec.get("message_id") or spec.get("event_id") or "")
    if not mid:
        return None
    img_keys = spec.get("image_keys") or []
    if img_keys:
        saved = []
        for k in img_keys[:3]:
            p = await _load_image(mid, str(k))
            if p:
                saved.append(p)
        if saved:
            ref = str(spec.get("platform_ref") or f"feishu:{mid}")
            return {"images": {ref: saved}}
    audio_key = str(spec.get("audio_key") or "")
    if audio_key:
        txt = await _load_voice(mid, audio_key)
        if txt:
            return {"transcript": txt}
    return None


core.register_media_fetcher("feishu", _recover_feishu_media)


async def _run_turn(key: tuple[str, str], turn: Turn) -> None:
    session, chat_id = key
    meta = turn.meta
    ch = FeishuChannel(session=session, chat_id=chat_id)
    inbound = to_inbound(
        open_id=meta["user_id"], chat_id=chat_id, text="", images=turn.images,
        event_id=meta["event_id"], voice=bool(meta.get("voice")), session=session,
        reply_to=meta.get("reply_to"), image_sources=meta.get("image_sources"))

    async def notify(text: str) -> DeliveryResult:
        ok = await asyncio.to_thread(_send_message, chat_id, "text", {"text": text})
        return Receipt("feishu", ok if isinstance(ok, str) else "", text) if ok else False

    async def on_timeout(partial_reply: bool) -> None:
        notice = "这次想太久了，先说到这。" if partial_reply else "这次想太久了，先没说出来。"
        await send_delivery(core, session, notice, notify)

    try:
        await run_private_turn(
            turn, inbound, ch, engine=engine, caps=FEISHU_CAPS, voice_mode=VOICE_REPLY_MODE,
            synthesize=tts.synth_opus if tts else None,
            speak=partial(_speak_later, session, chat_id),
            draw=partial(_draw_later, session, chat_id),
            notify=notify, on_timeout=on_timeout, store_composed=True)
    except Exception as exc:
        logger.warning(f"[feishu] 处理失败：{exc!r}")
        try:
            await notify("刚才这边卡了一下，没发出来，再说一遍试试？")
        except Exception:
            logger.debug("[feishu] 兜底提示发送失败", exc_info=True)


_turns = InboundTurns(_run_turn,
                     on_text_supplement=lambda key: request_supersede(
                         key[0], platform="feishu", window=f"feishu:{key[1]}"),
                     text_gap=float(_CHAT_CFG.get("text_settle_seconds", 2.4)),
                     media_gap=float(_CHAT_CFG.get("media_settle_seconds", 1.5)),
                     media_only_gap=float(_CHAT_CFG.get("media_only_settle_seconds", 4.5)))


def _on_event(data) -> None:
    """长连接线程里的回调：立刻返回，处理丢给主事件循环（3 秒 ack）。"""
    if _loop is None:
        return
    asyncio.run_coroutine_threadsafe(_handle(data), _loop)


@driver.on_startup
async def _start() -> None:
    global _client, _loop
    if not ENABLED:
        logger.info("[feishu] 未启用（config.feishu.enabled=false）")
        return
    app_id, app_secret = _creds()
    if not app_id or not app_secret:
        logger.warning("[feishu] keys.json 缺 feishu.app_id/app_secret，跳过")
        return
    if not OWNER:
        logger.warning("[feishu] config.feishu.owner_open_id 未配置，跳过（只和主人聊）")
        return
    await _application.start(catch_up=True)
    if _client is not None:
        return
    _client = _new_client(app_id, app_secret)
    _loop = asyncio.get_running_loop()
    # 注册主动发送能力（注册 ≠ 启用，是否使用由 proactive.channel 决定）
    _load_chat_map()
    if hasattr(core, "proactive_channels"):
        core.proactive_channels.register("feishu", _send_proactive)
    handler = (lark.EventDispatcherHandler.builder("", "")
               .register_p2_im_message_receive_v1(_on_event)
               .build())
    ws = lark.ws.Client(app_id, app_secret, event_handler=handler,
                        log_level=lark.LogLevel.INFO)
    threading.Thread(target=ws.start, name="feishu-ws", daemon=True).start()
    logger.info(f"[feishu] 长连接启动（owner={OWNER[:8]}…）")


@driver.on_shutdown
async def _stop() -> None:
    # 长连接线程是 daemon，进程退出即断；清理引用避免热重载重复启动
    global _client, _loop
    _loop = None
    _client = None
    if hasattr(core, "proactive_channels"):
        core.proactive_channels.unregister("feishu")
