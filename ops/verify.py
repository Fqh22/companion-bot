#!/usr/bin/env python3
"""本地、CI 与云端共用的验证入口。"""
from __future__ import annotations

import argparse
import os
from contextlib import suppress
import subprocess
import sys
import tempfile
import time
from pathlib import Path

OPS = Path(__file__).resolve().parent
REPO_CODE = OPS.parent / "nonebot"
DEFAULT_CODE = REPO_CODE if (REPO_CODE / "app_core").is_dir() else OPS.parent

SUITES = {
    "lint-plugins.py": "quick pre all static microkernel".split(),
    "lint-layers.py": "quick pre all static microkernel".split(),
    "check-config-sync.py": "quick pre all ci microkernel".split(),
    "tests/test-package.py": "pre all ci microkernel".split(),
    "tests/test-provider-routes.py": "pre all ci".split(),
    "tests/test-subject.py": "pre all ci".split(),
    "tests/test-restore-drill.py": "pre all ci".split(),
    "tests/test-model-experiment.py": "pre all ci".split(),
    "tests/test-turn-resilience.py": "pre all ci".split(),
    "tests/test-memory-experiment.py": "ci microkernel".split(),
    "tests/test-minimal.py": "pre all ci microkernel".split(),
    "tests/test-ext-host.py": "quick pre all ci microkernel".split(),
    "tests/test-ext-md-memory.py": "quick pre all ci microkernel".split(),
    "tests/test-ext-heartbeat.py": "quick pre all ci microkernel".split(),
    "tests/test-inbox.py": "quick pre all ci microkernel".split(),
    "tests/test-cloud-parity.py": "quick pre all ci microkernel".split(),
    "tests/test-lint-layers.py": "static".split(),
    "scan-secrets.py": "static".split(),
    "check-links.py": "static".split(),
    "tests/test-check-links.py": "static".split(),
    "tests/test-kernel.py": "ci all".split(),
    "tests/test-engine.py": "ci all".split(),
    "tests/test-first-run.py": "ci all".split(),
    "tests/test-console.py": "ci all".split(),
    "tests/test-console-e2e.py": "ci all".split(),
    "tests/test-identity.py": "ci all".split(),
    "tests/test-delivery.py": "ci all".split(),
    "tests/test-approval.py": "ci microkernel all".split(),
    "tests/test-inbound.py": "ci all".split(),
    "tests/test-continuity.py": "pre ci microkernel all".split(),
    "tests/test-memory-recovery.py": "pre ci microkernel all".split(),
    "tests/test-memory-port.py": "ci microkernel all".split(),
    "tests/test-guards.py": "ci all".split(),
    "tests/test-runner.py": "ci all".split(),
    "tests/test-channel-edges.py": "ci all".split(),
    "tests/test-media-continuity.py": "pre ci all".split(),
    "tests/test-deploy.py": "pre ci all".split(),
    "tests/test-operations.py": "pre ci all".split(),
}


if sys.platform == "win32":
    SUITES["tests/test-sync-windows.py"] = "ci all".split()
if sys.platform == "linux":
    SUITES["tests/test-release-linux.py"] = "pre ci all".split()


def commands(profile: str) -> list[tuple[str, ...]]:
    return [(script,) for script, modes in SUITES.items() if profile in modes]


def run_suite(args: tuple[str, ...], env: dict[str, str], verbose: bool) -> bool:
    label = " ".join(args)
    path = OPS / args[0]
    if not path.is_file():
        print(f"FAIL {label} 找不到脚本", flush=True)
        return False
    start = time.monotonic()
    result = subprocess.run(
        [sys.executable, str(path), *args[1:]], env=env,
        capture_output=True, text=True, encoding="utf-8", errors="replace")
    print(f"{'PASS' if result.returncode == 0 else 'FAIL'} {label} {time.monotonic() - start:.1f}s",
          flush=True)
    if result.returncode:
        lines = (result.stdout + result.stderr).splitlines()
        key = [line for line in lines if line.startswith(("FAIL", "失败项", "  - "))]
        print("\n".join(lines if verbose else key[:12] or lines[-15:]), flush=True)
    return result.returncode == 0


def _safe_temp_parent(repo_root: Path) -> tuple[Path, bool]:
    sys_tmp = Path(tempfile.gettempdir()).resolve()
    root = repo_root.resolve()
    if sys_tmp != root and root not in sys_tmp.parents:
        return sys_tmp, False
    fallback = root / ".testtmp"
    try:
        fallback.mkdir()
    except FileExistsError:
        if not fallback.is_dir() or fallback.resolve() != fallback:
            raise
        return fallback, False
    return fallback, True


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", choices=("quick", "pre", "all", "static", "ci", "microkernel"), default="all")
    parser.add_argument("--code", type=Path, default=Path(os.getenv("QQBOT_CODE_DIR", str(DEFAULT_CODE))))
    parser.add_argument("--verbose", action="store_true")
    parser.add_argument("--list", action="store_true")
    options = parser.parse_args()
    selected = commands(options.profile)
    if options.list:
        print("\n".join(" ".join(args) for args in selected))
        return 0
    code = options.code.resolve()
    if not (code / "app_core").is_dir():
        parser.error(f"代码目录无效：{code}")
    env = dict(os.environ, QQBOT_CODE_DIR=str(code), PYTHONIOENCODING="utf-8")
    env.setdefault("DRIVER", "~websockets")
    repo_root = OPS.parent.resolve()
    before = {p.name for p in repo_root.iterdir()}
    temp_parent, created_fallback = _safe_temp_parent(repo_root)
    passed = 0
    try:
        with tempfile.TemporaryDirectory(
            prefix="companion-verify-", dir=temp_parent, ignore_cleanup_errors=True
        ) as temp:
            for index, args in enumerate(selected):
                sub_tmp = Path(temp) / f"tmp-{index}"
                sub_tmp.mkdir(parents=True, exist_ok=True)
                run_env = dict(
                    env,
                    QQBOT_ROOT=str(Path(temp) / str(index)),
                    TMP=str(sub_tmp),
                    TEMP=str(sub_tmp),
                    TMPDIR=str(sub_tmp),
                )
                passed += run_suite(args, run_env, options.verbose)
    finally:
        if created_fallback:
            # 不递归删除另一个验证进程或用户已有的文件。
            with suppress(OSError):
                temp_parent.rmdir()
    after = {p.name for p in repo_root.iterdir()}
    leaked = sorted(after - before)
    if leaked:
        print(f"FAIL 仓库根目录残留临时条目: {', '.join(leaked)}", flush=True)
        return 1
    print(f"=== {passed}/{len(selected)} 通过 ===")
    return int(passed != len(selected))


if __name__ == "__main__":
    raise SystemExit(main())
