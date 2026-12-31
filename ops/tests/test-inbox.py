#!/usr/bin/env python3
"""inbox_ext 零命令投递箱与 ops/feishu-alert.py 离线验收。"""
from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from unittest.mock import patch

from harness import OPS, bootstrap, check, report, temp_root

bootstrap()


async def run_checks() -> None:
    from app_core import config, paths, runtime as rt_mod
    from app_core.storage import history
    from app_core.infra import web
    from app_core.runtime import Runtime

    tmp = temp_root("inbox-test-")
    orig_data = paths.DATA
    orig_qdata = paths.QDATA
    orig_rt_db = rt_mod.DB
    orig_hist_db = history.DB
    paths.DATA = tmp
    paths.QDATA = tmp / "qdata"
    paths.QDATA.mkdir(parents=True, exist_ok=True)
    rt_mod.DB = tmp / "chat.db"
    history.DB = tmp / "chat.db"
    (paths.DATA / "persona.json").write_text('{"system_prompt":"test"}', encoding="utf-8")

    cfg = config.load()
    cfg["kernel"]["mode"] = "minimal"
    cfg["admin"]["user_id"] = "42"
    cfg["extensions"]["enabled"] = ["inbox_ext"]
    cfg["extensions"]["config"] = {"inbox_ext": {"mode": "auto", "fetch_url": True, "dir": "inbox"}}

    try:
        rt = Runtime(cfg)
        await rt.init_db()
        try:
            loaded = list(rt.extensions.loaded().keys())
            check("inbox_ext 加载成功且无错误", loaded == ["inbox_ext"] and not rt.extensions.errors(),
                  f"loaded={loaded} errors={rt.extensions.errors()}")
            check("inbox_ext 注册 0 个 LLM 工具", len(rt.extensions.tool_specs()) == 0,
                  rt.extensions.tool_specs())
            inbox = rt.extensions.resolve("inbox")
            check("inbox capability port 已提供", inbox is not None)
            if inbox is None:
                return

            check("URL 文本命中收件箱",
                  inbox.should_capture(text="https://example.com/post", has_images=False,
                                       has_voice=False, has_file=False, is_reply=False))
            check("前缀「收 」命中收件箱",
                  inbox.should_capture(text="收 一个镜头灵感", has_images=False,
                                       has_voice=False, has_file=False, is_reply=False))
            check("图片/语音/文件命中收件箱",
                  all(inbox.should_capture(text="", has_images=i, has_voice=v, has_file=f, is_reply=False)
                      for i, v, f in ((True, False, False), (False, True, False), (False, False, True))))
            check("普通闲聊不拦截",
                  not inbox.should_capture(text="今晚吃什么", has_images=False,
                                           has_voice=False, has_file=False, is_reply=False))
            check("回复消息即使带链接也不拦截",
                  not inbox.should_capture(text="看这个 https://example.com", has_images=False,
                                           has_voice=False, has_file=False, is_reply=True))

            async def _fake_fetch_ok(url: str):
                return "<html><head><title>测试标题</title></head><body><p>" + ("很长的正文内容。" * 40) + "</p></body></html>", url, 200

            with patch.object(web, "fetch", side_effect=_fake_fetch_ok):
                md_ok, msg_ok = await inbox.capture(text="https://example.com/ok", message_id="m1")
            text_ok = md_ok.read_text(encoding="utf-8")
            check("链接抓取生成带 frontmatter 的 Markdown",
                  md_ok.is_file() and 'kind: "link"' in text_ok and "测试标题" in text_ok and "已收入箱" in msg_ok,
                  text_ok[:200])

            with patch.object(web, "fetch") as repeat:
                again, _ = await type(inbox)().capture(text="https://example.com/ok", message_id="m1")
                check("进程重启后同一飞书事件仍只保存一份，不二次访问链接", again == md_ok and not repeat.called)
            try:
                await inbox.capture(image_paths=[str(tmp / "absent.png")], message_id="missing")
            except FileNotFoundError:
                check("附件丢失不能产生空白成功记录", len(inbox.recent()) == 1)
            else:
                check("附件丢失不能产生空白成功记录", False)

            async def _fake_fetch_fail(url: str):
                raise RuntimeError("boom")

            with patch.object(web, "fetch", side_effect=_fake_fetch_fail):
                md_fail, _ = await inbox.capture(text="https://example.com/fail", message_id="m2")
            text_fail = md_fail.read_text(encoding="utf-8")
            check("链接抓取失败优雅降级保存原链接",
                  md_fail.is_file() and "https://example.com/fail" in text_fail and "已记录原始链接" in text_fail,
                  text_fail[:200])

            img_src = tmp / "sample.png"
            img_src.write_bytes(b"\x89PNG\r\n\x1a\nfake")
            md_img, _ = await inbox.capture(image_paths=[str(img_src)], text="参考图", message_id="m3")
            img_text = md_img.read_text(encoding="utf-8")
            assets = list((paths.DATA / "inbox" / "assets").glob("*.png"))
            check("图片复制到 assets/ 并写入相对链接",
                  len(assets) == 1 and f"./assets/{assets[0].name}" in img_text,
                  img_text)

            md_voice, _ = await inbox.capture(voice_text="散步想到一个空镜", message_id="m4")
            check("语音转写保存为 Markdown", "散步想到一个空镜" in md_voice.read_text(encoding="utf-8"))

            file_src = tmp / "memo.txt"
            file_src.write_text("file body", encoding="utf-8")
            md_file, _ = await inbox.capture(file_path=str(file_src), file_name="memo.txt",
                                             file_body="文件摘要正文", message_id="m5")
            file_text = md_file.read_text(encoding="utf-8")
            check("文件复制并写入摘录",
                  "文件摘要正文" in file_text and "./assets/" in file_text, file_text[:200])

            # 守卫必须有测试锁住：路径穿越回落、文件名清洗。没有用例的守卫会在下次重构时消失。
            from extensions.inbox_ext import InboxHandler as _IH, _safe_filename as _sf

            check("inbox dir 配置穿越时回落到 DATA/inbox",
                  _IH(inbox_dir="../../etc").inbox_dir == (paths.DATA / "inbox").resolve(),
                  str(_IH(inbox_dir="../../etc").inbox_dir))
            check("_safe_filename 剥掉目录成分",
                  _sf("../../evil.sh") == "evil.sh" and "/" not in _sf("a/b:c")
                  and "\\" not in _sf("..\\..\\x.png") and _sf("..") == "file",
                  f"{_sf('../../evil.sh')!r} {_sf('a/b:c')!r} {_sf('..')!r}")
            evil_src = tmp / "evil.bin"
            evil_src.write_bytes(b"x")
            md_evil, _ = await inbox.capture(file_path=str(evil_src), file_name="../../escape.sh",
                                             file_body="x", message_id="m6")
            assets_dir = (paths.DATA / "inbox" / "assets").resolve()
            escaped = [p for p in assets_dir.glob("*escape*")]
            check("恶意 file_name 落入 assets/ 而非逃逸目录",
                  len(escaped) == 1 and escaped[0].parent == assets_dir and md_evil.is_file(),
                  [str(p) for p in escaped])

            import os as _os
            import time as _time
            base_ts = _time.time() - 10
            for idx, p in enumerate((md_ok, md_fail, md_img, md_voice, md_file, md_evil)):
                _os.utime(p, (base_ts + idx, base_ts + idx))
            cmd_out = await rt.extensions.dispatch_text("/inbox 3", session="private:42", user_id="42", is_owner=True)
            check("/inbox 命令返回最近条目",
                  cmd_out is not None and "最近 3 条收件箱" in cmd_out and md_file.name in cmd_out,
                  cmd_out)

            # feishu-alert.py dry-run 与 cooldown 检查
            keys_file = tmp / "keys.json"
            chats_file = tmp / "feishu-chats.json"
            state_file = tmp / "alert-state.json"
            keys_file.write_text(json.dumps({"feishu": {"app_id": "cli_test", "app_secret": "sec_test"}}), encoding="utf-8")
            chats_file.write_text(json.dumps({"private:42": "oc_1234567890abcdef"}), encoding="utf-8")
            alert_py = OPS / "feishu-alert.py"

            r1 = subprocess.run(
                [sys.executable, str(alert_py), "--dry-run", "--title", "测试", "--body", "ok",
                 "--keys-file", str(keys_file), "--chats-file", str(chats_file),
                 "--state-file", str(state_file), "--dedup-key", "k1", "--cooldown", "3600"],
                capture_output=True, text=True, encoding="utf-8", check=False,
            )
            check("feishu-alert.py dry-run 通过", r1.returncode == 0 and "DRY_RUN" in r1.stdout, r1.stdout + r1.stderr)

            import time as _time
            state_file.write_text(json.dumps({"k1": _time.time()}), encoding="utf-8")
            r2 = subprocess.run(
                [sys.executable, str(alert_py), "--dry-run", "--title", "测试", "--body", "ok",
                 "--keys-file", str(keys_file), "--chats-file", str(chats_file),
                 "--state-file", str(state_file), "--dedup-key", "k1", "--cooldown", "3600"],
                capture_output=True, text=True, encoding="utf-8", check=False,
            )
            check("feishu-alert.py 冷却去重生效", r2.returncode == 0 and "suppressed" in r2.stdout, r2.stdout + r2.stderr)
        finally:
            await rt.shutdown()
    finally:
        paths.DATA = orig_data
        paths.QDATA = orig_qdata
        rt_mod.DB = orig_rt_db
        history.DB = orig_hist_db


if __name__ == "__main__":
    asyncio.run(run_checks())
    raise SystemExit(report())
