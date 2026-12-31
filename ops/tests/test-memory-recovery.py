"""损坏隔离、手改笔记、重建及恢复期间的隐私回归。"""
from __future__ import annotations

import asyncio
import os
import sqlite3
from pathlib import Path
from unittest.mock import patch

from harness import bootstrap, check, report, temp_root

ROOT = temp_root("notes-recovery-")
os.environ["QQBOT_ROOT"] = str(ROOT)
bootstrap()

from app_core import config, paths
from app_core.runtime import Runtime
from extensions.md_memory import _Store, _dump_md


async def main():
    data = paths.DATA / "extensions" / "md_memory"
    notes = data / "notes"
    notes.mkdir(parents=True)
    (paths.DATA / "persona.json").write_text('{"system_prompt":"test"}', encoding="utf-8")
    index = data / "index.sqlite"
    index.write_bytes(b"broken cache")
    broken = {
        "bad-yaml.md": b"---\ninvalid: [\n---\nsecret",
        "bad-encoding.md": b"\xff\xffsecret",
        "bad-confidence.md": b"---\nconfidence: [bad]\n---\nsecret",
        "bad-header.md": b"---\nid: bad-header\nsecret",
    }
    for name, raw in broken.items():
        (notes / name).write_bytes(raw)
    (notes / "ok.md").write_text("图书馆的预约记录", encoding="utf-8")
    cfg = config.load()
    cfg["admin"]["user_id"] = "owner"
    cfg["extensions"].update(enabled=["md_memory"])
    rt = Runtime(cfg, gateway=object())
    await rt.init_db()
    try:
        session = rt.private_session()
        store = rt.extensions.resolve("memory").store
        check("缓存和个别笔记损坏仍能加载长期记忆", not rt.extensions.errors() and
              store.search("图书馆")[0]["id"] == "ok" and len(store.invalid) == len(broken))
        check("损坏文件不进搜索、列表或按编号读取", not store.search("secret")
              and len(store.list_items()) == len(store.list_active()) == 1
              and "secret" not in store.read("bad-yaml"))
        check("状态报告说明降级，不暴露损坏正文", "索引不可用" in str(rt.config_issues())
              and "暂不可读" in str(rt.config_issues()) and "secret" not in str(rt.config_issues()))
        check("保留损坏笔记原文件", all((notes / k).read_bytes() == v for k, v in broken.items()))
        new = store.save("一条新事", "还可以坐船", tags=["路程"])
        check("索引失效时新增仍可找回", store.search("路程")[0]["id"] == new["id"])
        try:
            await rt.extensions.state_operation("export")
        except ValueError:
            check("不宣称残缺的快照是完整导出", True)
        else:
            check("不宣称残缺的快照是完整导出", False)
        reply = await rt.extensions.dispatch_text("/mdmem rebuild", session=session, is_owner=True)
        check("由主人触发修复，保留已损坏的缓存副本", "共索引 2 份" in reply
              and len(list(data.glob("index.damaged-*"))) == 1 and not store.index.issue)
        prior = index.read_bytes()
        with patch.object(store.index, "_connect", side_effect=sqlite3.OperationalError("database is locked")):
            store.rebuild(repair=True)
            check("锁冲突不移走索引、不丢记录", index.read_bytes() == prior and store.search("坐船"))
        check("锁解除后可重建", store.rebuild() == 2 and not store.index.issue)
        note = notes / f"{new['id']}.md"
        note.write_text(_dump_md(new, "已经改成骑车了"), encoding="utf-8")
        check("手动改正文后不返回旧关键词的过期命中", not store.search("坐船") and store.search("骑车"))
        archived = {**new, "invalid_at": "2090-01-01"}
        note.write_text(_dump_md(archived, "已经改成骑车了"), encoding="utf-8")
        check("按最新归档日期判断当前结果与历史回溯",
              not store.search("路程") and store.search("路程", as_of="2089-12-31"))
        fresh = _Store(data)
        check("重开后仍可读其他记录", not fresh.search("secret") and bool(fresh.search("预约记录")))
        for name in broken:
            (notes / name).write_text("已修复的文字", encoding="utf-8")
        check("修好后重建清除告警并恢复快照", store.rebuild() == 6 and not store.issues()
              and len((await rt.extensions.state_operation("export"))["md_memory"]["files"]) == 6)
        check("索引文件仍留在原位置", (Path(data) / "index.sqlite").is_file())
    finally:
        await rt.shutdown()
    return report()


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
