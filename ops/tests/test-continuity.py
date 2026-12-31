"""长期使用的回归检查：窗口、身份、遗忘、快照、重启和人格重载。"""
from __future__ import annotations

import asyncio
import json
import os
import sqlite3
from contextlib import closing

from harness import bootstrap, check, report, temp_root

ROOT = temp_root("continuity-")
os.environ["QQBOT_ROOT"] = str(ROOT)
bootstrap()
from app_core import config, paths
from app_core.engine import Engine, InboundMessage
from app_core.runtime import Runtime
from app_core.storage import forget_policy
from app_core.storage.memory_port import MemoryItem


async def main():
    paths.DATA.mkdir(parents=True, exist_ok=True)
    persona = paths.DATA / "persona.json"
    persona.write_text('{"system_prompt":"original"}', encoding="utf-8")
    cfg = config.load()
    cfg["admin"]["user_id"] = "owner"
    cfg["extensions"].update(enabled=["core_memory", "md_memory", "ops_cmd", "recall_ext"],
                             config={"core_memory": {"auto_correction": False}})
    rt = Runtime(cfg, gateway=object())
    await rt.init_db()
    session = rt.private_session()
    other = "private:visitor"

    def command(text):
        return rt.extensions.dispatch_text(text, session=session, is_owner=True)

    try:
        for i in range(18):
            await rt.remember(session, "user", f"连续对话的第{i}句")
        start = await rt.history(session)
        recent = await rt.history(session, max_items=3)
        check("小窗口查询不推进主对话锚点", len(start) == 18 and recent == start[-3:]
              and await rt.history(session) == start)
        other_id = await rt.remember(other, "user", "另一位访客的留言")
        check("给错消息编号也不会删掉别的会话", "没找到" in await command(f"/forget raw:{other_id}")
              and len(await rt.history(other)) == 1)
        check("传入错误主人标志时再按会话核对权限",
              "只有主人" in await rt.extensions.dispatch_text("/coremem", session=other, is_owner=True))
        check("编号格式错误不会被当成禁提词", "用法" in await command("/forget raw:x")
              and not forget_policy.records())
        mid = await rt.remember(session, "user", "河边的画室在暑假重新开放了")
        check("可查询真实编号", f"#{mid} " in await command("/forget find:画室"))
        mem = rt._memory_port()
        ref = await mem.remember(MemoryItem("fact", "艺术空间开门了", payload={"source_msg_ids": [mid]}))
        unrelated = await mem.remember(MemoryItem("fact", "保留的书单"))
        snapshot = await rt.extensions.state_operation("export")
        with closing(sqlite3.connect(paths.CHAT_DB)) as db, closing(sqlite3.connect(ROOT / "old.db")) as old:
            db.backup(old)
        # 直接走 Engine 会先持有本会话锁，命令不能二次等待同一把锁。
        out = await asyncio.wait_for(Engine(rt).handle(InboundMessage(session, f"/forget raw:{mid}")), 3)
        check("引擎可执行遗忘，索引也已清理", "已处理" in "".join(out.chunks)
              and not await rt.search_history(session, "画室"))
        check("按原话编号级联清除改写笔记", not await mem.recall("艺术空间"))
        await rt.extensions.state_operation("restore", snapshot)
        restored = await rt.extensions.state_operation("export")
        check("旧快照不能复活关联笔记，无关笔记保留", ref not in str(restored)
              and unrelated in str(restored))
        await command("/corrections add 不聊薄荷花的事情")
        await command("/forget mute:薄荷花")
        check("禁提覆盖转述、图注和相处规则", forget_policy.is_suppressed(text="他说薄荷花还不错")
              and forget_policy.is_suppressed(text="照片｜图注：薄荷花")
              and "薄荷花" not in await command("/corrections"))
        persona.write_text('{"system_prompt": [1]}', encoding="utf-8")
        check("坏人格重载保持上一版", "未载入" in await command("/reload_persona")
              and rt.persona_for(session)["system_prompt"] == "original")
        persona.write_text('{"system_prompt":"fixed"}', encoding="utf-8")
        check("修正后可重新加载", "已重载" in await command("/reload_persona")
              and rt.persona_for(session)["system_prompt"] == "fixed")
        await command("/forget mute:重启后也不要提")
        ledger = paths.QDATA / "forgotten.jsonl"
        raw = ledger.read_bytes().splitlines()
        check("删除原话只留下比对信息", "画室" not in ledger.read_text("utf-8"))
        ledger.write_bytes(b"\n".join([raw[0], b"{bad line", *raw[1:]]) + b"\n")
        old = ROOT / "old.db"
        forget_policy.reconcile_sync(chat_db=old, file_path=ledger)
        with closing(sqlite3.connect(old)) as db, db:
            check("旧库恢复重放原话删除", not db.execute("SELECT 1 FROM messages WHERE id=?", (mid,)).fetchone())
            check("清单单行损坏不吞后续记录", forget_policy.is_suppressed(text="重启后也不要提", db_path=old))
            db.execute("INSERT INTO messages VALUES(?,?,'user',?,123)", (mid, other, "无关的新访客原话"))
        forget_policy.reconcile_sync(chat_db=old, file_path=ledger)
        with closing(sqlite3.connect(old)) as db:
            row = db.execute("SELECT content FROM messages WHERE id=?", (mid,)).fetchone()
        check("旧库已复用的编号按身份区分，不误删也不屏蔽",
              row and not forget_policy.is_suppressed(msg_ids=[mid], text=row[0], db_path=old))
        check("保留损坏行供人工恢复", b"bad line" in ledger.read_bytes())
        check("合法遗忘记录未重复", len({json.loads(x)["id"] for x in ledger.read_bytes().splitlines()
                                    if b"bad line" not in x}) == 3)
    finally:
        await rt.shutdown()
    return report()


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
