#!/usr/bin/env python3
"""[infra] 分层依赖检查：层由每个模块 docstring 首行的 [domain] / [orchestration] / [infra] 标记声明。

规则（全部可机器验证，不靠自觉）：
- app_core 下每个 .py 必须有层标记，缺了直接 FAIL —— 新模块无法绕过分类。
- domain 只能依赖 domain / infra：不得 import 编排层，也不得直接 import IO 库。
- infra 不得 import 编排层（地基不能反过来依赖业务编排；依赖 domain 常量只 WARN）。
- kernel 不依赖业务包；adapters 不越过门面；plugins 的 import 收口在 B0b 单独开。
- 外包模块（web/asr/llm）只允许装配点与热路径 import，其余 WARN。

用法：
  python ops/lint-layers.py                 # 检查仓库里的 nonebot/app_core
  python ops/lint-layers.py --core DIR      # 检查指定目录（给反例自检用）
"""
from __future__ import annotations

import argparse
import ast
import re
from pathlib import Path

HERE = Path(__file__).resolve().parent
IO_MODULES = {"sqlite3", "aiosqlite", "httpx", "requests", "nonebot", "websockets"}
TAGS = {"[domain]": "domain", "[orchestration]": "orchestration", "[infra]": "infra"}
FAILS: list[str] = []
WARNS: list[str] = []


def _core_dir(arg: str | None) -> Path:
    if arg:
        return Path(arg).resolve()
    p = HERE.parent / "nonebot" / "app_core"
    if p.is_dir():
        return p
    return HERE.parent / "app_core"


# 模块级默认路径：ops/test-guards.py 会临时替换它来自检规则（命令行仍用 --core）。
CORE = _core_dir(None)


def _tag_of(path: Path) -> str | None:
    try:
        tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"))
    except Exception:  # noqa: BLE001 - 语法错误由 lint-plugins 报，这里不重复
        return None
    doc = ast.get_docstring(tree) or ""
    first = doc.strip().splitlines()[0].strip() if doc.strip() else ""
    for tag, layer in TAGS.items():
        if first.startswith(tag):
            return layer
    return None


def _key_of(path: Path, core: Path) -> str:
    rel = path.relative_to(core).with_suffix("")
    return ".".join(rel.parts)


def _expand_import_node(node: ast.AST, path: Path, core: Path | None) -> list[str]:
    if isinstance(node, ast.Import):
        return [a.name for a in node.names if a.name.startswith("app_core")]
    if isinstance(node, ast.ImportFrom):
        if node.level:
            if core is not None:
                try:
                    base = list(path.relative_to(core).parent.parts)
                except ValueError:
                    base = [] if path.parent.name == "app_core" else [path.parent.name]
            else:
                base = [] if path.parent.name == "app_core" else [path.parent.name]
            for _ in range(node.level - 1):
                base = base[:-1]
            mod = ".".join(base + ([node.module] if node.module else []))
            return [f"app_core.{mod}.{a.name}" for a in node.names] if mod else [
                f"app_core.{a.name}" for a in node.names]
        if node.module and node.module.startswith("app_core"):
            if node.module == "app_core" or node.module.count(".") == 1:
                return [f"{node.module}.{a.name}" for a in node.names]
            return [node.module]
    return []


def _imports_of(path: Path, core: Path | None = None) -> list[str]:
    """把 import 归一成 app_core.xxx 形式；相对导入按所在子包解析。"""
    try:
        tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"))
    except Exception:  # noqa: BLE001
        return []
    out: list[str] = []
    for node in ast.walk(tree):
        out.extend(_expand_import_node(node, path, core))
    return out


def _toplevel_imports(path: Path, core: Path | None = None) -> list[str]:
    """只取模块级 import：函数内 import 是显式的运行时解耦，不算结构环。"""
    try:
        tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"))
    except Exception:  # noqa: BLE001
        return []
    out: list[str] = []
    for node in tree.body:
        out.extend(_expand_import_node(node, path, core))
    return out


