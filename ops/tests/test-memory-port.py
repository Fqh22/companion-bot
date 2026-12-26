"""记忆契约（app_core.memory_port）测试：基于 Runtime + md_memory（MarkdownPort）。

不联网；全部写入隔离在临时 QQBOT_ROOT。
"""
from __future__ import annotations

import asyncio
import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

ROOT = Path(tempfile.mkdtemp(prefix="mp-test-"))
os.environ["QQBOT_ROOT"] = str(ROOT)
_ROOT = Path(__file__).resolve().parents[2]
_DEFAULT_CODE = _ROOT / "nonebot" if (_ROOT / "nonebot" / "app_core").is_dir() else _ROOT
CODE = Path(os.environ.get("QQBOT_CODE_DIR", _DEFAULT_CODE)).resolve()
sys.path.insert(0, str(CODE))

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:  # noqa: BLE001
    pass

from app_core import config, paths  # noqa: E402
from app_core.storage import forget_policy
from app_core.storage.memory_port import MEMORY_TYPES, UNIMPLEMENTED_TYPES, MemoryItem  # noqa: E402
from app_core.runtime import Runtime  # noqa: E402

from harness import check, report  # noqa: E402


async def main() -> int:
    check("契约只声明已实现类型", "fact" in MEMORY_TYPES and "mood" in UNIMPLEMENTED_TYPES)
    item_probe = MemoryItem(type="fact", text="样例")
    check("MemoryItem 默认字段完整", item_probe.confidence == 1.0 and item_probe.payload == {})

    paths.DATA.mkdir(parents=True, exist_ok=True)
    cfg = config.load()
    cfg["kernel"]["mode"] = "minimal"
    cfg["admin"]["user_id"] = "42"
    cfg["extensions"]["enabled"] = ["md_memory"]
    cfg["extensions"]["providers"] = {"memory": "md_memory"}

    with patch.object(config, "load", return_value=cfg):
        rt = Runtime(cfg)
        await rt.init_db()
        try:
            port = rt._memory_port()
            check("Runtime 解析出 md_memory 提供者", port is not None)

            ref1 = await port.remember(MemoryItem(
                type="fact", text="他喜欢在雨天喝手冲咖啡",
                payload={"title": "咖啡偏好", "source_msg_ids": [101]},
            ))
            check("remember 返回记忆编号", bool(ref1), str(ref1))

            hits = await port.recall("咖啡", ("fact",), 5)
            check("recall 返回匹配的 MemoryItem",
                  len(hits) == 1 and hits[0].type == "fact" and hits[0].ref == ref1
                  and "手冲咖啡" in hits[0].text and hits[0].source == "md_memory",
                  str(hits))

            empty_other = await port.recall("咖啡", ("mood",), 5)
            check("MarkdownPort 对非 fact 类型不返回误命中", empty_other == [], str(empty_other))

            try:
                await port.remember(MemoryItem(type="profile", text="x"))
                check("非 fact 写入应抛 ValueError", False)
            except ValueError:
                check("非 fact 写入显式报错", True)

            # /forget mute: 屏蔽召回
            ref_mute = await port.remember(MemoryItem(
                type="fact", text="曾经住在海棠公寓三楼",
                payload={"title": "旧住址"},
            ))
            check("禁提前可召回", bool(await port.recall("海棠公寓", ("fact",), 5)))
            await forget_policy.suppress(rt, "海棠公寓")
            check("/forget mute 屏蔽后续召回",
                  await port.recall("海棠公寓", ("fact",), 5) == [])

            # 快照 + 真删 + 墓碑防复活
            ref_del = await port.remember(MemoryItem(
                type="fact", text="临时记录不应复活",
                payload={"title": "临时记录"},
            ))
            snapshot = await rt.extensions.state_operation("export")
            check("forget 真删命中返回 True", await port.forget(ref_del) is True)
            check("forget 重复删除返回 False", await port.forget(ref_del) is False)
            check("删除后召回为空", await port.recall("临时记录", ("fact",), 5) == [])

            await rt.extensions.state_operation("restore", snapshot)
            check("墓碑阻止已遗忘记录通过快照复活",
                  await port.recall("临时记录", ("fact",), 5) == [])
            check("无关记录仍保留或可正常删除",
                  await port.forget(ref1) is True and await port.forget(ref_mute) is True)
        finally:
            await rt.shutdown()

    return report()


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
