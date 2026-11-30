#!/usr/bin/env python3
"""内核大改全链路验收：统一证据与体感、分级遗忘与学习溯源、媒体/非文字故障恢复、换档与带数据回滚。"""
from __future__ import annotations

import asyncio
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import zipfile
from types import SimpleNamespace
from unittest.mock import patch

import aiosqlite
from harness import bootstrap, check, report, temp_root

bootstrap()
from companion_core import EngineConfig, create_application  # noqa: E402


def _load_ops_module(name: str, filename: str):
    ops_dir = Path(__file__).resolve().parent
    spec = importlib.util.spec_from_file_location(name, ops_dir / filename)
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)
    return mod


async def _suite_evidence_and_feel(app) -> None:
    from app_core import evidence, forget_policy, grounding, history, proactive_runtime, recall_context, round_timing, runner, turn_journal
    from app_core.delivery import Capability, Receipt
    from app_core.engine import Engine, InboundMessage

    core = app.core
    core.admin_uid = "owner"
    core.memory.dim = max(4, core.memory.dim or 4)
    core.memory.embed = lambda texts: asyncio.sleep(0, result=[[0.25] * core.memory.dim for _ in texts])
    owner = "private:owner"
    now = time.time()

    async with aiosqlite.connect(history.DB) as db:
        c1 = await db.execute(
            "INSERT INTO messages(session,role,content,ts) VALUES(?,?,?,?)",
            (owner, "user", "团建聚餐先定在周四晚上。", now - 7200),
        )
        old_mid = int(c1.lastrowid)
        c2 = await db.execute(
            "INSERT INTO messages(session,role,content,ts) VALUES(?,?,?,?)",
            (owner, "user", "团建聚餐改到周六中午了。", now - 600),
        )
        new_mid = int(c2.lastrowid)
        c3 = await db.execute(
            "INSERT INTO messages(session,role,content,ts) VALUES(?,?,?,?)",
            (owner, "user", "这是一条稍后会被删掉的原话", now - 300),
        )
        gone_mid = int(c3.lastrowid)
        await db.execute("DELETE FROM messages WHERE id=?", (gone_mid,))
        await db.commit()

    await core.record_delivery(
        owner, "我猜你最近在看编译器方向？",
        references=(("qq:bot-msg-1", "我猜你最近在看编译器方向？"),),
    )
    await core.persist_inbound(
        owner, "我其实一直在做分布式存储。",
        window="qq:owner", event_ids=("u-msg-1",), turn_id="t-init",
    )
    check("平台引用可区分机器人前文与用户原话",
          await core.resolve_reference_speaker(owner, "qq:bot-msg-1") == "assistant"
          and await core.resolve_reference_speaker(owner, "qq:u-msg-1") == "user"
          and await core.resolve_reference_speaker(owner, "qq:stranger-99") == "")

    hist_msgs = (
        recall_context.Message(old_mid, "user", "团建聚餐先定在周四晚上。", now - 7200),
        recall_context.Message(new_mid, "user", "团建聚餐改到周六中午了。", now - 600),
    )
    existing_ids = await core.existing_message_ids([old_mid, new_mid, gone_mid], session=owner)
    bundle = evidence.select_evidence(
        turn_window="qq:owner",
        quote_text="我猜你最近在看编译器方向？",
        quote_speaker="assistant",
        quote_ref="qq:bot-msg-1",
        history_messages=hist_msgs,
        state_id=new_mid,
        caption_text="菜单：1. 拿铁 2. 美式",
        prior_images=[
            {"id": 101, "content": "窗口A截图", "ts": now - 100, "window": "qq:owner"},
            {"id": 102, "content": "飞书窗口截图", "ts": now - 90, "window": "feishu:chat1"},
        ],
        memories=[
            {"doc_id": "m-stale", "type": "fact", "text": "团建聚餐定在周四晚上", "source_msg_ids": [str(old_mid)]},
            {"doc_id": "m-gone", "type": "fact", "text": "某条失去原话的旧记忆", "source_msg_ids": [str(gone_mid)]},
            {"doc_id": "m-valid", "type": "fact", "text": "他习惯喝冰美式", "source_msg_ids": [str(new_mid)]},
        ],
        existing_msg_ids=existing_ids,
        search_blocks=[(0, "【本轮搜索】示例结果")],
        suppressed_fn=forget_policy.is_suppressed,
        now=now,
    )
    by_ref = {it.ref: it for it in bundle.items}
    check("统一证据：旧状态记忆让位于较新用户变更，且保留拒绝理由",
          by_ref["m-stale"].accepted is False and by_ref["m-stale"].reason == f"superseded_by_msg:{new_mid}")
    check("统一证据：原话已删的派生记忆不注入",
          by_ref["m-gone"].accepted is False and by_ref["m-gone"].reason == "source_deleted"
          and [m["doc_id"] for m in bundle.memories] == ["m-valid"])
    check("统一证据：跨窗口历史图片自动隔离，已核实引用标明说话人",
          len(bundle.prior_images) == 1 and bundle.prior_images[0]["id"] == 101
          and by_ref["msg:102"].accepted is False and by_ref["msg:102"].reason == "window_mismatch"
          and by_ref["qq:bot-msg-1"].reason == "verified_quote:assistant")

    # 四组交流体感回归：好奇心（说话归属）、模型菜单（同窗图文指代）、难受（情绪轻接）、调侃（不掉书袋）
    captured_prompts: list[tuple[str, list[dict]]] = []
    llm_calls = {"n": 0}

    async def fake_complete(msgs, tools_arg=None, **kw):
        llm_calls["n"] += 1
        captured_prompts.append(("complete", msgs))
        return {"content": "嗯，先歇会儿。", "tool_calls": []}

    async def fake_stream(msgs, tools_arg=None, cb=None, **kw):
        llm_calls["n"] += 1
        captured_prompts.append(("stream", msgs))
        text = "接住啦。"
        if cb:
            await cb(text)
        return {"content": text, "tool_calls": []}

    core.complete_raw = fake_complete
    core._stream_raw = fake_stream
    core.complete_summary = lambda *a, **k: asyncio.sleep(
        0, result='{"summary":"常规对话记录","topics":["日常"],"key_facts":["测试"],"digest":"日常对话的测试滚动纪要占位文本内容"}',
    )

    # 1) 好奇心：机器人先前的猜测不能当成用户亲口说过的话
    await core.reply(
        owner, "不对，你刚才为什么觉得我看编译器？",
        reply_to="qq:bot-msg-1", quote_text="我猜你最近在看编译器方向？",
        window="qq:owner",
    )
    curiosity_msgs = captured_prompts[-1][1]
    curiosity_all = "\n".join(str(m.get("content") or "") for m in curiosity_msgs)
    check("体感·好奇心：核实机器人前文引用并标记旧判断待重核",
          "已核实机器人前文" in curiosity_all and "助手刚才的说法（待重新核对）" in curiosity_all)

    # 2) 模型菜单：同窗口图文编号选择与跨窗口隔离
    from app_core import files
    files.SAVE_DIR.mkdir(parents=True, exist_ok=True)
    menu_img = files.SAVE_DIR / "menu-models.jpg"
    menu_img.write_bytes(b"fake-jpeg")
    menu_mid = await core.persist_inbound(
        owner, "1. Hydrogen\n2. Argon\n3. Carbon｜图注：模型菜单截图",
        window="qq:menu-win", event_ids=("menu-1",), turn_id="t-menu",
    )
    await core.save_image_references(owner, menu_mid, {"qq:menu-1": [str(menu_img)]}, window="qq:menu-win")
    await core.reply(owner, "我的排序是 312", window="qq:menu-win")
    menu_all = "\n".join(str(m.get("content") or "") for m in captured_prompts[-1][1])
    check("体感·模型菜单：同窗口编号排序与选项精确绑定",
          "Carbon" in menu_all and "Hydrogen" in menu_all and "312" in menu_all)

    # 3) 难受 & 4) 调侃：轻接，不触发历史回查/搜索说教，且单次调用低延迟送达
    class DummyChannel:
        forms = {"text", "image", "voice"}
        defer_text = False

        def __init__(self):
            self.sent: list[str] = []

        async def send_text(self, session: str, text: str):
            self.sent.append(text)
            return Receipt("qq", f"m-{len(self.sent)}", text)

        async def send_part(self, session: str, part):
            self.sent.append(str(part.content))
            return Receipt("qq", f"p-{len(self.sent)}", str(part.content))

        async def typing(self, session: str, on: bool) -> None:
            return None

    for label, utter in (("难受", "今天真的好难受，什么都不想动"),
                         ("调侃", "哈哈你这算盘打得我在火星都听见了")):
        before_n = llm_calls["n"]
        ch = DummyChannel()
        t_metrics = round_timing.TurnTiming("qq", journal=True)
        await turn_journal.start(t_metrics.rid, owner, "qq:owner")
        tr = runner.TurnRunner(Engine(core), ch, caps=Capability(), timing=t_metrics)
        await tr.run(InboundMessage(session=owner, text=utter, platform="qq", external_chat_id="owner"))
        await turn_journal.finish(t_metrics.rid, t_metrics.status)
        prompt_sent = captured_prompts[-1][1]
        sys_all = "\n".join(str(m.get("content") or "") for m in prompt_sent if m.get("role") == "system")
        check(f"体感·{label}：单次模型调用直达、不塞历史取证或搜索块",
              llm_calls["n"] - before_n == 1
              and "【历史证据】" not in sys_all
              and "【本轮搜索" not in sys_all
              and "first_sent" in t_metrics.marks
              and bool(ch.sent))
    while getattr(core, "_summarizing", None):
        await asyncio.sleep(0.02)