def _io_imports(path: Path) -> list[str]:
    try:
        tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"))
    except Exception:  # noqa: BLE001
        return []
    found = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found |= {a.name.split(".")[0] for a in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module:
            found.add(node.module.split(".")[0])
    return sorted(found & IO_MODULES)


def scan(core: Path) -> dict[Path, str]:
    """返回 {文件: 层}，缺标记的直接记 FAIL。"""
    mods: dict[Path, str] = {}
    for p in sorted(core.rglob("*.py")):
        if "__pycache__" in p.parts:
            continue
        tag = _tag_of(p)
        if tag is None:
            FAILS.append(
                f"{p.relative_to(core.parent)}: 缺层标记 —— docstring 首行必须写 "
                f"[domain] / [orchestration] / [infra]（新模块不许绕过分类）")
            continue
        mods[p] = tag
    return mods


def _layer_of_target(target: str, layers: dict[str, str]) -> str | None:
    """app_core.foo.bar -> 找到最近的已声明模块。"""
    if not target.startswith("app_core"):
        return None
    rest = target[len("app_core"):].lstrip(".")
    parts = rest.split(".") if rest else []
    for i in range(len(parts), 0, -1):
        key = ".".join(parts[:i])
        if key in layers:
            return layers[key]
    return None


def check_direction(mods: dict[Path, str], core: Path) -> None:
    layers = {_key_of(p, core): t for p, t in mods.items()}
    for p, tag in mods.items():
        name = p.relative_to(core.parent)
        for target in _imports_of(p, core):
            other = _layer_of_target(target, layers)
            if other is None:
                continue
            if tag == "domain" and other == "orchestration":
                FAILS.append(
                    f"{name}: domain 不得 import 编排层：{target}"
                    "（纯规则留在 domain；编排放 orchestration，见 docs/01-架构与扩展.md）")
            if tag == "infra" and other == "orchestration":
                FAILS.append(
                    f"{name}: infra 不得 import 编排层：{target}（地基不能反向依赖业务）")
            if tag == "infra" and other == "domain":
                WARNS.append(f"{name}: infra 依赖 domain：{target}（常量可接受，逻辑请下沉）")


def check_domain_io(mods: dict[Path, str], core: Path) -> None:
    for p, tag in mods.items():
        if tag != "domain":
            continue
        bad = _io_imports(p)
        if bad:
            FAILS.append(
                f"{p.relative_to(core.parent)}: domain 里出现 IO import：{', '.join(bad)}"
                "（读写/网络放 orchestration 或 infra，domain 只做纯规则）")


def check_model_boundaries(mods: dict[Path, str], core: Path) -> None:
    """模型协议不回流到对话层，上下文拼装不能直接读生产依赖。"""
    for path, layer in mods.items():
        rel = path.relative_to(core).as_posix()
        if rel == "host/context_builder.py":
            if layer != "domain" or _imports_of(path, core):
                FAILS.append(f"{rel}: 上下文拼装须是独立 domain，所有运行数据由调用方提供")
        if not rel.startswith("infra/") and any(
                dep == "app_core.infra.provider_routes" or dep.startswith("app_core.infra.provider_routes.")
                for dep in _imports_of(path, core)):
            FAILS.append(f"{rel}: 模型路由只能在 infra 解析")


def check_kernel(mods: dict[Path, str], core: Path) -> None:
    """kernel 只能依赖 infra / kernel；依赖 domain 或 orchestration 就是反向依赖。"""
    layers = {_key_of(p, core): t for p, t in mods.items()}
    for p in mods:
        if p.parent != core / "kernel":
            continue
        for t in _imports_of(p, core):
            other = _layer_of_target(t, layers)
            if other in ("domain", "orchestration"):
                FAILS.append(
                    f"{p.relative_to(core.parent)}: kernel 不得 import 业务层：{t}"
                    "（kernel 只放基础设施，依赖方向是业务 -> kernel）")


# 插件可以直接 import 的 app_core 模块前缀：通道协议与基础设施，不是业务实现。
PLUGIN_ALLOWED_PREFIXES = (
    "app_core.config",
    "app_core.paths",
    "app_core.engine",
    "app_core.kernel",
    "app_core.channel",
    "app_core.infra.files",
)


def _plugin_import_allowed(target: str) -> bool:
    return any(target == p or target.startswith(p + ".") for p in PLUGIN_ALLOWED_PREFIXES)


def check_plugins(core: Path) -> None:
    """插件不得直接 import 业务实现；只能走通道协议与基础设施白名单。"""
    plugins = core.parent / "plugins"
    if not plugins.is_dir():
        return
    for p in sorted(plugins.rglob("*.py")):
        for t in _imports_of(p, core):
            if not t.startswith("app_core."):
                continue
            if _plugin_import_allowed(t):
                continue
            FAILS.append(
                f"{p.relative_to(core.parent)}: 插件不得直接 import 业务实现：{t}"
                "（走通道协议模块，见 PLUGIN_ALLOWED_PREFIXES）")


def check_adapters(core: Path) -> None:
    adapters = core.parent / "adapters"
    if not adapters.is_dir():
        return
    banned = {"app_core.host.tool_loop", "app_core.runtime"}
    for p in adapters.rglob("*.py"):
        for t in _imports_of(p, core):
            if any(t == b or t.startswith(b + ".") for b in banned):
                FAILS.append(
                    f"{p.relative_to(core.parent)}: 适配层不得 import 内部实现：{t}"
                    "（只走 engine / runner / command_types / delivery 门面）")


# 已知循环依赖基线：只许减少，不许新增。拆掉一组就删一条（会 WARN 提醒）。
CYCLE_BASELINE: set[tuple[str, ...]] = set()  # 2026-11-16 抽 learn_store 后归零，新增环一律 FAIL


def check_cycles(mods: dict[Path, str], core: Path) -> None:
    """模块间不允许新增循环依赖；存量基线里的可以继续存在，但删掉要同步收线。"""
    graph: dict[str, set[str]] = {}
    for p in mods:
        rel = p.relative_to(core).as_posix()
        deps: set[str] = set()
        for t in _toplevel_imports(p, core):
            key = t[len("app_core."):] if t.startswith("app_core.") else t
            parts = key.split(".")
            for i in range(len(parts), 0, -1):
                sub = "/".join(parts[:i])
                q_file = core / (sub + ".py")
                q_pkg = core / sub / "__init__.py"
                if q_file in mods:
                    deps.add(q_file.relative_to(core).as_posix())
                    break
                if q_pkg in mods:
                    deps.add(q_pkg.relative_to(core).as_posix())
                    break
        graph[rel] = deps
    found: set[tuple[str, ...]] = set()
    def dfs(start: str, node: str, path: list[str], seen: set[str]) -> None:
        for nxt in graph.get(node, ()):
            if nxt == start and len(path) > 1:
                found.add(tuple(sorted(set(path))))
            elif nxt not in seen and len(path) <= 4:
                dfs(start, nxt, path + [nxt], seen | {nxt})
    for start in graph:
        dfs(start, start, [start], {start})
    for group in sorted(found):
        if group not in CYCLE_BASELINE:
            FAILS.append(
                f"新增循环依赖：{' <-> '.join(group)}"
                "（拆成单向；基线见 lint-layers.py 的 CYCLE_BASELINE）")
    for group in sorted(CYCLE_BASELINE - found):
        WARNS.append(
            f"循环基线里这组已经不存在：{' <-> '.join(group)}（删掉 CYCLE_BASELINE 里这行，收紧）")


def _raw_imports_of(path: Path) -> list[str]:
    """保留原始顶层包名，供扩展隔离边界检查使用。"""
    try:
        tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"))
    except Exception:  # noqa: BLE001
        return []
    out: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            out.extend(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            if node.module == "extensions":
                out.extend(f"extensions.{a.name}" for a in node.names)
            else:
                out.append(node.module)
    return out


def check_extensions(core: Path) -> None:
    """微内核禁止反向导入 extensions；扩展之间禁止相互导入。"""
    for p in sorted(core.rglob("*.py")):
        if "__pycache__" in p.parts:
            continue
        for t in _raw_imports_of(p):
            if t == "extensions" or t.startswith("extensions."):
                FAILS.append(
                    f"{p.relative_to(core.parent)}: app_core 不得反向导入扩展：{t}")
    ext_dir = core.parent / "extensions"
    if not ext_dir.is_dir():
        return
    for p in sorted(ext_dir.rglob("*.py")):
        if "__pycache__" in p.parts:
            continue
        rel = p.relative_to(ext_dir)
        own = rel.parts[0] if len(rel.parts) > 1 else rel.stem
        for t in _raw_imports_of(p):
            if not t.startswith("extensions."):
                continue
            other = t.split(".")[1]
            if other and other != own:
                FAILS.append(
                    f"{p.relative_to(core.parent)}: 扩展 {own} 不得导入其他扩展：{t}")


OUTSOURCED = ("llm", "web")
OUTSOURCED_EXEMPT = frozenset({
    "__init__.py", "engine.py", "runtime.py",
    "infra/__init__.py", "infra/llm.py", "infra/web.py",
})


def check_outsourced(core: Path) -> None:
    for p in sorted(core.rglob("*.py")):
        if "__pycache__" in p.parts:
            continue
        rel = p.relative_to(core).as_posix()
        if rel in OUTSOURCED_EXEMPT:
            continue
        for i, line in enumerate(
                p.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
            t = line.strip()
            if t.startswith("#"):
                continue
            for mod in OUTSOURCED:
                hit = (f"app_core.infra.{mod}" in t) or (
                    t.startswith("from app_core.infra import") and re.search(rf"\b{mod}\b", t))
                if hit:
                    WARNS.append(f"{rel}:{i}: import 外包模块 {mod}（见 docs/01-架构与扩展.md）")


DEFAULT_MAX_LINES = 450
FILE_SIZE_BASELINE: dict[str, int] = {
    "app_core/runtime.py": 881,
    "plugins/feishu/__init__.py": 665,
    "app_core/host/extensions.py": 620,
    "app_core/storage/forget_policy.py": 607,
    "app_core/storage/history.py": 550,
    "app_core/channel/runner.py": 544,
    "extensions/heartbeat_ext/engine.py": 525,
    "extensions/md_memory/digest.py": 504,
}


def check_file_sizes(core: Path) -> None:
    """文件行数棘轮：新文件 ≤ 450 行；存量超长文件只许变短不许变长。"""
    nb = core.parent
    for sub in ("app_core", "companion_core", "adapters", "plugins", "extensions"):
        base = nb / sub
        if not base.is_dir():
            continue
        for p in sorted(base.rglob("*.py")):
            if "__pycache__" in p.parts:
                continue
            rel = p.relative_to(nb).as_posix()
            count = len(p.read_text(encoding="utf-8", errors="replace").splitlines())
            cap = FILE_SIZE_BASELINE.get(rel, DEFAULT_MAX_LINES)
            if count > cap:
                FAILS.append(
                    f"{rel}: {count} 行超出上限 {cap} 行（新文件限 {DEFAULT_MAX_LINES} 行；存量只许变短）")
            elif rel in FILE_SIZE_BASELINE and count <= DEFAULT_MAX_LINES:
                WARNS.append(f"{rel}: 已瘦身至 {count} 行（≤{DEFAULT_MAX_LINES}），可从 FILE_SIZE_BASELINE 移除")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--core", default=None, help="app_core 目录（默认仓库内路径）")
    args = ap.parse_args()
    core = _core_dir(args.core)
    if not core.is_dir():
        print(f"FATAL 找不到 app_core：{core}")
        return 2
    mods = scan(core)
    check_direction(mods, core)
    check_domain_io(mods, core)
    check_model_boundaries(mods, core)
    check_kernel(mods, core)
    check_plugins(core)
    check_adapters(core)
    check_extensions(core)
    check_cycles(mods, core)
    check_outsourced(core)
    check_file_sizes(core)
    for x in WARNS:
        print("WARN", x)
    if FAILS:
        print("=== 分层失败 ===")
        for x in FAILS:
            print("FAIL", x)
        return 1
    print(f"分层依赖：PASS（{len(mods)} 个模块都有层标记，没有反向依赖）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
