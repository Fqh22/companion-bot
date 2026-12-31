"""真实文件样本、跨通道投递和重启恢复。全部使用临时目录和离线回执。"""
from __future__ import annotations

import asyncio
import base64
import importlib.util
import json
import os
import shutil
import sqlite3
import sys
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from harness import bootstrap, check, report, temp_root

ROOT = temp_root("media-continuity-")
os.environ["QQBOT_ROOT"] = str(ROOT)
bootstrap()

from app_core import config, paths
from app_core.channel import outbound, pacing
from app_core.channel.delivery import BUFFERED, DELIVERY_UNKNOWN, Capability, Receipt
from app_core.channel.inbound_turns import reject_file
from app_core.channel.runner import TurnRunner, run_private_turn
from app_core.channel.turn import Turn
from app_core.engine import Engine, InboundMessage, OutboundMessage
from app_core.infra import audio, files, inflight, public_http
from app_core.runtime import Runtime


def documents():
    from docx import Document
    from openpyxl import Workbook
    from pptx import Presentation
    from pypdf import PdfWriter

    path = ROOT / "样本.pptx"
    deck = Presentation()
    for i in range(31):
        deck.slides.add_slide(deck.slide_layouts[0]).shapes.title.text = f"内容({i+1})"
    deck.save(path)
    text, _ = files.parse(path)
    check("PPTX 读取前 30 页，超出部分不再读取", "内容(1)" in text and "内容(30)" in text and "内容(31)" not in text)
    path = ROOT / "样本.docx"
    doc = Document()
    doc.add_paragraph("开场白")
    doc.add_table(1, 1).cell(0, 0).text = "正文"
    doc.save(path)
    check("DOCX 读取段落和表格", files.parse(path)[0] == "开场白\n正文")
    path = ROOT / "样本.xlsx"
    book = Workbook()
    book.active.append(["中文", 73])
    book.save(path)
    book.close()
    check("XLSX 单元格可读", "中文 | 73" in files.parse(path)[0])
    path = ROOT / "样本.pdf"
    pdf = PdfWriter()
    pdf.add_blank_page(100, 100)
    pdf.write(str(path))
    pdf.close()
    check("PDF 空白页正确计页", files.parse(path) == ("", "1 页"))
    path = ROOT / "样本.txt"
    path.write_text("X" + "中文" * 60000, encoding="utf-8")
    check("截断大文本时不破坏中文编码", files.parse(path)[0].startswith("X中文"))
    path.write_bytes(b"\x00\x01")
    check("二进制内容不会当文本发给模型", not files.parse(path)[0])


def codecs():
    pcm = b"\x00\x00" * (audio.PCM_RATE // 2)
    have_ffmpeg = bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))
    if have_ffmpeg:
        opus = audio.pcm_to_opus(pcm)
        check("FFmpeg 静音样本转 Opus，时长可读", bool(opus and 0.4 < audio.duration_sec(opus) < 0.7))
        wav = audio.to_wav(opus) if opus else None
        check("Opus 可还原非空 WAV", bool(wav and wav.read_bytes().startswith(b"RIFF")))
        audio._discard(opus, wav)
    else:
        print("未安装 FFmpeg，未实测 Opus")
    if importlib.util.find_spec("pilk"):
        silk = audio.pcm_to_silk(pcm)
        wav = ROOT / "silk.wav"
        check("QQ SILK 编解码", bool(silk and audio.silk_to_wav(silk, wav)))
        if have_ffmpeg:
            converted = audio.silk_to_opus(silk) if silk else None
            check("QQ SILK 转飞书 Opus", bool(converted and converted[1] > 300))
            if converted:
                audio._discard(converted[0])
        audio._discard(silk, wav)
    elif sys.platform == "linux":
        check("Linux 完整部署需要 pilk", False)
    else:
        print("当前系统没有 pilk，未实测 SILK")
    with patch.object(audio.subprocess, "run", side_effect=FileNotFoundError()):
        before = set(ROOT.glob("*"))
        with patch.object(audio.tempfile, "tempdir", str(ROOT)):
            check("编码失败也不残留原始音频", audio.pcm_to_opus(pcm) is None and before == set(ROOT.glob("*")))