async def _suite_forgetting_and_provenance(app) -> None:
    from app_core import followup, forget_policy, history, introspect, learn, learn_store, paths

    core = app.core
    owner = "private:owner"
    now = time.time()

    # 造一条完整链路数据：原话 + 图片 + 长期记忆(带向量) + 纪要 + 跟进 + 待补偿作业 + 画像 + 纠正 + 原文归档
    from app_core import files
    secret_img = files.SAVE_DIR / "secret-ticket.jpg"
    secret_img.parent.mkdir(parents=True, exist_ok=True)
    secret_img.write_bytes(b"secret-image-bytes")

    secret_phrase = "下周去海参崴出差办签证"
    mute_phrase = "前司年终奖纠纷"

    async with aiosqlite.connect(history.DB) as db:
        c_mute = await db.execute(
            "INSERT INTO messages(session,role,content,ts) VALUES(?,?,?,?)",
            (owner, "user", f"聊起{mute_phrase}就头疼", now - 400),
        )
        mute_mid = int(c_mute.lastrowid)
        c_sec = await db.execute(
            "INSERT INTO messages(session,role,content,ts) VALUES(?,?,?,?)",
            (owner, "user", f"我决定{secret_phrase}", now - 200),
        )
        sec_mid = int(c_sec.lastrowid)
        await db.execute(
            "INSERT OR REPLACE INTO session_digest(session,digest,last_id,updated_ts) VALUES(?,?,?,?)",
            (owner, f"之前提过{mute_phrase}；最近决定{secret_phrase}；平时喜欢写Rust。", sec_mid, now),
        )
        await db.execute(
            "INSERT OR REPLACE INTO summary_derivations(session,lo,hi,step,item_key,payload,retry_at) VALUES(?,?,?,?,?,?,?)",
            (owner, sec_mid - 1, sec_mid, "followup", "fu-sec", json.dumps([secret_phrase]), now + 300),
        )
        await db.execute(
            "INSERT INTO prompt_log(ts,session,sha,chars,flags,body,blocks) VALUES(?,?,?,?,?,?,?)",
            (now, owner, "sha1", 100, "", f"包含机密：{secret_phrase}", "[]"),
        )
        await db.commit()
    await core.save_image_references(owner, sec_mid, {"qq:sec-img": [str(secret_img)]}, window="qq:owner")

    core.memory.embed = lambda texts: asyncio.sleep(0, result=[[0.25] * max(4, core.memory.dim or 4) for _ in texts])
    core.memory.dim = max(4, core.memory.dim or 4)
    mute_doc = core.memory.add_document(
        text=f"他提到{mute_phrase}", topics=["工作"], key_facts=[mute_phrase],
        session=owner, importance=0.8,
        vec=[0.25] * core.memory.dim, source_msg_ids=[str(mute_mid)],
    )
    sec_doc = core.memory.add_document(
        text=f"他计划{secret_phrase}", topics=["行程"], key_facts=[secret_phrase],
        session=owner, importance=0.9,
        vec=[0.25] * core.memory.dim, source_msg_ids=[str(sec_mid)],
    )
    await core.memory.ensure_vectors()
    followup.add(f"跟进{secret_phrase}办完没", "memory", sec_doc, source_msg_id=sec_mid)
    learn_store.save_profile(
        {"职业与求职": f"准备{secret_phrase}", "技术与项目": "写 Rust 后端"},
        {"职业与求职": 0.9, "技术与项目": 0.9},
        {"职业与求职": f"我决定{secret_phrase}", "技术与项目": "平时写 Rust 后端"},
        {"职业与求职": True, "技术与项目": True},
        "2026-11-30",
        evidence_ids={"职业与求职": sec_mid, "技术与项目": mute_mid},
    )
    learn_store.RAW.mkdir(parents=True, exist_ok=True)
    raw_archive = learn_store.RAW / "2026-11-30.jsonl"
    raw_archive.write_text(
        json.dumps({"id": sec_mid, "text": f"我决定{secret_phrase}"}, ensure_ascii=False) + "\n"
        + json.dumps({"id": 9999, "text": "平时写 Rust 后端"}, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )

    # 第一级：mute 停止引用（原话保留，召回与历史取证全部拦截）
    r_mute = await introspect.forget_text(core, f"mute:{mute_phrase}")
    port = core._memory_port()
    recalled_after_mute = await port.recall(mute_phrase, ("fact",), 5)
    hist_after_mute = await core.history_evidence(owner, mute_phrase, "past", before=0, reference=None, semantic={mute_mid}, now=now)
    async with aiosqlite.connect(history.DB) as db:
        raw_still_there = await (await db.execute("SELECT COUNT(*) FROM messages WHERE id=?", (mute_mid,))).fetchone()
    check("一级遗忘(mute)：原话保留但记忆召回与历史取证均不再引用",
          "不再引用" in r_mute
          and all(mute_phrase not in it.text for it in recalled_after_mute)
          and all(mute_phrase not in m.text for m in hist_after_mute.messages)
          and raw_still_there[0] == 1)

    await core._save_digest("private:other", "其他会话独立纪要", sec_mid + 10)
    learn_store.record_provenance("profile", "遗忘测试", secret_phrase,
                                  quote=secret_phrase, source_msg_id=sec_mid)
    # 备份当前两份数据库，用于稍后模拟「旧备份恢复后会不会诈尸」
    bak_dir = Path(tempfile.mkdtemp(prefix="forget-bak-"))
    shutil.copy2(history.DB, bak_dir / "chat.db")
    shutil.copy2(paths.MEM_DB, bak_dir / "livingmemory.db")

    # 第二级：id:<prefix> 清除派生记忆（保留原话，但清文档/向量/跟进/补偿/画像/纪要）
    r_der = await introspect.forget_text(core, f"id:{sec_doc[:8]}")
    digest_now = await core.get_digest(owner)
    prof_now = learn.profile_fields()
    async with aiosqlite.connect(history.DB) as db:
        sd_cnt = (await (await db.execute("SELECT COUNT(*) FROM summary_derivations WHERE item_key='fu-sec'")).fetchone())[0]
        fu_cnt = (await (await db.execute("SELECT COUNT(*) FROM followups WHERE instr(text, ?)>0", (secret_phrase,))).fetchone())[0]
        msg_still = (await (await db.execute("SELECT COUNT(*) FROM messages WHERE id=?", (sec_mid,))).fetchone())[0]
    check("二级遗忘(derived)：清除记忆/向量/跟进/补偿任务/画像/纪要残留，保留原话",
          "已删掉" in r_der
          and not core.memory.find_by_prefix(sec_doc[:8])
          and secret_phrase not in digest_now
          and "Rust" in digest_now
          and "职业与求职" not in prof_now
          and prof_now.get("技术与项目") == "写 Rust 后端"
          and sd_cnt == 0 and fu_cnt == 0 and msg_still == 1)

    # 第三级：raw:<msg_id> 删除原话、本地图片、prompt_log 与 raw 归档，且墓碑不留明文
    r_raw = await introspect.forget_text(core, f"raw:{sec_mid}")
    tombstone_raw_txt = (paths.QDATA / "forgotten.jsonl").read_text(encoding="utf-8")
    async with aiosqlite.connect(history.DB) as db:
        msg_gone = (await (await db.execute("SELECT COUNT(*) FROM messages WHERE id=?", (sec_mid,))).fetchone())[0]
        plog_gone = (await (await db.execute("SELECT COUNT(*) FROM prompt_log WHERE instr(body, ?)>0", (secret_phrase,))).fetchone())[0]
        fg_blob = json.dumps(await (await db.execute("SELECT * FROM forgotten_records")).fetchall(), ensure_ascii=False)
    check("三级遗忘(raw)：原话、图片文件、prompt快照与raw归档全清，且墓碑零明文泄露",
          "已删掉原话" in r_raw
          and msg_gone == 0 and plog_gone == 0
          and not secret_img.exists()
          and secret_phrase not in raw_archive.read_text(encoding="utf-8")
          and secret_phrase not in tombstone_raw_txt
          and secret_phrase not in fg_blob)
    check("遗忘撤回学习溯源明文且保留无关会话纪要",
          secret_phrase not in learn_store.PROVENANCE.read_text(encoding="utf-8")
          and await core.get_digest("private:other") == "其他会话独立纪要")

    # 备份恢复防复活验证：把删之前的旧 chat.db 与 livingmemory.db 拷回来，跑 reconcile_sync + export-subject
    shutil.copy2(bak_dir / "chat.db", history.DB)
    shutil.copy2(bak_dir / "livingmemory.db", paths.MEM_DB)
    shutil.rmtree(bak_dir, ignore_errors=True)
    forget_policy.reconcile_sync(core)
    async with aiosqlite.connect(history.DB) as db:
        resurrected_msg = (await (await db.execute("SELECT COUNT(*) FROM messages WHERE id=?", (sec_mid,))).fetchone())[0]
        resurrected_fu = (await (await db.execute("SELECT COUNT(*) FROM followups WHERE instr(text, ?)>0", (secret_phrase,))).fetchone())[0]
    check("备份恢复防复活：旧库恢复后经墓碑对齐不会重新带回已删原话与派生项",
          resurrected_msg == 0 and resurrected_fu == 0
          and not core.memory.find_by_prefix(sec_doc[:8]))

    async with aiosqlite.connect(history.DB) as db:
        await db.execute("INSERT INTO messages(id,session,role,content,ts) VALUES (?,?,?,?,?)",
                         (sec_mid, owner, "user", "与删除请求无关的新来信", time.time()))
        await db.execute("UPDATE sqlite_sequence SET seq=0 WHERE name='messages'")
        await db.commit()
    forget_policy.reconcile_sync(core)
    async with aiosqlite.connect(history.DB) as db:
        reused = await (await db.execute("SELECT content FROM messages WHERE id=?", (sec_mid,))).fetchone()
        seq = await (await db.execute("SELECT seq FROM sqlite_sequence WHERE name='messages'")).fetchone()
    check("墓碑不会删除快照恢复后复用编号的其他消息",
          reused == ("与删除请求无关的新来信",) and seq is not None and seq[0] >= sec_mid)

    es = _load_ops_module("export_subject_acc", "export-subject.py")
    persona_file = paths.DATA / "persona.json"
    persona_file.write_text('{"system_prompt":"test"}', encoding="utf-8")
    parts, rep = es.collect({
        "persona": persona_file,
        "mem_db": paths.MEM_DB,
        "chat_db": history.DB,
        "profile": learn.profile_path(),
        "relations": paths.DATA / "relation.md",
        "corrections": learn_store.CORRECTIONS,
    })
    out_exp = Path(tempfile.mkdtemp(prefix="exp-verify-"))
    for k, b in parts.items():
        (out_exp / k).write_bytes(b)
    ok_exp, errs_exp = es.verify(out_exp)
    shutil.rmtree(out_exp, ignore_errors=True)
    check("主体导出包含遗忘墓碑且自校验通过，不含被删原话明文",
          ok_exp and not rep["errors"] and secret_phrase.encode("utf-8") not in parts["forgotten.json"],
          "; ".join(errs_exp))

    # 学习系统：不误学调侃/情绪/临时选择，明确反向偏好可覆盖旧规则并记溯源
    res_noise = learn_store.apply_review({
        "learned": "",
        "profile": {"审美与偏好": {"value": "极简", "confidence": 0.9, "evidence": "哈哈开玩笑逗你的", "changed": True}},
        "corrections": [
            {"text": "[文字] 这轮先按短的来", "evidence": "这轮先按短的来"},
            {"text": "[文字] 别一口气发太长", "evidence": "以后别一口气发太长"},
        ],
    }, "2026-11-30", evidence_sources={501: "哈哈开玩笑逗你的", 502: "这轮先按短的来", 503: "以后别一口气发太长"})
    corr_1 = learn_store.read_list(learn_store.CORRECTIONS)
    check("学习边界：调侃与单轮临时指令不入持久画像/纠正，明确偏好可落盘",
          res_noise["corrections"] == 1
          and "审美与偏好" not in learn.profile_fields()
          and any("别一口气发太长" in x for x in corr_1))

    learn_store.merge_list(
        learn_store.CORRECTIONS, "他纠正过我的", ["[文字] 以后不用简短，展开详细说"],
        provenance=[{"item": "[文字] 以后不用简短，展开详细说", "quote": "以后不用简短，展开详细说", "source_msg_id": 504, "turn_id": "t-rev"}],
    )
    corr_2 = learn_store.read_list(learn_store.CORRECTIONS)
    prov = learn_store.read_provenance(20)
    check("学习修正：相反的新偏好取代旧规则，且溯源保留原句、消息号与取代关系",
          any("展开详细说" in x for x in corr_2)
          and not any("别一口气发太长" in x for x in corr_2)
          and any(p.get("source_msg_id") == 504 and "别一口气发太长" in p.get("supersedes", "") for p in prov)
          and any(p.get("status") == "superseded" for p in prov))


async def _suite_media_and_nontext_recovery(app) -> None:
    from app_core import audit, files, followup, followup_store, history, outbound, proactive_runtime, remind, scheduler, tools, turn_journal
    from app_core.delivery import DELIVERY_UNKNOWN, Receipt

    core = app.core
    owner = "private:owner"

    # 1) 附件重启续传：图片 + 语音成功续传，失效附件回退未处理标记
    staged_img = files.SAVE_DIR / "resumed-chart.jpg"
    staged_img.parent.mkdir(parents=True, exist_ok=True)
    staged_img.write_bytes(b"resumed-img")

    async def fake_feishu_fetcher(spec: dict) -> dict | None:
        if spec.get("event_id") == "fs-img-1":
            return {"images": {"feishu:fs-img-1": [str(staged_img)]}}
        if spec.get("event_id") == "fs-aud-1":
            return {"transcript": "明早八点叫我起床"}
        return None

    core.register_media_fetcher("feishu", fake_feishu_fetcher)
    await core.stage_inbound(
        owner, "feishu:c1", "fs-img-1", "帮看这张架构图",
        media="图片", attachment_spec={"platform": "feishu", "image_keys": ["k1"]},
    )
    await core.stage_inbound(
        owner, "feishu:c1", "fs-aud-1", "",
        media="语音", attachment_spec={"platform": "feishu", "audio_key": "a1"},
    )
    await core.stage_inbound(
        owner, "feishu:c1", "fs-dead-1", "这张过期了",
        media="图片", attachment_spec={"platform": "feishu", "image_keys": ["expired"]},
    )
    await core.init_db()
    hist_after = await core.history(owner, max_items=10)
    texts_after = [m["content"] for m in hist_after]
    check("媒体恢复：重启后续传图片引用与语音转写，失效媒体优雅降级",
          any("帮看这张架构图" in t and "附了 1 张图" in t for t in texts_after)
          and any("[语音] 明早八点叫我起床" in t for t in texts_after)
          and any("这张过期了\n[重启前收到图片，内容未处理]" in t for t in texts_after)
          and await core.recalled_image(owner, "feishu:fs-img-1", window="feishu:c1") is not None)

    # 2) 语音回复恢复与未知送达不重发文字
    await turn_journal.start("voice-crash-turn", owner, "qq:owner")
    await turn_journal.deliver(
        "voice-crash-turn", "voice",
        lambda: asyncio.sleep(0, result=Receipt("qq", "v-ack-1")),
        text="语音已确认送达的句子。",
    )
    await core.init_db()
    check("语音恢复：平台已确认语音在进程重启后补记历史且只记一次",
          any("语音已确认送达的句子。" in m["content"] for m in await core.history(owner, max_items=10)))

    tmp_audio = files.SAVE_DIR / "tmp-tts.silk"
    voice_attempts: list[str] = []
    text_fallbacks: list[str] = []

    async def fake_synth(seg: str):
        p = Path(str(tmp_audio) + f".{len(voice_attempts)}")
        p.write_bytes(b"silk")
        return p

    async def fake_send_voice(path: str, seg: str = ""):
        voice_attempts.append(seg)
        if len(voice_attempts) == 1:
            return Receipt("qq", "v-seg-1")
        return DELIVERY_UNKNOWN

    async def fake_send_text(seg: str):
        text_fallbacks.append(seg)
        return Receipt("qq", "t-fallback")

    recorded_voice: list[tuple[str, tuple]] = []
    seg1 = "第一句很稳，" + "顺顺利利讲完这段" * 24 + "。"
    seg2 = "第二句网络断了，" + "半途超时状态未知" * 24 + "。"
    seg3 = "第三句不该发，" + "停在断点之后不碰" * 24 + "。"
    ok_voice = await outbound.deliver_voice_reply(
        buffered=[seg1 + seg2 + seg3],
        synth=fake_synth,
        send_voice=fake_send_voice,
        send_text=fake_send_text,
        record_delivery=lambda s, r: asyncio.sleep(0, result=recorded_voice.append((s, r))),
        mode="voice",
    )
    check("语音未知回执：停在未知断点、不补发文字副本、只把已确认首句入账",
          ok_voice is False
          and len(voice_attempts) == 2
          and text_fallbacks == []
          and len(recorded_voice) == 1
          and recorded_voice[0][0] == seg1)

    # 3) 主动消息：崩溃恢复补记 proactive_log + 未知回执静默冷却不重发
    followup.add("把服务器证书续期弄完", "memory", "fu-cert-doc")
    fu_rows = followup.due_for_asking(5)
    cert_fu = next(r for r in fu_rows if "服务器证书续期" in r["text"])
    fid = int(cert_fu["id"])

    pr_unknown = proactive_runtime.ProactiveRuntime(
        core, send=lambda _t: asyncio.sleep(0, result=DELIVERY_UNKNOWN), db_path=history.DB,
    )
    sent_unk = await pr_unknown._deliver(f"fu:{fid}", cert_fu["text"], "证书续期弄得怎么样了？")
    check("主动消息未知回执：不写假历史，且自动冷却该跟进防止重复轰炸",
          sent_unk is False
          and all("证书续期弄得怎么样了" not in m["content"] for m in await core.history(owner, max_items=8))
          and all(int(r["id"]) != fid for r in followup.due_for_asking(5)))

    followup_store.set_status(fid, "todo")
    with sqlite3.connect(history.DB) as c:
        c.execute("UPDATE followups SET quiet_until=0 WHERE id=?", (fid,))
    await turn_journal.start("proactive-crash-1", owner, "proactive")
    await turn_journal.deliver(
        "proactive-crash-1", f"proactive:fu:{fid}",
        lambda: asyncio.sleep(0, result=Receipt("qq", "pro-ack-9")),
        text="顺口问下证书续期搞定没？", topic_key=f"fu:{fid}", topic=cert_fu["text"],
    )
    await core.init_db()
    with sqlite3.connect(history.DB) as c:
        pro_cnt = c.execute("SELECT COUNT(*) FROM proactive_log WHERE platform_ref='qq:pro-ack-9'").fetchone()[0]
    check("主动消息崩溃恢复：已确认回执在重启后同时补齐聊天历史与 proactive_log",
          pro_cnt == 1
          and any("顺口问下证书续期搞定没" in m["content"] for m in await core.history(owner, max_items=10)))

    # 4) 提醒恢复：sent=2 三种中断现场（已送达->1 / 未知->-1 / 未发出->0）与在线未知回执
    now = time.time()
    with sqlite3.connect(history.DB) as c:
        r_deliv = c.execute("INSERT INTO reminders(text,due_ts,created_ts,sent) VALUES('已达提醒',?,?,2)", (now - 10, now - 60)).lastrowid
        r_unk = c.execute("INSERT INTO reminders(text,due_ts,created_ts,sent) VALUES('未知提醒',?,?,2)", (now - 10, now - 60)).lastrowid
        r_unstarted = c.execute("INSERT INTO reminders(text,due_ts,created_ts,sent) VALUES('未发提醒',?,?,2)", (now - 10, now - 60)).lastrowid
    await turn_journal.start("rem-t1", owner, "schedule")
    await turn_journal.deliver("rem-t1", f"reminder:{r_deliv}", lambda: asyncio.sleep(0, result=Receipt("qq", "r1")))
    await turn_journal.start("rem-t2", owner, "schedule")
    await turn_journal.begin_effect("rem-t2", f"reminder:{r_unk}")
    await core.init_db()
    with sqlite3.connect(history.DB) as c:
        rem_states = dict(c.execute(
            "SELECT id, sent FROM reminders WHERE id IN (?,?,?)",
            (r_deliv, r_unk, r_unstarted),
        ).fetchall())
    check("提醒崩溃恢复：按回执精确恢复为已送达(1)、未知(-1，不重发)、未发出(0，可重试)",
          rem_states == {r_deliv: 1, r_unk: -1, r_unstarted: 0})

    sched_unk = scheduler.Scheduler(core, send=lambda _t: asyncio.sleep(0, result=DELIVERY_UNKNOWN))
    await sched_unk._run_reminders()
    with sqlite3.connect(history.DB) as c:
        st_after_unk = c.execute("SELECT sent FROM reminders WHERE id=?", (r_unstarted,)).fetchone()[0]
    check("提醒在线未知回执：置为 -1 不再下一分钟重发", st_after_unk == -1)

    # 5) 审批与工具中断恢复 + 重试矩阵
    with patch.object(audit, "requires_approval", return_value=True):
        out_prop = await tools.execute(core, "note_write", {"title": "架构复盘", "content": "要点"}, session=owner)
    rid_exp = out_prop.split("/approve ")[1].split("（")[0].strip()
    # 人工拨回 700 秒模拟超时过期
    pend_data = json.loads(audit.PENDING_FILE.read_text(encoding="utf-8"))
    pend_data[rid_exp]["ts"] = time.time() - 700
    audit.PENDING_FILE.write_text(json.dumps(pend_data), encoding="utf-8")
    decided_exp = audit.decide(rid_exp, True, by="owner")

    rid_crash = audit.propose("note_write", {"title": "半途笔记", "content": "正文"}, session=owner, turn_id="t-app-1")
    approved_item = audit.decide(rid_crash, True, by="owner")
    # 模拟批准后执行到一半进程重启（未调 finish_execution）
    recovered_n = audit.recover()
    audit_rows = audit.recent(20)
    chain_ok, chain_errs = audit.verify_chain(audit._rows(audit.AUDIT_LOG))
    check("审批恢复：超时记 expired、执行中断重启标 unknown 不盲目重放、哈希链完整",
          decided_exp is None
          and approved_item is not None
          and recovered_n == 1
          and chain_ok
          and any(r["request_id"] == rid_exp and r["status"] == "expired" for r in audit_rows)
          and any(r["request_id"] == rid_crash and r["status"] == "unknown" and "t-app-1" in r.get("note", "") for r in audit_rows),
          "; ".join(chain_errs))
    check("重试判据：拒收可试、未知发送与写工具禁试、只读工具可试",
          turn_journal.can_retry_effect("text", "rejected") is True
          and turn_journal.can_retry_effect("text", "unknown") is False
          and turn_journal.can_retry_effect("tool:note_write", "unknown") is False
          and turn_journal.can_retry_effect("tool:note_list", "unknown") is True)


async def _suite_vector_migration_and_rollback(app, root: Path) -> None:
    from app_core import history, paths
    from app_core.memory import Memory

    # 1) 向量换档隔离与重建验证
    m_old = Memory()
    m_old.dim = 4
    m_old.vector_space = "zhipu:https://open.bigmodel.cn/api/paas/v4/embeddings:embedding-3:4"
    m_old.embed = lambda texts: asyncio.sleep(0, result=[[1.0, 0.0, 0.0, 0.0] for _ in texts])
    m_old.init()
    doc_v = m_old.add_document(
        text="部署脚本在 ops 目录", topics=["运维"], key_facts=["部署脚本在 ops 目录"],
        session="private:owner", importance=0.8, vec=[1.0, 0.0, 0.0, 0.0],
    )
    await m_old.ensure_vectors()

    m_new = Memory()
    m_new.dim = 4
    m_new.vector_space = "siliconflow:https://api.siliconflow.cn/v1/embeddings:BAAI/bge-m3:4"
    m_new.embed = lambda texts: asyncio.sleep(0, result=[[0.0, 1.0, 0.0, 0.0] for _ in texts])
    m_new.init()
    lex_hits = await m_new.recall("部署脚本", 3, qv=[0.0, 1.0, 0.0, 0.0])
    check("向量空间换档：同维度不同模型不混用旧向量，自动走词面回退",
          any(h["doc_id"] == doc_v and h.get("recall_kind") == "lexical" for h in lex_hits))

    with sqlite3.connect(paths.MEM_DB) as c:
        from app_core.vec import pack
        c.execute(
            "INSERT OR REPLACE INTO memory_vectors(doc_id, vec, ts, space) VALUES (?,?,?,?)",
            (doc_v, pack([0.0, 1.0, 0.0, 0.0]), time.time(), m_new.vector_space),
        )
    m_new._mat = None
    vec_hits = await m_new.recall("路径在什么地方", 3, qv=[0.0, 1.0, 0.0, 0.0])
    check("向量重建后：新空间向量恢复稠密召回",
          any(h["doc_id"] == doc_v and h.get("recall_kind") != "lexical" and (h.get("score") or 0) > 0.95 for h in vec_hits))

    # 2) 带着新表与新数据的旧版（0526c3f）回滚兼容演练
    repo_root = Path(__file__).resolve().parent.parent
    override_old = os.environ.get("QQBOT_ROLLBACK_CODE_DIR", "")
    has_old = bool(override_old and Path(override_old).is_dir()) or subprocess.run(
        ["git", "-C", str(repo_root), "rev-parse", "--verify", "0526c3f^{commit}"],
        capture_output=True, text=True,
    ).returncode == 0
    if not has_old:
        check("带新数据回滚演练（浅克隆环境无历史提交，跳过 git 导出）", True)
        return

    old_dir = Path(tempfile.mkdtemp(prefix="rollback-0526c3f-"))
    try:
        if override_old and Path(override_old).is_dir():
            cand = Path(override_old)
            old_code = cand / "nonebot" if (cand / "nonebot").is_dir() else cand
        else:
            archive = subprocess.check_output(
                ["git", "-C", str(repo_root), "archive", "--format=zip", "0526c3f", "nonebot"],
                timeout=20)
            with zipfile.ZipFile(io.BytesIO(archive)) as package:
                package.extractall(old_dir)
            old_code = old_dir / "nonebot"

        probe_code = "\n".join([
            "import asyncio, os, sys",
            "sys.path.insert(0, sys.argv[1])",
            "from companion_core import EngineConfig, create_application",
            "async def run():",
            "    app = create_application(EngineConfig(os.environ['QQBOT_ROOT']))",
            "    await app.start()",
            "    core = app.core; core.admin_uid = 'owner'",
            "    core.complete_raw = lambda *a, **k: asyncio.sleep(0, result={'content': '旧版正常回复。', 'tool_calls': []})",
            "    hist = await core.history('private:owner', max_items=20)",
            "    rp, _ = await core.reply('private:owner', '回滚之后还能聊吗')",
            "    await app.stop()",
            "    assert len(hist) >= 3 and rp == ['旧版正常回复。'], (len(hist), rp)",
            "asyncio.run(run())",
        ])
        env = dict(os.environ, QQBOT_ROOT=str(root), QQBOT_CODE_DIR=str(old_code))
        res = subprocess.run(
            [sys.executable, "-c", probe_code, str(old_code)],
            env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=25,
        )
        check("带新数据回滚演练：旧版 0526c3f 直接挂载新版库启动、读取历史并正常回复",
              res.returncode == 0, (res.stderr or res.stdout)[-240:])
    finally:
        shutil.rmtree(old_dir, ignore_errors=True)


async def main() -> int:
    root = temp_root("overhaul-acceptance-")
    app = create_application(EngineConfig(root))
    await app.start()
    if getattr(app, "scheduler", None) is not None:
        await app.scheduler.stop()
    try:
        await _suite_evidence_and_feel(app)
        await _suite_forgetting_and_provenance(app)
        await _suite_media_and_nontext_recovery(app)
        await _suite_vector_migration_and_rollback(app, root)
    finally:
        await app.stop()
    return report()


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
