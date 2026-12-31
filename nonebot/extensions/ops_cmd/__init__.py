"""外置扩展：ops_cmd（可选运维命令：/ping /usage /inspect /reload_persona /help）。

启用方式：在 config.yaml 的 extensions.enabled 中加入 "ops_cmd"。
"""
from __future__ import annotations


from app_core.host.command_types import help_text, ping_text


async def _usage_text(core) -> str:
    d1 = await core.usage_stats(1)
    d7 = await core.usage_stats(7)
    unpriced = set(d7.get("unpriced") or ())
    cost_note = f"（未配单价：{', '.join(sorted(unpriced))}）" if unpriced else ""
    lines = [
        f"今日：{d1['calls']} 次，in {d1['prompt']} / out {d1['completion']} tokens ≈ ¥{d1['cost']}",
        f"近 7 天：{d7['calls']} 次，in {d7['prompt']} / out {d7['completion']} tokens ≈ ¥{d7['cost']}{cost_note}",
        f"缓存命中：{d7['hit_rate'] * 100:.0f}%（{d7['cache_hit']} / {d7['cache_hit'] + d7['cache_miss']} tok）",
        "按用途：" + "；".join(
            f"{name} {calls} 次 in {pt} / out {ct}"
            for name, calls, pt, ct in (d7.get("purposes") or [])[:5]),
        f"平均耗时：{d7['latency']} ms",
    ]
    for model, calls, pt, ct, cost in d7["models"]:
        price_part = "（未配单价）" if model in unpriced else f"≈ ¥{cost}"
        lines.append(f"  {model}: {calls} 次, in {pt or 0} / out {ct or 0} {price_part}")
    return "\n".join(lines)


def setup(ctx) -> None:
    async def _ping(cctx) -> str:
        return ping_text(ctx.core)

    async def _usage(cctx) -> str:
        return await _usage_text(ctx.core)

    async def _reload_persona(cctx) -> str:
        if ctx.core.reload_persona() is False:
            return "人格文件有问题，未载入新设定。请检查 persona.json 后再试，/ping 可看原因。"
        p = getattr(ctx.core, "persona", None) or {}
        chars = len(str(p.get("system_prompt") or ""))
        return f"人格文件已重载（system_prompt {chars} 字）。"

    async def _help(cctx) -> str:
        return help_text(ctx.core)

    async def _inspect(cctx) -> str:
        if hasattr(ctx.core, "format_inspect"):
            return ctx.core.format_inspect(cctx.session)
        return "当前内核不支持 /inspect。"

    ctx.add_command("ping", "测试 + 运行状态", _ping, owner_only=True)
    ctx.add_command("usage", "今日 / 近 7 天 token、缓存命中率与费用", _usage, owner_only=True)
    ctx.add_command("inspect", "查看上一轮发给模型的上下文构成与工具调用（白盒排障）", _inspect, owner_only=True)
    ctx.add_command("reload_persona", "重载人格文件，不用重启", _reload_persona, owner_only=True)
    ctx.add_command("help", "查看当前已启用命令清单", _help, owner_only=True)
