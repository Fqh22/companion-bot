#!/usr/bin/env python3
"""重建记忆向量：换 embedding provider / 维度之后，把旧空间里的向量全部重算。

为什么需要它：换家时只改 config.yaml 的 provider/dim 不够——
memory_vectors 里存的还是旧模型的向量，召回会维度不符并降级成 recent()。
以前 config.example.yaml 注释指向一个不存在的 ops/rebuild-embed.py。

用法（在云端跑，本地缺依赖）：
    /opt/nonebot/venv/bin/python ops/rebuild-vectors.py                 # dry-run
    /opt/nonebot/venv/bin/python ops/rebuild-vectors.py --limit 20      # 只看前 20 条
    /opt/nonebot/venv/bin/python ops/rebuild-vectors.py --apply         # 真的写回

**--apply 会调用 embedding 接口并写生产库**：执行前先跑 ops/cloud-backup.sh
或 ops/deploy.sh 的快照。默认 dry-run，不写任何东西。
"""
from __future__ import annotations

import argparse
import asyncio
import os
import sqlite3
import sys
import time
from collections import Counter
from pathlib import Path
from types import SimpleNamespace

_CODE = Path(os.environ.get("QQBOT_CODE_DIR", str(Path(__file__).resolve().parent.parent / "nonebot")))
sys.path.insert(0, str(_CODE if (_CODE / "app_core").is_dir() else Path("/opt/nonebot")))

from app_core import forget_policy  # noqa: E402
from app_core.memory import Memory  # noqa: E402
from app_core.vec import pack  # noqa: E402

BATCH = 16


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true", help="真的重算并写回（默认 dry-run）")
    ap.add_argument("--limit", type=int, default=10, help="dry-run 展示条数")
    args = ap.parse_args()

    m = Memory()
    if not m.dim:
        print("FAIL：embedding.dim 未配置，先补 config.yaml 再跑")
        return 1
    if args.apply:
        m.init()
        forget_policy.reconcile_sync(SimpleNamespace(memory=m))
    c: sqlite3.Connection = m._conn()
    has_space = "space" in {row[1] for row in c.execute("PRAGMA table_info(memory_vectors)")}
    space_expr = "COALESCE(v.space,'')" if has_space else "''"
    if has_space:
        legacy = c.execute("SELECT value FROM vector_metadata WHERE key='legacy_space'").fetchone()
        if legacy:
            m.legacy_vector_space = legacy[0]
    rows = c.execute(
        f"SELECT d.doc_id, v.vec, d.text, {space_expr} FROM documents d "
        "LEFT JOIN memory_vectors v ON d.doc_id = v.doc_id WHERE length(trim(d.text)) > 0").fetchall()
    lens = Counter(len(r[1]) // 4 for r in rows if r[1])
    stale = [r for r in rows if not r[1] or len(r[1]) // 4 != m.dim
             or (r[3] or m.legacy_vector_space) != m.vector_space]
    print(f"向量 {len(rows)} 条；维度分布 {dict(lens)}；配置维度 {m.dim}")
    print(f"缺向量、向量空间或维度不符：{len(stale)} 条")
    if not args.apply:
        for doc_id, vec, text, _ in stale[:args.limit]:
            print(f"  {str(doc_id)[:12]}  {len(vec) // 4 if vec else 0} 维  "
                  f"{(text or '')[:44]!r}")
        print("dry-run：未写库。换家后需要重算全部向量，确认后加 --apply")
        return 0

    done = 0
    for i in range(0, len(rows), BATCH):
        batch = rows[i:i + BATCH]
        vecs = await m.embed([(r[2] or "") for r in batch])
        for (doc_id, _, _, _), vec in zip(batch, vecs):
            if not vec:
                continue
            if len(vec) != m.dim:
                print(f"FAIL：重算得到 {len(vec)} 维，配置为 {m.dim} 维；已停止，未继续写")
                return 1
            c.execute(
                "INSERT OR REPLACE INTO memory_vectors(doc_id, vec, ts, space) VALUES (?,?,?,?)",
                (doc_id, pack(vec), time.time(), m.vector_space))
            done += 1
        c.commit()
        print(f"  已重建 {done}/{len(rows)}")
    c.close()
    print(f"完成：重建 {done} 条（维度 {m.dim}）")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
