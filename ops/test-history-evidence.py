"""历史原话、状态、引用和媒体证据回归。"""
from __future__ import annotations

import asyncio
import time
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import aiosqlite
from harness import bootstrap, check, report, temp_root

bootstrap()
from companion_core import EngineConfig, create_application


async def main():
    app = create_application(EngineConfig(temp_root("history-evidence-")))
    await app.start()
    from app_core import config, history, recall_context, turn_journal
    from app_core.chat_turn_base import Turn
    from app_core.delivery import DELIVERY_UNKNOWN, Receipt

    core = app.core
    core.admin_uid = "owner"
    owner = "private:owner"
    now = datetime.now().replace(hour=15).timestamp()
    yesterday = now - timedelta(days=1).total_seconds()

    async def add(session, role, text, ts):
        async with aiosqlite.connect(history.DB) as db:
            cur = await db.execute(
                "INSERT INTO messages(session,role,content,ts) VALUES(?,?,?,?)",
                (session, role, text, ts))
            await db.commit()
            return cur.lastrowid

    await add(owner, "assistant", "海报交付可以考虑周四。", yesterday)
    decided = await add(owner, "user", "海报交付就定周五。", yesterday + 15)
    revised = await add(owner, "user", "海报交付改到周一。", now - 1800)
    await add(owner, "user", "海报交付可以再改到周二吗？", now - 1200)
    foreign = await add("private:visitor", "user", "海报交付已取消。", now - 100)
    inbound = await add(owner, "user", "海报交付最后定了什么时候？", now)

    async def lookup(text, kind="past", **kw):
        args = dict(before=inbound, reference=None, semantic=set(), now=now)
        return await core.history_evidence(owner, text, kind, **(args | kw))

    result = await lookup("海报交付最后定了什么时候？")
    check("采用同一事项最新明确变更，不把提议当决定",
          result.state_id == revised and foreign not in result.candidates)
    check("本轮原话不会作为历史证据回流", inbound not in result.candidates)
    result = await lookup("昨天海报交付怎么定的？")
    check("按提问日期命中当时结论", decided in {x.id for x in result.messages}
          and revised not in result.candidates)
    result = await lookup("以前说的宣传物料怎么交", semantic={decided,foreign})
    check("同义回问可沿语义锚点找到原话，且不跨会话", decided in result.candidates
          and foreign not in {x.id for x in result.messages})
    guest = await core.history_evidence("private:visitor", "海报交付", "past",
                                        before=0, reference=None, semantic={decided}, now=now)
    check("访客不会触发主人历史取证", not guest.messages)

    await core.record_delivery(owner, "选项一是海报，选项二是传单。",
                               references=(("feishu:history-test", "选项一是海报，选项二是传单。"),))
    result = await lookup("按第二个来", "reference", before=0, reference="feishu:history-test")
    check("平台回复引用可定位机器人实际送达的消息",
          any("选项二是传单" in x.text for x in result.messages))

    from app_core import files
    files.SAVE_DIR.mkdir(parents=True, exist_ok=True)
    picture = Path(files.SAVE_DIR) / "test-image.jpg"
    picture.write_bytes(b"test")
    img = await add(owner, "user", "海报原型截图｜图注：红框是预留二维码。", now + 30)
    await core.save_image_references(owner, img, {"qq:old-image": [str(picture)]}, window="qq:owner-chat")
    result = await lookup("之前发过的海报截图", before=0)
    check("历史图注可定位原图", img in result.candidates
          and await core.history_evidence_images(owner, img) == [str(picture)])
    check("同一窗口可接续未答图片，其他窗口不自动带图",
          await core.trailing_unanswered_images(owner, 86400, window="qq:owner-chat") == [str(picture)]
          and not await core.trailing_unanswered_images(owner, window="feishu:owner-chat")
          and not await core.history_evidence_images(owner, img, window="feishu:owner-chat")
          and not await core.recalled_image(owner, "qq:old-image", window="qq:other-chat"))
    picture.unlink()
    check("图过期后仍保留原话及图注，不提供失效路径",
          not await core.history_evidence_images(owner, img)
          and any("图注" in item.text for item in result.messages))

    async with aiosqlite.connect(history.DB) as db:
        await db.execute("DELETE FROM messages WHERE id=?", (img,))
        await db.commit()
    result = await lookup("之前发过的海报截图", before=0, semantic={img})
    check("原消息删除后旧语义指针不会恢复其原话", img not in result.candidates)
    row_id = await core.persist_inbound(owner, "两条聚合输入", window="qq:owner-chat",
                                       event_ids=("evt-a", "evt-b"), turn_id="test-turn")
    check("聚合历史与两条平台事件一起落库",
          row_id > 0 and await core.inbound_recorded("qq:owner-chat", "evt-a")
          and await core.inbound_recorded("qq:owner-chat", "evt-b")
          and not await core.inbound_recorded("feishu:owner-chat", "evt-a"))
    await turn_journal.start("journal-test", owner, "qq:owner-chat")

    async def send(value):
        return value

    await turn_journal.deliver("journal-test", "text", lambda: send(Receipt("qq", "42")))
    delivery_id = await core.record_delivery(owner, "账本回执示例",
                                             references=(("qq:42", "账本回执示例"),),
                                             turn_id="journal-test")
    await turn_journal.deliver("journal-test", "text", lambda: send(DELIVERY_UNKNOWN))
    await turn_journal.begin_effect("journal-test", "image")
    async with aiosqlite.connect(history.DB) as db:
        await turn_journal.recover(db)
        cur = await db.execute(
            "SELECT status,reference FROM turn_effects WHERE turn_id=? ORDER BY id", ("journal-test",))
        effects = await cur.fetchall()
        cur = await db.execute("SELECT status FROM turn_records WHERE id=?", ("journal-test",))
        state = await cur.fetchone()
        cur = await db.execute("SELECT turn_id FROM turn_deliveries WHERE message_id=?", (delivery_id,))
        projection = await cur.fetchone()
        await db.commit()
    check("中断收尾保留确认回执和未知发送，兼容历史仍可读取",
          effects == [("delivered", "qq:42"), ("unknown", ""), ("unknown", "")]
          and state == ("interrupted",)
          and projection == ("journal-test",)
          and any(item["content"] == "两条聚合输入" for item in await core.history(owner)))

    other = "private:restart"
    window = "qq:restart"
    check("聚合前先保存原话，同一事件只接受一次",
          await core.stage_inbound(other, window, "queued", "我还没说完", media="图片")
          and not await core.stage_inbound(other, window, "queued", "重复事件"))
    await core.stage_inbound(other, window, "projected", "已经聚合")
    await core.persist_inbound(other, "已经聚合", window=window, event_ids=("projected",), turn_id="persisted")
    await turn_journal.start("interrupted-reply", other, window)
    await turn_journal.deliver("interrupted-reply", "text",
                              lambda: send(Receipt("qq", "confirmed", "实际收到的正文")), text="发送前正文")
    await turn_journal.deliver("interrupted-reply", "text", lambda: send(True), text="无平台编号也已确认")
    await turn_journal.deliver("interrupted-reply", "text", lambda: send(DELIVERY_UNKNOWN),
                              text="送达未知的正文")
    partial = "private:partial"
    await turn_journal.start("partially-projected", partial, "qq:partial")
    await turn_journal.deliver("partially-projected", "text",
                              lambda: send(Receipt("qq", "ack-a")), text="已入账的第一段")
    await turn_journal.deliver("partially-projected", "text",
                              lambda: send(Receipt("qq", "ack-b")), text="待补记的第二段")
    await core.record_delivery(partial, "已入账的第一段", references=(("qq:ack-a", "已入账的第一段"),))
    await core.init_db()
    await core.init_db()
    contents = [item["content"] for item in await core.history(other)]
    check("重启恢复原话与已确认正文，各只入账一次",
          contents.count("已经聚合") == 1
          and contents.count("我还没说完\n[重启前收到图片，内容未处理]") == 1
          and contents.count("实际收到的正文无平台编号也已确认") == 1
          and all("送达未知的正文" not in text for text in contents)
          and not await core.stage_inbound(other, window, "queued", "旧平台重投"), str(contents))
    check("已有一段旧回执时仍补记同轮其余段落",
          [item["content"] for item in await core.history(partial)] == ["已入账的第一段", "待补记的第二段"])
    turn = Turn(owner, "昨天海报交付怎么定的？", [], None, True, "test", 0)
    turn.t0 = time.perf_counter()
    with patch.object(config, "load", return_value={"context": {"history_evidence": "shadow"}}):
        await core._prepare_history_evidence(turn, None)
    check("影子开关不向回答注入历史原话", not turn.history_evidence_block)
    check("普通闲聊走快路径", not recall_context.classify("今天心情不错", None))
    check("顺口陈述历史不自动查，明确回问仍能查",
          not recall_context.classify("之前用过这个版本", None)
          and recall_context.classify("之前用的哪个版本", None) == "past")
    await app.stop()
    return report()


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
