#!/usr/bin/env python3
"""通道边缘分支离线验收：inbound_turns 合并与抢占、outbound 语音形态与降级、plugins.feishu 事件分支。"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import types
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from harness import bootstrap, check, report, temp_root

TMP_ROOT = temp_root("channel-edges-")
os.environ["QQBOT_ROOT"] = str(TMP_ROOT)
os.environ["DRIVER"] = "~websockets"
(TMP_ROOT / "nonebot" / "data").mkdir(parents=True, exist_ok=True)
(TMP_ROOT / "nonebot" / "data" / "persona.json").write_text('{"system_prompt":"test"}', encoding="utf-8")
(TMP_ROOT / "nonebot" / "config.yaml").write_text(
    "admin:\n  user_id: '42'\n"
    "feishu:\n  enabled: true\n  owner_open_id: 'ou_owner'\n"
    "llm:\n  api: 'https://example.invalid/v1/chat/completions'\n  model: 'mock'\n"
    "extensions:\n  enabled: ['inbox_ext']\n",
    encoding="utf-8",
)

CODE = bootstrap()


def _install_lark_stub() -> None:
    if "lark_oapi" in sys.modules:
        return
    lark = types.ModuleType("lark_oapi")
    lark.Client = object
    lark.LogLevel = SimpleNamespace(INFO=20)
    lark.EventDispatcherHandler = SimpleNamespace(builder=lambda *a, **k: SimpleNamespace(
        register_p2_im_message_receive_v1=lambda fn: SimpleNamespace(build=lambda: None)
    ))
    lark.ws = SimpleNamespace(Client=object)
    api = types.ModuleType("lark_oapi.api")
    im = types.ModuleType("lark_oapi.api.im")
    v1 = types.ModuleType("lark_oapi.api.im.v1")
    for cls_name in (
        "CreateFileRequest",
        "CreateFileRequestBody",
        "CreateImageRequest",
        "CreateImageRequestBody",
        "CreateMessageRequest",
        "CreateMessageRequestBody",
        "GetMessageResourceRequest",
    ):
        setattr(v1, cls_name, object)
    sys.modules["lark_oapi"] = lark
    sys.modules["lark_oapi.api"] = api
    sys.modules["lark_oapi.api.im"] = im
    sys.modules["lark_oapi.api.im.v1"] = v1


def _make_event(
    *,
    chat_type: str = "p2p",
    open_id: str = "ou_owner",
    message_id: str = "om_1",
    message_type: str = "text",
    content: str = "",
    chat_id: str = "oc_1",
    parent_id: str | None = None,
):
    return SimpleNamespace(
        event=SimpleNamespace(
            message=SimpleNamespace(
                chat_type=chat_type,
                chat_id=chat_id,
                message_id=message_id,
                message_type=message_type,
                content=content,
                parent_id=parent_id,
            ),
            sender=SimpleNamespace(sender_id=SimpleNamespace(open_id=open_id)),
        )
    )


async def test_inbound_turns() -> None:
    from app_core.channel.inbound_turns import InboundTurns
    from app_core.channel.turn import Turn

    # 1) Rapid merge + duplicate event_id ignored
    received: list[tuple[str, Turn]] = []

    async def _collect(key: str, turn: Turn) -> None:
        received.append((key, turn))

    turns = InboundTurns(_collect, text_gap=0.12, media_gap=0.12, media_only_gap=0.12)
    t1 = turns.submit("s1", Turn(texts=["第一句"], meta={"event_id": "e1"}))
    t_dup = turns.submit("s1", Turn(texts=["重复句"], meta={"event_id": "e1"}))
    t2 = turns.submit("s1", Turn(texts=["第二句"], meta={"event_id": "e2"}))
    assert t1 is not None and t2 is not None
    await asyncio.gather(t1, t2)
    check(
        "inbound_turns 合并连发文本并丢弃重复 event_id",
        t_dup is None
        and len(received) == 1
        and received[0][1].meta["input_count"] == 2
        and received[0][1].meta["event_ids"] == ("e1", "e2")
        and received[0][1].texts == ["第一句", "第二句"],
        f"dup={t_dup} recv={received}",
    )

    # 2) In-flight active_text supplement triggers on_text_supplement and sets replaces
    entered = asyncio.Event()
    release = asyncio.Event()
    sup_calls: list[str] = []
    sup_received: list[Turn] = []

    async def _slow_handler(_key: str, turn: Turn) -> None:
        sup_received.append(turn)
        if len(sup_received) == 1:
            entered.set()
            await release.wait()

    def _on_sup(key: str) -> str:
        sup_calls.append(key)
        return "rid-prev"

    turns_sup = InboundTurns(
        _slow_handler, text_gap=1.2, media_gap=0.15, media_only_gap=0.15, on_text_supplement=_on_sup
    )
    first_task = turns_sup.submit("s2", Turn(texts=["先发这句"], meta={"event_id": "s2-e1"}))
    await asyncio.wait_for(entered.wait(), timeout=2.0)
    follow_part = Turn(texts=["补充一句"], meta={"event_id": "s2-e2"})
    second_task = turns_sup.submit("s2", follow_part)
    release.set()
    assert first_task is not None and second_task is not None
    await asyncio.gather(first_task, second_task)
    check(
        "inbound_turns 在途纯文本收到补充时触发抢占并写入 replaces",
        sup_calls == ["s2"] and follow_part.meta.get("replaces") == "rid-prev",
        f"calls={sup_calls} meta={follow_part.meta}",
    )

    # 2b) Short text_gap (<= QUICK_GAP) still triggers supersede once handler starts
    entered_s = asyncio.Event()
    release_s = asyncio.Event()
    sup_short: list[str] = []
    seen_s = 0
    async def _short_handler(_k: str, _t: Turn) -> None:
        nonlocal seen_s
        seen_s += 1
        if seen_s == 1:
            entered_s.set()
            await release_s.wait()
    turns_short = InboundTurns(
        _short_handler, text_gap=0.15, media_gap=0.2, media_only_gap=0.2,
        on_text_supplement=lambda k: (sup_short.append(k) or "rid-s"),
    )
    ft_s = turns_short.submit("s2b", Turn(texts=["第一句"], meta={"event_id": "s2b-1"}))
    await asyncio.wait_for(entered_s.wait(), timeout=2.0)
    st_s = turns_short.submit("s2b", Turn(texts=["补一句"], meta={"event_id": "s2b-2"}))
    release_s.set()
    await asyncio.gather(ft_s, st_s)
    check("inbound_turns 短 text_gap 仍按 handler 启动时刻触发抢占", sup_short == ["s2b"], str(sup_short))

    # 3) Failing image/voice loaders set unavailable flags without raising
    media_received: list[Turn] = []

    async def _media_handler(_key: str, turn: Turn) -> None:
        media_received.append(turn)

    async def _bad_img() -> str | None:
        return None

    async def _bad_voice() -> str:
        return ""

    turns_media = InboundTurns(_media_handler, text_gap=0.05, media_gap=0.05, media_only_gap=0.05)
    mt = turns_media.submit(
        "s3",
        Turn(texts=[], meta={"event_id": "m1"}),
        image_loaders=(_bad_img,),
        voice_loader=_bad_voice,
    )
    assert mt is not None
    await mt
    check(
        "inbound_turns 图片与语音读取失败时标记 unavailable 不抛错",
        len(media_received) == 1
        and media_received[0].meta.get("image_unavailable") is True
        and media_received[0].meta.get("voice_unavailable") is True,
        f"meta={media_received[0].meta if media_received else None}",
    )


async def test_outbound_voice(tmp: Path) -> None:
    from app_core.channel import outbound
    from app_core.channel.delivery import DELIVERY_UNKNOWN, Receipt

    # 1) voice mode: synth fails -> fallback to send_text + record_delivery
    fb_texts: list[str] = []
    fb_records: list[tuple[str, tuple]] = []

    async def _synth_none(_seg: str):
        return None

    async def _send_text_ok(text: str):
        fb_texts.append(text)
        return Receipt("qq", "t1", text)

    async def _rec_delivery(text: str, refs: tuple):
        fb_records.append((text, refs))

    ok_fb = await outbound.deliver_voice_reply(
        buffered=["今天天气真好"],
        synth=_synth_none,
        send_voice=lambda _p, _s="": asyncio.sleep(0, result=True),
        send_text=_send_text_ok,
        record_delivery=_rec_delivery,
        mode="voice",
    )
    check(
        "outbound voice 模式合成失败时退回文字并记账",
        ok_fb is True and fb_texts == ["今天天气真好"] and fb_records and fb_records[0][0] == "今天天气真好",
        f"ok={ok_fb} texts={fb_texts} recs={fb_records}",
    )

    # 2) voice_then_text mode: sends voice (unlinks file) AND text, records refs
    audio_vtt = tmp / "vtt.silk"
    audio_vtt.write_bytes(b"silk")
    vtt_voices: list[str] = []
    vtt_texts: list[str] = []
    vtt_records: list[tuple[str, tuple]] = []

    async def _synth_vtt(_seg: str):
        return audio_vtt

    async def _send_voice_vtt(path: str, seg: str):
        vtt_voices.append(path)
        return Receipt("qq", "v1", seg)

    async def _send_text_vtt(text: str):
        vtt_texts.append(text)
        return Receipt("qq", "t2", text)

    async def _rec_vtt(text: str, refs: tuple):
        vtt_records.append((text, refs))

    ok_vtt = await outbound.deliver_voice_reply(
        buffered=["晚安啦"],
        synth=_synth_vtt,
        send_voice=_send_voice_vtt,
        send_text=_send_text_vtt,
        record_delivery=_rec_vtt,
        mode="voice_then_text",
    )
    check(
        "outbound voice_then_text 发送语音与文字、清理临时文件并保留回执引用",
        ok_vtt is True
        and len(vtt_voices) == 1
        and vtt_texts == ["晚安啦"]
        and not audio_vtt.exists()
        and len(vtt_records) == 1
        and len(vtt_records[0][1]) == 2,
        f"ok={ok_vtt} exists={audio_vtt.exists()} recs={vtt_records}",
    )

    # 3) voice mode: DELIVERY_UNKNOWN stops immediately without send_text fallback
    audio_unk = tmp / "unk.silk"
    audio_unk.write_bytes(b"silk")
    unk_texts: list[str] = []

    async def _synth_unk(_seg: str):
        return audio_unk

    async def _send_voice_unk(_path: str, _seg: str):
        return DELIVERY_UNKNOWN

    async def _send_text_unk(text: str):
        unk_texts.append(text)
        return Receipt("qq", "t3", text)

    ok_unk = await outbound.deliver_voice_reply(
        buffered=["不该补发"],
        synth=_synth_unk,
        send_voice=_send_voice_unk,
        send_text=_send_text_unk,
        mode="voice",
    )
    check(
        "outbound 遇到 DELIVERY_UNKNOWN 时停止且不触发文字补发",
        ok_unk is False and unk_texts == [] and not audio_unk.exists(),
        f"ok={ok_unk} texts={unk_texts} exists={audio_unk.exists()}",
    )

    # 4) speak_later success & failure paths
    sl_audio = tmp / "sl.silk"
    sl_audio.write_bytes(b"silk")
    sl_recs: list[tuple[str, str]] = []
    sl_texts: list[str] = []

    async def _sl_rec(text: str, kind: str):
        sl_recs.append((text, kind))

    async def _sl_send_voice(_path: str):
        return True

    async def _sl_send_text(text: str):
        sl_texts.append(text)
        return True

    ok_sl = await outbound.speak_later(
        text="你好呀",
        synth=lambda _s: asyncio.sleep(0, result=sl_audio),
        send_voice=_sl_send_voice,
        send_text=_sl_send_text,
        record=_sl_rec,
    )
    fail_sl = await outbound.speak_later(
        text="失败测试",
        synth=_synth_none,
        send_voice=_sl_send_voice,
        send_text=_sl_send_text,
        record=_sl_rec,
    )
    check(
        "outbound speak_later 成功删临时文件记 voice，失败补文字记 voice_fail",
        ok_sl is True
        and not sl_audio.exists()
        and fail_sl is False
        and sl_texts == ["（语音没发出去，文字顶上）"]
        and [k for _, k in sl_recs] == ["voice", "voice_fail"],
        f"ok={ok_sl} fail={fail_sl} texts={sl_texts} recs={sl_recs}",
    )


async def test_feishu_plugin_branches(tmp: Path) -> None:
    import importlib

    _install_lark_stub()
    import nonebot

    prev_cwd = Path.cwd()
    os.chdir(tmp)
    try:
        nonebot.init()
    finally:
        os.chdir(prev_cwd)
    feishu = importlib.import_module("plugins.feishu")

    sent: list[tuple[str, str, dict]] = []
    submitted: list[tuple] = []
    staged: list[tuple] = []

    def _fake_send(chat_id: str, msg_type: str, payload: dict):
        sent.append((chat_id, msg_type, payload))
        return f"mid-{len(sent)}"

    def _fake_submit(key, turn, **kw):
        submitted.append((key, turn, kw))
        return None

    async def _fake_stage(*args, **kwargs):
        staged.append((args, kwargs))
        return True

    async def _fake_web_fetch(url: str):
        return "<html><head><title>测试页</title></head><body><p>网页正文内容</p></body></html>", url, 200

    from app_core.infra import web as _web_mod

    sample_txt = tmp / "note.txt"
    sample_txt.write_text("飞书附件测试正文", encoding="utf-8")

    with (
        patch.object(feishu, "_send_message", side_effect=_fake_send),
        patch.object(feishu._turns, "submit", side_effect=_fake_submit),
        patch.object(feishu.core, "stage_inbound", side_effect=_fake_stage),
        patch.object(feishu, "_save_chat_map", lambda: None),
        patch.object(_web_mod, "fetch", side_effect=_fake_web_fetch),
    ):
        # 1) Non-p2p ignored
        sent.clear()
        submitted.clear()
        await feishu._handle(_make_event(chat_type="group", message_id="g1", content=json.dumps({"text": "hi"})))
        check("feishu 忽略群聊消息", not sent and not submitted, f"sent={sent} sub={submitted}")

        # 2) Non-owner ignored
        await feishu._handle(_make_event(open_id="ou_other", message_id="o1", content=json.dumps({"text": "hi"})))
        check("feishu 忽略非主人消息", not sent and not submitted, f"sent={sent} sub={submitted}")

        # 3) Duplicate message_id dropped by _seen
        await feishu._handle(_make_event(message_id="dup1", message_type="media", content=json.dumps({"file_key": "k"})))
        first_len = len(sent)
        await feishu._handle(_make_event(message_id="dup1", message_type="media", content=json.dumps({"file_key": "k"})))
        check(
            "feishu 视频消息提示暂不支持且重复 message_id 被 _seen 去重",
            first_len == 1 and len(sent) == 1 and "暂不支持解析短视频" in sent[0][2]["text"],
            f"sent={sent}",
        )

        # 4) /audit empty + non-empty chain
        sent.clear()
        await feishu._handle(_make_event(message_id="cmd-a0", content=json.dumps({"text": "/audit"})))
        check("feishu /audit 空记录返回提示", len(sent) == 1 and "还没有审计记录" in sent[0][2]["text"], sent)

        feishu.core.audit.record("demo_write", target="t1", status="done", session="private:42")
        sent.clear()
        await feishu._handle(_make_event(message_id="cmd-a1", content=json.dumps({"text": "/audit"})))
        check(
            "feishu /audit 有记录时输出哈希链状态",
            len(sent) == 1 and "demo_write" in sent[0][2]["text"] and "哈希链：完整" in sent[0][2]["text"],
            sent,
        )

        # 5) /approve missing arg, unknown id, valid pending approval executing tool
        sent.clear()
        await feishu._handle(_make_event(message_id="cmd-ap0", content=json.dumps({"text": "/approve"})))
        await feishu._handle(_make_event(message_id="cmd-ap1", content=json.dumps({"text": "/approve nonexistent"})))
        rid = feishu.core.audit.propose("demo_tool", {"x": 1}, session="private:42")

        async def _fake_exec(_core, name: str, args: dict, **_kw):
            return f"executed:{name}:{args.get('x')}"

        with patch.object(feishu.core.tools, "execute", side_effect=_fake_exec):
            await feishu._handle(_make_event(message_id="cmd-ap2", content=json.dumps({"text": f"/approve {rid}"})))
        check(
            "feishu /approve 覆盖缺参、无效 ID 与有效批准执行三条分支",
            len(sent) == 3
            and "用法：/approve" in sent[0][2]["text"]
            and "没有这个待授权请求" in sent[1][2]["text"]
            and "已批准并执行：demo_tool" in sent[2][2]["text"]
            and "executed:demo_tool:1" in sent[2][2]["text"],
            sent,
        )

        # 6) Inbox capture for non-reply link vs reply skipping inbox
        sent.clear()
        submitted.clear()
        staged.clear()
        await feishu._handle(
            _make_event(message_id="inb-1", content=json.dumps({"text": "https://example.com/article"}), parent_id=None)
        )
        captured_ok = len(sent) == 1 and "已收入箱" in sent[0][2]["text"] and not submitted
        sent.clear()
        await feishu._handle(
            _make_event(
                message_id="inb-2",
                content=json.dumps({"text": "https://example.com/article"}),
                parent_id="om_parent",
            )
        )
        check(
            "feishu 非回复链接进入 inbox_ext，回复消息跳过 inbox 并进入正常对话流",
            captured_ok and not sent and len(staged) == 1 and len(submitted) == 1,
            f"captured_ok={captured_ok} sent={sent} staged={len(staged)} sub={len(submitted)}",
        )

        sent.clear()
        with patch.object(feishu, "_load_image", return_value=None):
            await feishu._handle(_make_event(message_id="inb-fail", message_type="image",
                                             content=json.dumps({"image_key": "missing"})))
        check("飞书图片丢失要明说没有入箱", len(sent) == 1 and "没能存入" in sent[0][2]["text"], sent)

        # 7) File loading: valid .txt vs missing file
        sent.clear()
        submitted.clear()
        with patch.object(feishu, "_save_file", return_value=sample_txt):
            await feishu._handle(
                _make_event(
                    message_id="file-1",
                    message_type="file",
                    content=json.dumps({"file_key": "fk_ok", "file_name": "note.txt"}),
                    parent_id="om_parent",
                )
            )
        file_ok = len(submitted) == 1 and submitted[0][1].file is not None and "飞书附件测试正文" in submitted[0][1].file[1]
        sent.clear()
        submitted.clear()
        with patch.object(feishu, "_save_file", return_value=None):
            await feishu._handle(
                _make_event(
                    message_id="file-2",
                    message_type="file",
                    content=json.dumps({"file_key": "fk_bad", "file_name": "big.bin"}),
                )
            )
        check(
            "feishu 文件加载覆盖正常解析投递与获取失败提示分支",
            file_ok and len(sent) == 1 and "文件没拿到" in sent[0][2]["text"] and not submitted,
            f"file_ok={file_ok} sent={sent} sub={len(submitted)}",
        )

        # 8) 富文本 <a> 保留 href 且不重复拼接 + files._safe_name 边界 + save_image get_image 流式大小限制
        from adapters.feishu import parse_content as _parse_feishu
        from app_core.infra import files as _files
        import httpx as _httpx

        post_res = _parse_feishu("post", json.dumps({
            "content": [[
                {"tag": "a", "text": "好文章", "href": "https://example.com/p"},
                {"tag": "a", "text": "https://example.com/q", "href": "https://example.com/q"},
            ]]
        }))
        check(
            "feishu post <a> 标签保留 href 且不重复拼接",
            "好文章 https://example.com/p" in post_res["text"] and post_res["text"].count("https://example.com/q") == 1,
            repr(post_res["text"]),
        )
        check(
            "files._safe_name 拒绝路径逃逸",
            _files._safe_name("..") == "file" and _files._safe_name(".") == "file"
            and "/" not in _files._safe_name("../../evil.txt") and _files._safe_name("../../evil.txt") == "evil.txt",
            repr((_files._safe_name(".."), _files._safe_name("."), _files._safe_name("../../evil.txt"))),
        )

        class _BigBot:
            async def call_api(self, api, **_kw):
                return {"url": "https://img.invalid/huge.png"} if api == "get_image" else {}

        _orig_ac = _httpx.AsyncClient
        with (
            patch.object(_files, "MAX_BYTES", 10),
            patch.object(_httpx, "AsyncClient", lambda **kw: _orig_ac(
                transport=_httpx.MockTransport(lambda _r: _httpx.Response(200, content=b"0123456789ABCDEF")),
                **{k: v for k, v in kw.items() if k != "transport"},
            )),
        ):
            oversized = await _files.save_image(_BigBot(), SimpleNamespace(data={"file": "f1"}))
        check("files.save_image get_image 回落分支受 MAX_BYTES 限制", oversized is None, str(oversized))


async def test_qq_plugin_branches() -> None:
    from plugins import chat as qq
    from app_core.channel.delivery import DELIVERY_UNKNOWN, is_delivered

    def private(text, *, uid=42, mid=11, media=None):
        event = Mock(spec=qq.PrivateMessageEvent)
        event.user_id, event.message_id, event.reply = uid, mid, None
        event.get_plaintext.return_value = text
        event.message = media or [qq.MessageSegment.text(text)]
        return event

    with (patch.object(qq.chat, "send", new=AsyncMock()) as sent,
          patch.object(qq.core, "stage_inbound", new=AsyncMock(return_value=True)) as stage,
          patch.object(qq, "_add") as add):
        await qq._handle(Mock(spec=qq.GroupMessageEvent))
        await qq._handle(private("/forget raw:1", uid=7))
        check("QQ 群消息和访客命令不进入私聊或主人历史", not add.called and not stage.called and
              all("已处理" not in str(c) for c in sent.await_args_list))
        sent.reset_mock()
        await qq._handle(private("/ping"))
        await qq._handle(private("/help"))
        check("QQ 无运维扩展也能查状态与命令", sent.await_count == 2
              and "/ping" in str(sent.await_args_list[-1])
              and "没认出" not in str(sent.await_args_list), str(sent.await_args_list))
        await qq._handle(private("单独的聊天", uid=7, mid=15))
        stage.return_value = False
        await qq._handle(private("单独的聊天", uid=7, mid=15))
        check("QQ 访客消息独立暂存，同一事件只合并一次",
              stage.await_args.args[:3] == ("private:7", "qq:7", "15") and add.call_count == 1
              and add.call_args.args == ("private:7",))
        stage.return_value = True
        with (patch.object(qq, "_bot", return_value=object()), patch.object(qq, "save_from_segment", return_value=(None, "")),
              patch.object(qq.chat, "finish", new=AsyncMock()) as finish,
              patch.object(qq.core, "persist_inbound", new=AsyncMock()) as persist):
            await qq._handle(private("请读", mid=16, media=[qq.MessageSegment("file", {})]))
            check("QQ 文件拒收结束暂存，重启后不重放", finish.called and persist.await_count == 1
                  and persist.await_args.kwargs["event_ids"] == ("16",)
                  and "文件未读取" in persist.await_args.args[1] and add.call_count == 1)
        sent.reset_mock()
        sent.side_effect = [qq.ActionFailed(retcode=1), {"message_id": 71}]
        receipt = await qq._send_text("引用测试", reply_id="52")
        check("QQ 引用明确失败才重试裸文本", is_delivered(receipt) and sent.await_count == 2
              and "reply" in str(sent.await_args_list[0]) and sent.await_args.args == ("引用测试",))
        sent.reset_mock()
        sent.side_effect = TimeoutError()
        receipt = await qq._send_text("不确定", reply_id="52")
        check("QQ 回执超时不重复发", receipt is DELIVERY_UNKNOWN and sent.await_count == 1)


def test_private_logs() -> None:
    import io
    import runpy
    import nonebot
    from nonebot.log import logger
    from unittest.mock import MagicMock

    output = io.StringIO()
    sink = logger.add(output, format="{message}")
    try:
        with (patch.object(nonebot, "init"), patch.object(nonebot, "load_plugin"),
              patch.object(nonebot, "get_driver", return_value=MagicMock())):
            runpy.run_path(str(CODE / "bot.py"))
        for event in ("message.private.friend", "message.group.normal"):
            logger.opt(colors=True).success(f"<m>OneBot V11 1</m> | [{event}]: Message 5 from 8 PRIVATE_WORDS")
        logger.warning("verify-log-filter-connection")
        check("默认框架日志过滤 QQ 私聊与群聊正文，连接故障仍可排查",
              "PRIVATE_WORDS" not in output.getvalue() and "verify-log-filter-connection" in output.getvalue())
    finally:
        logger.remove(sink)


async def run_all() -> None:
    await test_inbound_turns()
    await test_outbound_voice(TMP_ROOT)
    await test_feishu_plugin_branches(TMP_ROOT)
    await test_qq_plugin_branches()
    test_private_logs()


def main() -> int:
    asyncio.run(run_all())
    return report()


if __name__ == "__main__":
    raise SystemExit(main())