async def sends():
    segments = ["甲" * 300, "乙" * 300, "丙" * 200]
    synth = AsyncMock(side_effect=lambda part: ROOT / "voice.tmp")
    receipts = []

    async def save(body, refs):
        receipts.append((body, refs))

    text = AsyncMock(side_effect=lambda s: Receipt("qq", "t", s))
    voice = AsyncMock(side_effect=[Receipt("qq", "v"), False, Receipt("qq", "wrong")])
    ok = await outbound.deliver_voice_reply(buffered=segments, synth=synth, send_voice=voice,
                                            send_text=text, record_delivery=save)
    check("中途拒绝后改用文字补余段，不跳过第二段", ok and voice.await_count == 2 and
          text.await_args.args[0] == "".join(segments[1:]) and receipts[-1][0] == "".join(segments))
    text.reset_mock()
    ok = await outbound.deliver_voice_reply(buffered=["部分"], synth=synth,
                                            send_voice=AsyncMock(side_effect=TimeoutError()), send_text=text)
    check("发送抛超时不重复补发语音正文", not ok and not text.called)
    ok = await outbound.deliver_voice_reply(buffered=["改文字"], synth=AsyncMock(side_effect=OSError()),
                                            send_voice=voice, send_text=text)
    check("合成抛错时仍能收到文字", ok and text.await_args.args == ("改文字",))
    ok = await outbound.deliver_voice_reply(buffered=["一", "二"], synth=synth,
                                            send_voice=AsyncMock(return_value=Receipt("qq", "v2")),
                                            send_text=AsyncMock(side_effect=[Receipt("qq", "t2", "一"), DELIVERY_UNKNOWN]),
                                            mode="voice_then_text", record_delivery=save)
    check("补文字中断保留已确认的完整语音，返回部分失败", not ok and receipts[-1][0] == "一二")
    full = "断句。\n第二句！ 再来一句。" * 280
    ok = await outbound.deliver_voice_reply(buffered=[full], synth=synth, send_text=text,
                                            send_voice=AsyncMock(return_value=True), record_delivery=save)
    check("长朗读超段数时无重复或漏尾", ok and receipts[-1][0] == full and text.await_args.args[0] != full
          and len(pacing.split_for_voice(full)) == pacing.VOICE_MAX_PARTS)
    channel = SimpleNamespace(forms={"image"}, send_part=AsyncMock(return_value=BUFFERED), typing=AsyncMock())
    out = OutboundMessage(images=["test"])
    await TurnRunner(SimpleNamespace(handle=AsyncMock(return_value=out)), channel,
                     deadline=3).run(InboundMessage("private:test", "hi"))
    check("仅缓冲的图片不计入已送达", not out.images_sent)


