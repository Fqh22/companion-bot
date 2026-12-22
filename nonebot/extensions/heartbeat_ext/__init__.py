"""外置扩展：heartbeat_ext（可插拔主动心跳，首批接入 email / github / ai_radar）。

设计原则：
- 零侵入微内核：不修改 app_core，也不向主对话注册任何工具（零提示词/工具上下文污染）；
- 护栏管管道，模型管开口：免打扰/每日上限/冷却/去重/隐私脱敏由插件负责，是否开口与怎么说交给主模型；
- 默认 dry_run=true，通过 /heartbeat status|run|pause|resume|log 随时观察和控制。
"""
from __future__ import annotations

import asyncio
import datetime as dt

from .base import RESERVED_SLOTS, registered_source_names
from .engine import HeartbeatEngine, parse_config

API_VERSION = 1


def _format_status(engine: HeartbeatEngine) -> str:
    cfg = parse_config(engine.ext_cfg)
    st = engine.store.load()
    today = dt.datetime.now().strftime("%Y-%m-%d")
    sent_today = int(st.get("sent_today") or 0) if st.get("sent_day") == today else 0
    pc = getattr(engine.core, "proactive_channels", None)
    channels = pc.available() if pc is not None and hasattr(pc, "available") else []
    ai_slots = (cfg["sources_config"].get("ai_radar") or {}).get("slots") or ["12:30", "19:30"]
    last = st.get("last_tick")
    lines = [
        f"Heartbeat 状态：{'已暂停' if st.get('paused') else '运行中'}｜模式：{'dry_run（仅观察不发送）' if cfg['dry_run'] else 'live（真实推送）'}",
        f"通道：{cfg['channel']}（已注册：{', '.join(channels) or '无'}）",
        f"节奏：每 {cfg['interval_minutes']} 分钟｜免打扰 {cfg['quiet_start']}-{cfg['quiet_end']}｜今日 {sent_today}/{cfg['max_daily']}",
        f"已启用源：{', '.join(cfg['sources']) or '无'}（已注册：{', '.join(registered_source_names())}）",
        f"AI 雷达窗口：{', '.join(str(x) for x in ai_slots)}",
        f"预留空位：{', '.join(RESERVED_SLOTS.keys())}",
        f"已记录去重 ID：{len(st.get('seen') or {})} 条",
    ]
    if isinstance(last, dict):
        draft = f"｜草稿：{last['draft'][:80]}" if last.get("draft") else ""
        lines.append(f"最近一次：{last.get('at')} {last.get('decision')}（{last.get('reason')}，信号 {last.get('signals')}）{draft}")
    lines.append("用法：/heartbeat status | run [source] | pause | resume | log [N]")
    return "\n".join(lines)


def _format_run(res: dict) -> str:
    lines = [
        f"试跑结果（不发消息、不写入去重）：{res.get('decision')}｜信号 {res.get('signal_count', 0)} 条（候选 {res.get('candidate_count', 0)}，未见过 {res.get('unseen_count', 0)}）",
    ]
    titles = res.get("titles") or []
    if titles:
        lines.append("候选：" + "；".join(str(t)[:60] for t in titles[:6]))
    errors = res.get("errors") or []
    if errors:
        lines.append("错误：" + "；".join(str(e)[:80] for e in errors[:5]))
    draft = str(res.get("draft") or "").strip()
    if draft:
        lines.append(f"模型拟发送：\n{draft}")
    elif res.get("decision") == "SILENT":
        lines.append("模型决定：SILENT（保持安静）")
    return "\n".join(lines)


def _format_logs(engine: HeartbeatEngine, limit: int) -> str:
    rows = engine.store.recent_logs(limit)
    if not rows:
        return "暂无 heartbeat 记录。"
    lines = [f"最近 {len(rows)} 条 heartbeat 记录："]
    for r in rows:
        tail = f"｜{r['draft'][:50]}" if r.get("draft") else ""
        errs = f"｜err={len(r['errors'])}" if r.get("errors") else ""
        lines.append(f"- {r.get('at')} {r.get('decision')}({r.get('reason')}) sig={r.get('signals')}{errs}{tail}")
    return "\n".join(lines)


def setup(ctx) -> None:
    engine = HeartbeatEngine(ctx.core, ctx.config, ctx.data_dir, ctx.logger)
    holder: dict[str, asyncio.Task | None] = {"task": None}

    async def _loop() -> None:
        settings = parse_config(engine.ext_cfg)
        interval_sec = settings["interval_minutes"] * 60
        initial_delay = min(60, interval_sec)
        try:
            await asyncio.sleep(initial_delay)
            while True:
                try:
                    res = await engine.tick()
                    ctx.logger.info(
                        "[heartbeat_ext] tick decision=%s reason=%s signals=%s",
                        res.get("decision"),
                        res.get("reason", ""),
                        res.get("signal_count", 0),
                    )
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001
                    ctx.logger.warning("[heartbeat_ext] tick 异常：%s", type(exc).__name__)
                settings = parse_config(engine.ext_cfg)
                await asyncio.sleep(settings["interval_minutes"] * 60)
        except asyncio.CancelledError:
            return

    async def _on_startup(_view: dict) -> None:
        if holder["task"] is not None and not holder["task"].done():
            return
        spawner = getattr(ctx.core, "spawn_background", None)
        holder["task"] = spawner(_loop()) if callable(spawner) else asyncio.create_task(_loop())
        ctx.logger.info("[heartbeat_ext] 后台巡检任务已启动")

    async def _on_shutdown(_view: dict) -> None:
        task = holder["task"]
        holder["task"] = None
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    async def _cmd(cmd_ctx) -> str:
        raw = str(cmd_ctx.args or "").strip()
        parts = raw.split()
        sub = parts[0].lower() if parts else "status"
        if sub == "status":
            return _format_status(engine)
        if sub == "pause":
            engine.set_paused(True)
            return "Heartbeat 已暂停。"
        if sub == "resume":
            engine.set_paused(False)
            return "Heartbeat 已恢复。"
        if sub == "log":
            limit = 5
            if len(parts) >= 2 and parts[1].isdigit():
                limit = max(1, min(15, int(parts[1])))
            return _format_logs(engine, limit)
        if sub == "run":
            only = [parts[1].lower()] if len(parts) >= 2 else None
            res = await engine.tick(force=True, dry_run_override=True, commit_seen=False, only_sources=only)
            return _format_run(res)
        return "用法：/heartbeat status | run [source] | pause | resume | log [N]"

    ctx.add_hook("startup", _on_startup)
    ctx.add_hook("shutdown", _on_shutdown)
    ctx.add_command("heartbeat", "查看或试跑主动心跳（status/run/pause/resume/log）", _cmd, owner_only=True)
