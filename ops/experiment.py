"""隔离对照实验。默认只预览。显式 --live 才调用用户指定的可信路由。"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
CODE = HERE.parent / "nonebot"
if not (CODE / "app_core").is_dir():
    CODE = HERE.parent
sys.path.insert(0, os.getenv("QQBOT_CODE_DIR", str(CODE)))


class FixtureTools:
    """沿用扩展声明，只返回场景内的模拟结果，永不注册真实执行器。"""

    def __init__(self, case, variant):
        from extensions import media, recall_ext

        self.calls = []
        self.schemas = []
        self.answers = case.get("tools", {}) if case.get("owner", True) else {}
        for module in (recall_ext, media):
            name, description, parameters = module.tool_spec(variant)
            if name in self.answers:
                self.schemas.append({"type": "function", "function": dict(
                    name=name, description=description, parameters=parameters)})

    def all_tools(self):
        return self.schemas

    def per_turn_cap_for(self, name):
        return 1 if name == "voice_send" else None

    async def execute(self, core, name, args, images):
        self.calls.append(name)
        return self.answers[name]


async def run_case(gateway, case, variant, *, live, stream):
    from app_core.host import tool_loop
    from app_core.host.context_builder import build_context
    from app_core.infra.model_policy import build_payload

    history = list(case.get("history", []))
    for i, text in enumerate(case["turns"]):
        tools = FixtureTools(case, variant)
        events = []
        gateway.on_attempt = events.append
        now = datetime.fromisoformat(case.get("now", "2027-01-01T12:00"))
        messages, meta = build_context(
            text, history=history, persona=case.get("persona", ""), now=now,
            owner=case.get("owner", True), gap_hours=case.get("gap_hours", 0) if not i else 0,
            stable=case.get("stable", ""), dynamic=case.get("dynamic", ""),
            quote_text=case.get("quote", "") if not i else "",
            history_hint=gateway.history_hint, use_hint=variant.get("history_hint", True))
        row = dict(turn=i + 1, history_count=meta["history_count"])
        if not live:
            yield dict(row, preview=build_payload(gateway, messages, tools.all_tools(), stream=stream))
            if i >= len(case.get("replies", [])):
                break  # 未提供模拟回复时不伪造下一轮历史
            reply = case["replies"][i]
        else:
            started = time.monotonic()

            async def delta(_, _row=row, _started=started):
                _row.setdefault("first_ms", round(1000 * (time.monotonic() - _started)))

            try:
                reply = await tool_loop.run(
                    None, messages, complete=gateway.complete, stream=gateway.stream,
                    tools_mod=tools, tools_banned=set(), max_rounds=4,
                    tool_timeout=5, total_timeout=180, on_live_delta=delta if stream else None)
            except Exception as exc:
                row["error"] = type(exc).__name__
                reply = ""
            yield dict(row, reply=reply, tools=tools.calls, attempts=events,
                       elapsed_ms=round(1000 * (time.monotonic() - started)))
            if not reply or not events or events[-1]["status"] != "ok":
                break
        history.extend([{"role": "user", "content": text}, {"role": "assistant", "content": reply}])


async def compare(args, tmp):
    from app_core.infra.llm import default_gateway
    from app_core.infra.http_client import close_all
    from app_core.storage.conversation_store import initialize

    suite = json.loads(args.suite.read_text(encoding="utf-8-sig"))
    routes = json.loads(args.routes.read_text(encoding="utf-8-sig"))
    if not routes or not suite["cases"] or not suite["variants"]:
        raise ValueError("路由、场景和对照组不能为空")
    for name, flags in suite["variants"].items():
        if (set(flags) - {"history_hint", "recall_guidance", "voice_guidance"}
                or any(type(flag) is not bool for flag in flags.values())):
            raise ValueError(f"{name} 存在未知开关或非布尔值")
    for case in suite["cases"]:
        if (not case.get("name") or not isinstance(case.get("turns"), list) or not case["turns"]
                or type(case.get("owner", True)) is not bool):
            raise ValueError("场景须提供名称、非空 turns 数组和正确的 owner 类型")
        if set(case.get("tools", {})) - {"voice_send", "recall"}:
            raise ValueError("仅允许模拟 voice_send 和 recall")
    failed = False
    if args.live:
        await initialize(tmp / "usage.db")
    try:
        for label, settings in routes.items():
            # 仅实验专用环境变量。路由配置与待测语料分开，禁用真实联网搜索。
            env = "QQBOT_EXPERIMENT_" + label.upper()
            if not settings.get("model") or not settings.get("api") or not settings.get("protocol"):
                raise ValueError("实验路由需要显式指定 model、api、protocol")
            cfg = dict(settings, key_ref="env:" + env, native_search=False)
            gateway = default_gateway({"llm": cfg}, tmp / "usage.db")
            gateway.key_fn = lambda key=env: os.environ.get(key, "")
            if args.live and gateway.credential_issue():
                raise ValueError(f"缺少实验凭证 {env}")
            for variant, flags in suite["variants"].items():
                flags = {"history_hint": settings.get("history_hint", True), **flags}
                for case in suite["cases"]:
                    for rep in range(args.repeat):
                        async for result in run_case(gateway, case, flags, live=args.live, stream=args.stream):
                            row = dict(profile=label, model=gateway.model, variant=variant, case=case["name"],
                                       repeat=rep + 1, **result)
                            print(json.dumps(row, ensure_ascii=False), flush=True)
                            if args.live and (row.get("error") or not row["attempts"] or
                                              row["attempts"][-1]["status"] != "ok" or not row["reply"]):
                                failed = True
    finally:
        await close_all()
    return int(failed)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("suite", type=Path)
    parser.add_argument("--routes", type=Path, required=True)
    parser.add_argument("--repeat", type=int, default=1)
    parser.add_argument("--stream", action="store_true")
    parser.add_argument("--live", action="store_true")
    args = parser.parse_args()
    if args.repeat < 1:
        parser.error("--repeat 必须大于零")
    with tempfile.TemporaryDirectory(prefix="companion-experiment-") as tmp:
        os.environ["QQBOT_ROOT"] = tmp
        return asyncio.run(compare(args, Path(tmp)))


if __name__ == "__main__":
    sys.exit(main())