async def attachments():
    def sender(body):
        raw = "base64://" + base64.b64encode(body).decode()
        return SimpleNamespace(call_api=AsyncMock(return_value={"file": raw}))

    segment = SimpleNamespace(data={"file": "../同名.txt"})
    owner, _ = await files.save_from_segment(sender(b"one"), segment)
    visitor, _ = await files.save_from_segment(sender(b"two"), segment)
    check("不同人发来的同名文件各自保存", owner != visitor and owner.read_bytes() == b"one"
          and visitor.read_bytes() == b"two" and owner.parent == files.SAVE_DIR)
    with patch.object(files, "MAX_BYTES", 2):
        too_large, _ = await files.save_from_segment(sender(b"excessive"), segment)
        oversized = files._local_file(str(owner))
        check("本地和 base64 文件同样限量", too_large is None and not oversized)
    from httpx import AsyncClient, MockTransport, Response

    hosts = []

    def redirect(req):
        hosts.append(req.url.host)
        return Response(302, headers={"Location": "https://blocked.invalid/next"})

    async with AsyncClient(transport=MockTransport(redirect)) as client:
        with patch.object(public_http, "_http", return_value=client), patch.object(
                public_http, "_resolve_global_ips", side_effect=[["fixture"], []]):
            try:
                await public_http.download_media("https://test.invalid/media", limit=10)
            except ValueError:
                pass
            check("重定向每跳重新检查", hosts == ["test.invalid"])
    paths.DATA.mkdir(parents=True, exist_ok=True)
    (paths.DATA / "persona.json").write_text('{"system_prompt":"test"}', encoding="utf-8")
    cfg = config.load()
    cfg["admin"]["user_id"] = "owner"
    cfg["extensions"]["enabled"] = []
    observed = []

    async def stream(messages, tools, on_text):
        observed.append((inflight.busy("private:owner"), messages[-1]["content"]))
        await on_text("收到。")
        return {"content": "收到。"}

    rt = Runtime(cfg, gateway=SimpleNamespace(stream=stream, complete=AsyncMock(return_value={"content": "收到。"})))
    await rt.init_db()
    session = rt.private_session()
    try:
        image = files.SAVE_DIR / "demo.jpg"
        image.write_bytes(b"fixture")
        outside = ROOT / "unrelated.jpg"
        outside.write_bytes(b"keep")
        for n in ("1", "2"):
            await rt.stage_inbound(session, "qq:owner", n, "图", media="图片")
            await Engine(rt).handle(InboundMessage(
                session, "图", external_user_id="owner", event_ids=(n,),
                image_sources={n: [str(image), str(outside)]}, images=[str(image)]))
        with closing(sqlite3.connect(paths.CHAT_DB)) as db:
            rows = db.execute("SELECT message_id,paths FROM inbound_image_refs ORDER BY message_id").fetchall()
            check("普通入站和重启恢复一样持久化附件，只保留目录内路径", len(rows) == 2
                  and all(json.loads(raw) == ["demo.jpg"] for _, raw in rows))
        if len(rows) == 2:
            await rt.control("forget", f"raw:{rows[0][0]}", session)
            check("删除原话时仍有其他消息引用的附件保留", image.exists())
            await rt.control("forget", f"raw:{rows[1][0]}", session)
            check("最后一个引用遗忘后只移除对应文件", not image.exists() and outside.exists())

        await rt.stage_inbound(session, "qq:owner", "3", "说明", media="文件")
        await reject_file(rt, session, "qq:owner", "3", "说明")
        check("拒收文件消息重启不会重放", not await rt.stage_inbound(session, "qq:owner", "3", "说明", media="文件"))

        files.remember_pending(owner)
        channel = SimpleNamespace(buffered=[], sent_text=[], forms={"text"}, typing=AsyncMock(),
                                  send_part=AsyncMock(return_value=Receipt("feishu", "t3")))
        await rt.stage_inbound(session, "feishu:room", "4", "说明", media="文件")
        await run_private_turn(
            Turn(texts=["说明"], file=("同名.txt", "内" * 7000, ""),
                 meta={"input_count": 1, "event_ids": ("4",), "saved_file": str(owner)}),
            InboundMessage(session, "", platform="feishu", external_chat_id="room"),
            channel, engine=Engine(rt), caps=Capability(), voice_mode="voice", synthesize=None,
            speak=AsyncMock(), draw=AsyncMock(), notify=AsyncMock(), on_timeout=AsyncMock(), store_composed=True)
        check("处理时发布标志在，回合结束后清除", observed[-1][0] and not inflight.busy(session))
        with closing(sqlite3.connect(paths.CHAT_DB)) as db:
            mid, saved = db.execute("SELECT id,content FROM messages WHERE role='user' ORDER BY id DESC LIMIT 1").fetchone()
            pending = db.execute("SELECT COUNT(*) FROM staged_inbound").fetchone()[0]
            check("飞书文件只在当轮给出全文，历史保留摘要和说明",
                  len(observed[-1][1]) >= 7000 and len(saved) < 500 and "说明" in saved and not pending)
        await rt.control("forget", f"raw:{mid}", session)
        check("忘掉文件原话后移除对应附件和待用标记", not owner.exists() and visitor.exists() and not files.pending())
    finally:
        await rt.shutdown()


async def main():
    documents()
    codecs()
    await sends()
    await attachments()
    return report()


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
