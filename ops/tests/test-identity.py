#!/usr/bin/env python3
"""identity_map：QQ 零迁移、console 新 ID、link 合并。"""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
OPS = HERE.parent
REPO_OR_DEPLOY = OPS.parent
CODE = REPO_OR_DEPLOY / "nonebot"
if not (CODE / "app_core").is_dir():
    CODE = REPO_OR_DEPLOY
sys.path.insert(0, str(CODE))

from app_core.host.identity import IdentityResolver  # noqa: E402

from harness import check, report


def main():
    tmp = Path(tempfile.mkdtemp(prefix="identity-test-"))
    r = IdentityResolver(tmp / "chat.db")

    qq1 = r.resolve("qq", "599114669")
    qq2 = r.resolve("qq", "599114669")
    check("QQ 内部 ID 就是 QQ 号", qq1 == "599114669", qq1)
    check("QQ 重复解析稳定", qq2 == qq1, qq2)

    c1 = r.resolve("console", "local")
    c2 = r.resolve("console", "local")
    check("console 生成 c- 前缀", c1.startswith("c-"), c1)
    check("console 重复解析稳定", c2 == c1, c2)

    r.link("console", "local-2", c1)
    check("link 指向已有内部 ID", r.internal("console", "local-2") == c1,
          r.internal("console", "local-2"))
    check("未知身份返回 None", r.internal("qq", "404") is None)

    return report()


if __name__ == "__main__":
    raise SystemExit(main())
