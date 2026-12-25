"""Real OneBot v11 forward-WS E2E test with genuine nanobot NapcatChannel."""
from __future__ import annotations

import asyncio
import base64
import json
import os
import socket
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

# 1x1 valid PNG
TINY_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+X2eoAAAAASUVORK5CYII="
)


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


async def _wait_until(pred, timeout: float = 6.0, step: float = 0.02) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not pred():
        if loop.time() >= deadline:
            raise AssertionError("timed out waiting for condition")
        await asyncio.sleep(step)


def _sent_text(params: dict[str, Any]) -> str:
    segs = params.get("message") or []
    return "".join(
        str((s.get("data") or {}).get("text") or "")
        for s in segs
        if isinstance(s, dict) and s.get("type") == "text"
    )


def _sent_images(params: dict[str, Any]) -> list[str]:
    segs = params.get("message") or []
    return [
        str((s.get("data") or {}).get("file") or "")
        for s in segs
        if isinstance(s, dict) and s.get("type") == "image"
    ]


async def run_all(root: Path) -> None:
    os.environ["QQBOT_ROOT"] = str(root)
    os.environ["QQBOT_EXTENSIONS_DIR"] = str(CODE / "extensions")

    from aiohttp import web
    from websockets.asyncio.server import serve as ws_serve

    from nanobot.security.network import configure_ssrf_whitelist

    from adapters.nanobot import NanobotBridge, NanobotChannelAdapter
    from app_core import config, paths
    from app_core.delivery import Receipt
    from app_core.message import Part
    from companion_core.factory import create_application

    paths.DATA.mkdir(parents=True, exist_ok=True)
    paths.KEYS.parent.mkdir(parents=True, exist_ok=True)
    test_token = "local-ws-secret-token"
    paths.KEYS.write_text(
        json.dumps({"nanobot_napcat": {"access_token": test_token}}),
        encoding="utf-8",
    )
    (paths.DATA / "persona.json").write_text('{"system_prompt":"owner-qq"}', encoding="utf-8")
    (paths.DATA / "persona-stranger.json").write_text('{"system_prompt":"stranger-whale"}', encoding="utf-8")

    # Local image HTTP server
    async def handle_pic(_req):
        return web.Response(body=TINY_PNG, content_type="image/png")

    img_app = web.Application()
    img_app.router.add_get("/pic.png", handle_pic)
    img_runner = web.AppRunner(img_app)
    await img_runner.setup()
    http_port = _free_port()
    img_site = web.TCPSite(img_runner, "127.0.0.1", http_port)
    await img_site.start()

    # Local OneBot v11 forward-WS server (emulates NapCat)
    ws_port = _free_port()
    state: dict[str, Any] = {
        "auth_headers": [],
        "actions": [],
        "sent_msgs": [],
        "get_msg_calls": [],
        "active_ws": None,
        "next_mid": 9001,
        "drop_on_text": None,
    }
    connected = asyncio.Event()

    async def ws_handler(ws):
        auth = ws.request.headers.get("Authorization", "")
        state["auth_headers"].append(auth)
        if auth != f"Bearer {test_token}":
            await ws.close(code=1008, reason="unauthorized")
            return
        state["active_ws"] = ws
        connected.set()
        try:
            async for raw in ws:
                frame = json.loads(raw)
                action = frame.get("action")
                params = frame.get("params") or {}
                echo = frame.get("echo")
                state["actions"].append((action, params))
                if action == "get_login_info":
                    await ws.send(json.dumps({
                        "status": "ok", "retcode": 0, "echo": echo,
                        "data": {"user_id": 10000, "nickname": "MockBot"},
                    }))
                elif action == "get_msg":
                    state["get_msg_calls"].append(params.get("message_id"))
                    await ws.send(json.dumps({
                        "status": "ok", "retcode": 0, "echo": echo,
                        "data": {
                            "message_id": params.get("message_id"),
                            "message": [{"type": "text", "data": {"text": "旧消息核心结论"}}],
                        },
                    }))
                elif action == "send_msg":
                    text = _sent_text(params)
                    imgs = _sent_images(params)
                    state["sent_msgs"].append({"text": text, "images": imgs, "params": params})
                    if state["drop_on_text"] and text == state["drop_on_text"]:
                        # 模拟网络黑洞：不回 echo 直接断连，触发 DELIVERY_UNKNOWN
                        await ws.close()
                        return
                    mid = state["next_mid"]
                    state["next_mid"] += 1
                    await ws.send(json.dumps({
                        "status": "ok", "retcode": 0, "echo": echo,
                        "data": {"message_id": mid},
                    }))
        finally:
            if state["active_ws"] is ws:
                state["active_ws"] = None

    async def push_msg(message_id: int, user_id: int, segments: list[dict], *, message_type: str = "private", group_id: int | None = None):
        ws = state["active_ws"]
        assert ws is not None, "no active ws connection"
        payload: dict[str, Any] = {
            "self_id": 10000,
            "post_type": "message",
            "message_type": message_type,
            "message_id": message_id,
            "user_id": user_id,
            "message": segments,
            "sender": {"user_id": user_id, "nickname": f"u{user_id}"},
        }
        if group_id is not None:
            payload["group_id"] = group_id
        await ws.send(json.dumps(payload, ensure_ascii=False))

    configure_ssrf_whitelist(["127.0.0.1/32"])
    ws_server = await ws_serve(ws_handler, "127.0.0.1", ws_port)
    try:
        cfg = config.load()
        cfg["kernel"]["mode"] = "minimal"
        cfg["extensions"]["enabled"] = []
        cfg["admin"]["user_id"] = "42"
        cfg["llm"]["vision_model"] = "vision-qq-test"
        cfg["chat"]["text_settle_seconds"] = 1.5
        cfg["chat"]["media_settle_seconds"] = 0.25
        cfg["chat"]["media_only_settle_seconds"] = 0.35
        cfg["nanobot_channels"] = {
            "max_text_chars": 4000,
            "owner_identities": [],
            "channels": {
                "napcat": {
                    "enabled": True,
                    "ws_url": f"ws://127.0.0.1:{ws_port}",
                    "access_token": "",  # 空占位，验证从 keys.json 覆盖读取
                },
            },
        }

        with patch.object(config, "load", return_value=cfg):
            # 脱敏自检不应泄露任何 token 原文
            diag = NanobotBridge.diagnose_config(cfg)
            diag_text = "\n".join(diag)
            assert "已配置(来自keys.json)" in diag_text, diag_text
            assert test_token not in diag_text, "secret leaked in diagnose_config"

            app = create_application()
            bridge = NanobotBridge(app, cfg)
            napcat_ch = bridge.channels["napcat"]
            media_root = paths.DATA / "nanobot" / "media" / "napcat"
            assert napcat_ch._media_root == media_root, (napcat_ch._media_root, media_root)

            calls: list[dict[str, Any]] = []
            handler_override: Any = None

            async def fake_stream(messages, tools, on_text, **kw):
                calls.append({"messages": messages, "model": kw.get("model")})
                if handler_override is not None:
                    return await handler_override(messages, on_text, **kw)
                text = "第一段\n\n第二段"
                await on_text("第一段\n\n")
                await asyncio.sleep(0.04)
                await on_text("第二段")
                return {"content": text}

            async def fake_complete(messages, tools=None, **kw):
                calls.append({"messages": messages, "model": kw.get("model")})
                return {"content": "收到"}

            app.core.llm.stream = fake_stream
            app.core.llm.complete = fake_complete

            await bridge.start()
            try:
                # 1. 正向 WS 握手 + keys.json access_token 鉴权
                await asyncio.wait_for(connected.wait(), timeout=5.0)
                await _wait_until(lambda: any(a == "get_login_info" for a, _ in state["actions"]))
                assert state["auth_headers"][0] == f"Bearer {test_token}", state["auth_headers"]
                print("PASS 1/7 forward WS handshake & keys.json access_token auth")

                # 2. 真实私聊 + \n\n 多气泡 + delivery_refs 真实 napcat:<mid> 入库
                await push_msg(1001, 42, [{"type": "text", "data": {"text": "你好"}}])
                await _wait_until(lambda: len(state["sent_msgs"]) == 2, timeout=6.0)
                assert [m["text"] for m in state["sent_msgs"]] == ["第一段", "第二段"]

                def _refs():
                    with closing(sqlite3.connect(paths.CHAT_DB)) as db:
                        return {
                            r[0] for r in db.execute(
                                "SELECT platform_ref FROM delivery_refs WHERE session='private:42'"
                            ).fetchall()
                        }

                await _wait_until(lambda: {"napcat:9001", "napcat:9002"}.issubset(_refs()), timeout=4.0)
                print("PASS 2/7 multi-bubble delivery & real napcat:<mid> receipts persisted")

                # 3. 真实引用消息自动 get_msg 拉取原文
                state["sent_msgs"].clear()

                async def single_reply(messages, on_text, **kw):
                    await on_text("展开讲讲")
                    return {"content": "展开讲讲"}

                handler_override = single_reply
                await push_msg(1002, 42, [
                    {"type": "reply", "data": {"id": "9001"}},
                    {"type": "text", "data": {"text": "再展开讲讲"}},
                ])
                await _wait_until(lambda: len(state["sent_msgs"]) == 1, timeout=6.0)
                assert 9001 in state["get_msg_calls"], state["get_msg_calls"]
                assert sum(1 for m in calls[-1]["messages"] if m["role"] == "system") == 1, calls[-1]["messages"]
                user_text = calls[-1]["messages"][-1]["content"]
                assert "引用前文：旧消息核心结论" in user_text, user_text
                assert user_text.endswith("\n\n再展开讲讲"), user_text
                print("PASS 3/7 quoted message fetched via get_msg into dynamic tail")

                # 4. 真实收图下载 -> vision_model + 本地发图 base64:// 回执
                state["sent_msgs"].clear()
                await push_msg(1003, 42, [
                    {"type": "image", "data": {"url": f"http://127.0.0.1:{http_port}/pic.png", "file": "pic.png"}},
                    {"type": "text", "data": {"text": "看这张图"}},
                ])
                await _wait_until(lambda: len(state["sent_msgs"]) == 1, timeout=6.0)
                assert (media_root / "pic.png").is_file()
                assert calls[-1]["model"] == "vision-qq-test", calls[-1]["model"]
                user_msg = calls[-1]["messages"][-1]["content"]
                assert isinstance(user_msg, list) and user_msg[1]["image_url"]["url"].startswith("data:image/png;base64,")

                state["sent_msgs"].clear()
                local_img = root / "out.png"
                local_img.write_bytes(TINY_PNG)
                adapter = NanobotChannelAdapter(
                    napcat_ch,
                    "private:42",
                    send_lock=bridge._send_locks.setdefault("napcat", asyncio.Lock()),
                )
                img_res = await adapter.send_part("private:42", Part("image", str(local_img)))
                assert isinstance(img_res, Receipt) and img_res.platform == "napcat" and img_res.message_id, img_res
                assert state["sent_msgs"][0]["images"][0].startswith("base64://")
                print("PASS 4/7 inbound HTTP image -> vision_model & outbound base64:// image receipt")

                # 5. 真实 WS 连发聚包 + 发送中补发抢占 (supersede)
                state["sent_msgs"].clear()
                calls_before = len(calls)
                await push_msg(1004, 42, [{"type": "text", "data": {"text": "等我一下我还没说完"}}])
                await asyncio.sleep(0.08)
                await push_msg(1005, 42, [{"type": "text", "data": {"text": "就是这个意思"}}])
                await _wait_until(lambda: len(state["sent_msgs"]) == 1, timeout=6.0)
                assert len(calls) == calls_before + 1, f"expected 1 merged call, got {len(calls) - calls_before}"

                state["sent_msgs"].clear()
                first_entered = asyncio.Event()
                first_cancelled = asyncio.Event()
                turn_no = 0

                async def supersede_llm(messages, on_text, **kw):
                    nonlocal turn_no
                    turn_no += 1
                    if turn_no == 1:
                        first_entered.set()
                        try:
                            await asyncio.sleep(5.0)
                        except asyncio.CancelledError:
                            first_cancelled.set()
                            raise
                        return {"content": "旧回复"}
                    await on_text("新补充回复")
                    return {"content": "新补充回复"}

                handler_override = supersede_llm
                await push_msg(1006, 42, [{"type": "text", "data": {"text": "先问一句"}}])
                await asyncio.wait_for(first_entered.wait(), timeout=4.0)
                await push_msg(1007, 42, [{"type": "text", "data": {"text": "再补一句条件"}}])
                await asyncio.wait_for(first_cancelled.wait(), timeout=4.0)
                await _wait_until(lambda: len(state["sent_msgs"]) == 1, timeout=6.0)
                assert [m["text"] for m in state["sent_msgs"]] == ["新补充回复"]
                print("PASS 5/7 WS burst batching & mid-flight supersede")

                # 6. 群聊过滤 + 陌生人隔离 + /forget 不入历史
                state["sent_msgs"].clear()
                handler_override = single_reply
                calls_before = len(calls)
                await push_msg(1008, 42, [{"type": "text", "data": {"text": "群里说话"}}], message_type="group", group_id=888)
                await asyncio.sleep(0.3)
                assert len(calls) == calls_before and state["sent_msgs"] == []

                with closing(sqlite3.connect(paths.CHAT_DB)) as db:
                    before_cnt = db.execute("SELECT count(*) FROM messages").fetchone()[0]
                await push_msg(1009, 999, [{"type": "text", "data": {"text": "你好陌生人"}}])
                await _wait_until(lambda: len(state["sent_msgs"]) == 1, timeout=6.0)
                assert "stranger-whale" in calls[-1]["messages"][0]["content"]
                assert "owner-qq" not in calls[-1]["messages"][0]["content"]

                state["sent_msgs"].clear()
                await push_msg(1010, 42, [{"type": "text", "data": {"text": "/forget mute:敏感测试词"}}])
                await _wait_until(lambda: len(state["sent_msgs"]) == 1, timeout=6.0)
                assert "已处理" in state["sent_msgs"][0]["text"]
                with closing(sqlite3.connect(paths.CHAT_DB)) as db:
                    leaks = db.execute(
                        "SELECT count(*) FROM messages WHERE content LIKE '%/forget%' OR content LIKE '%已处理%'"
                    ).fetchone()[0]
                    after_cnt = db.execute("SELECT count(*) FROM messages").fetchone()[0]
                assert leaks == 0, leaks
                assert after_cnt == before_cnt + 2, (before_cnt, after_cnt)
                print("PASS 6/7 group filter, stranger isolation & /forget excluded from history")

                # 7. 真实 WS 断连 -> DELIVERY_UNKNOWN 防重发防污染
                state["sent_msgs"].clear()
                state["drop_on_text"] = "断连未知文本"

                async def drop_llm(messages, on_text, **kw):
                    await on_text("断连未知文本")
                    return {"content": "断连未知文本"}

                handler_override = drop_llm
                await push_msg(1011, 42, [{"type": "text", "data": {"text": "测试断连"}}])
                await _wait_until(lambda: len(state["sent_msgs"]) == 1, timeout=6.0)
                await asyncio.sleep(0.4)
                drops = [m for m in state["sent_msgs"] if m["text"] == "断连未知文本"]
                assert len(drops) == 1, f"DELIVERY_UNKNOWN must not retry, got {len(drops)}"
                with closing(sqlite3.connect(paths.CHAT_DB)) as db:
                    bad = db.execute(
                        "SELECT count(*) FROM messages WHERE content LIKE '%断连未知文本%'"
                    ).fetchone()[0]
                assert bad == 0, f"unconfirmed text leaked into chat.db ({bad})"
                print("PASS 7/7 real WS disconnect mapped to DELIVERY_UNKNOWN without retry or DB leak")
            finally:
                await bridge.stop()
    finally:
        configure_ssrf_whitelist([])
        ws_server.close()
        await ws_server.wait_closed()
        await img_runner.cleanup()


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="napcat-ws-test-") as tmp:
        asyncio.run(run_all(Path(tmp)))
    print("ALL 7 REAL NAPCAT WS E2E SCENARIOS PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
