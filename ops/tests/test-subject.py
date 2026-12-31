"""验证旧库和更新的遗忘清单共存时，只读导出不会带回已删记忆。"""
from __future__ import annotations

import copy
import json
import os
import runpy
import sqlite3
import subprocess
import sys
from pathlib import Path

from harness import bootstrap, check, report, temp_root

ROOT = temp_root("subject-")
os.environ["QQBOT_ROOT"] = str(ROOT)
bootstrap()
from app_core.storage.forget_match import clause_hashes


def main():
    script = Path(__file__).resolve().parents[1] / "export-subject.py"
    ops = runpy.run_path(str(script))
    sources = ops["default_sources"]()
    sources["extensions"].mkdir(parents=True)
    sources["ledger"].parent.mkdir(parents=True)
    core = sources["extensions"] / "core_memory" / "snapshots"
    notes = sources["extensions"] / "md_memory" / "notes"
    core.mkdir(parents=True)
    notes.mkdir(parents=True)
    marker = "绝不出现在新快照中的旧话题"
    sources["persona"].write_text('{"system_prompt":"安静的伙伴"}', encoding="utf-8")
    sources["ledger"].write_text(json.dumps({
        "id": "fg-test", "tier": "raw", "msg_ids": [29], "hashes": clause_hashes(marker),
    }) + "\n", encoding="utf-8")
    (core / "before.md").write_text(f"{marker}\n留下的事实\n", encoding="utf-8")
    (notes / "old.md").write_text("---\nid: old\nsource_msg_ids: [29]\n---\n旧话的改写", encoding="utf-8")
    (notes / "good.md").write_text("新话题", encoding="utf-8")
    with sqlite3.connect(sources["mem_db"]) as connection:
        connection.executescript("""
            create table documents(id integer, doc_id text, text text);
            create table memory_atoms(id integer, parent_memory_id integer, content text);
            insert into memory_atoms values(5, 11, '不应保留的派生摘要');
        """)
        connection.execute("insert into documents values (11, 'old', ?)", (marker,))
    connection.close()
    before = sources["mem_db"].read_bytes()
    parts, status = ops["collect"](sources)
    ext = json.loads(parts["extensions.json"])
    check("较新的遗忘清单过滤旧文档、关联摘要及 Markdown 来源", not status["errors"]
          and not parts["memory.jsonl"] and ext["md_memory"]["files"] == {"notes/good.md": "新话题"}
          and ext["core_memory"]["files"]["snapshots/before.md"] == "留下的事实\n"
          and marker.encode() not in b"".join(parts.values()))
    check("源数据库未写入，未创建不存在的聊天库",
          sources["mem_db"].read_bytes() == before and not sources["chat_db"].exists())
    check("独立遗忘清单计入导出", status["counts"]["forgotten"] == 1)
    out = ROOT / "snapshot"
    out.mkdir()
    for name, blob in parts.items():
        (out / name).write_bytes(blob)
    verify = ops["verify"]
    check("快照可往返验证", verify(out) == (True, []), verify(out))
    manifest = json.loads(parts["manifest.json"])

    def rejected(change):
        altered = copy.deepcopy(manifest)
        change(altered)
        (out / "manifest.json").write_text(json.dumps(altered), encoding="utf-8")
        return not verify(out)[0]

    check("阻止清单访问目录外文件", rejected(lambda m: m["parts"].update({"../invalid": {}})))
    check("不能悄悄丢掉扩展资料", rejected(lambda m: m["parts"].pop("extensions.json")))
    check("核对遗忘清单数量", rejected(lambda m: m["counts"].update(forgotten=3)))
    check("错误类型不会让校验器崩溃", rejected(lambda m: m.update(parts=5)))
    (out / "manifest.json").write_bytes(parts["manifest.json"])
    (out / "memory.jsonl").unlink()
    check("分片丢失时报告失败，不再二次读取缺失文件", not verify(out)[0])
    (out / "memory.jsonl").write_bytes(b"\xff")
    check("无效编码和指纹异常能检出", not verify(out)[0])
    target = sources["ledger"].parent / "workspace" / "subject"

    def cli(*args):
        return subprocess.run([sys.executable, str(script), *args], capture_output=True, timeout=20, check=False)

    r = cli()
    outputs = list(target.glob("subject-*"))
    check("命令行默认输出遵循 QQBOT_ROOT，导出后可独立校验",
          r.returncode == 0 and len(outputs) == 1 and cli("--verify", str(outputs[0])).returncode == 0,
          r.stderr.decode("utf-8", "replace")[:300])
    sources["ledger"].write_text("broken", encoding="utf-8")
    check("遗忘清单无法读取不生成未过滤快照", cli().returncode == 1 and len(list(target.glob("subject-*"))) == 1)
    return report()


if __name__ == "__main__":
    raise SystemExit(main())
