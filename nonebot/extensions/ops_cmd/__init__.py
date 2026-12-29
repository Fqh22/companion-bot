"""外置扩展：ops_cmd（线上必备运维 5 命令：/ping /usage /inspect /reload_persona /help）。

启用方式：在 config.yaml 的 extensions.enabled 中加入 "ops_cmd"。
"""
from __future__ import annotations


def _ping_text(core) -> str:
    """pong + 配置状态。admin 没配时记忆不写、主动消息不发，但服务看着正常。"""
    issues = core.config_issues()
    if issues:
        return "pong" + "\n" + "⚠️ " + ("\n" + "⚠️ ").join(issues)
    return f"pong（{core.config_status()}）"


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
        return _ping_text(ctx.core)

    async def _usage(cctx) -> str:
        return await _usage_text(ctx.core)

    async def _reload_persona(cctx) -> str:
        ctx.core.reload_persona()
        p = getattr(ctx.core, "persona", None) or {}
        chars = len(str(p.get("system_prompt") or ""))
        return f"人格文件已重载（system_prompt {chars} 字）。"

    async def _help(cctx) -> str:
        lines = ["【可用命令】"]
        specs = sorted(ctx.core.extensions.command_specs(), key=lambda s: s.name)
        for spec in specs:
            lines.append(f"/{spec.name} {spec.description}".rstrip())
        for name, desc in (
            ("forget", "忘掉记忆：/forget mute:关键词 | derived:编号 | raw:消息号"),
            ("approve", "批准待授权的写操作：/approve <id>"),
            ("deny", "拒绝待授权的写操作：/deny <id>"),
            ("ext", "查看已加载的微内核扩展与状态"),
        ):
            lines.append(f"/{name} {desc}")
        lines.append("全部为主人命令；群里不响应。")
        return "\n".join(lines)

    async def _inspect(cctx) -> str:
        if hasattr(ctx.core, "format_inspect"):
            return ctx.core.format_inspect(cctx.session)
        return "当前内核不支持 /inspect。"

    ctx.add_command("ping", "测试 + 运行状态", _ping, owner_only=True)
    ctx.add_command("usage", "今日 / 近 7 天 token、缓存命中率与费用", _usage, owner_only=True)
    ctx.add_command("inspect", "查看上一轮发给模型的上下文构成与工具调用（白盒排障）", _inspect, owner_only=True)
    ctx.add_command("reload_persona", "重载人格文件，不用重启", _reload_persona, owner_only=True)
    ctx.add_command("help", "查看当前已启用命令清单", _help, owner_only=True)
