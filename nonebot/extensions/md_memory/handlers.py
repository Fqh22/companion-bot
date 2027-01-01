"""md_memory 扩展工具、命令、定时任务与前后钩子装配。"""
from __future__ import annotations

import asyncio
import json as _json
import re
from typing import Any


def _cfg_float(cfg: dict, key: str, default: float, *, min_val: float = 0.0) -> float:
    raw = cfg.get(key)
    if raw is None or isinstance(raw, bool):
        return default
    try:
        val = float(raw)
        return max(min_val, val)
    except (TypeError, ValueError):
        return default


def _cfg_int(cfg: dict, key: str, default: int, *, min_val: int = 1) -> int:
    raw = cfg.get(key)
    if raw is None or isinstance(raw, bool):
        return default
    try:
        return max(min_val, int(raw))
    except (TypeError, ValueError):
        return default


def _grams(s: str) -> set[str]:
    t = "".join(str(s or "").split())
    return {t[i:i + 2] for i in range(len(t) - 1)} if len(t) >= 2 else ({t} if t else set())


def _is_dup(title: str, content: str, existing: list[dict]) -> bool:
    g_new = _grams(f"{title} {content}")
    if not g_new:
        return True
    for it in existing:
        g_old = _grams(f"{it['title']} {it['body']}")
        if g_old and len(g_new & g_old) / len(g_new | g_old) >= 0.65:
            return True
    return False


def _search_memories(store: Any, args: dict) -> str:
    hits = store.search(
        str((args or {}).get("query") or ""),
        limit=int((args or {}).get("limit") or 5),
        as_of=str((args or {}).get("as_of") or "").strip(),
    )
    if not hits:
        return "未在 Markdown 记忆库中检索到相关条目。"
    return "\n\n".join(
        f"[{h['id']}] {h['title']}（{h['valid_from'][:10]}）\n{h['body']}" for h in hits
    )


def _save_memory(store: Any, args: dict) -> str:
    from app_core.host.tool_policy import ToolResult
    title = str((args or {}).get("title") or "").strip()
    content = str((args or {}).get("content") or "").strip()
    if not title or not content:
        return ToolResult("title 和 content 不能为空。", status="failed")
    tags = (args or {}).get("tags") or []
    supersedes = str((args or {}).get("supersedes") or "").strip()
    related = (args or {}).get("related") or []
    src_ids: list[int] = []
    try:
        from app_core.runtime import ACTIVE_INBOUND_ID

        mid = int(ACTIVE_INBOUND_ID.get() or 0)
        if mid > 0:
            src_ids = [mid]
    except Exception:  # noqa: BLE001
        src_ids = []
    try:
        meta = store.save(
            title,
            content,
            tags=tags if isinstance(tags, list) else [],
            supersedes=supersedes,
            related=related if isinstance(related, list) else [],
            source_msg_ids=src_ids,
        )
    except ValueError as e:
        return ToolResult(str(e), status="failed")
    extra = f"（已取代旧记忆 {supersedes}）" if supersedes else ""
    if meta.get("related"):
        extra += f"（关联 {len(meta['related'])} 条）"
    return ToolResult(f"已保存 Markdown 记忆 [{meta['id']}] {meta['title']}{extra}", target=meta["id"])


async def _run_auto_recall(ctx: Any, store: Any, view: dict) -> str:
    from extensions.md_memory.shadow import run_recall_hook

    return await run_recall_hook(ctx, store, view, mode="live")


async def _extract_memories(ctx: Any, store: Any, session: str) -> None:
    from app_core.storage import forget_policy

    if not hasattr(ctx.core, "history") or not hasattr(ctx.core, "complete_summary"):
        return
    rows = await ctx.core.history(session, max_items=12, max_chars=2400)
    if len(rows) < 2:
        return
    from extensions.md_memory.drafts import sources
    user_ids = {int(r["id"]) for r in rows if r.get("role") == "user" and r.get("id")}
    dialog = "\n".join(
        f"#{r.get('id', 0)} {'他' if r.get('role') == 'user' else '我'}：{str(r.get('content') or '')[:300]}"
        for r in rows
    )
    system = (
        "你负责从最近对话里提炼 0-2 条真正值得长期记住的新事实、重要决定、偏好或明确计划。"
        "跳过寒暄、一次性闲聊、模糊猜测以及无关第三方的事；不确定就不记。"
        "每一项用 source_msg_ids 列出直接依据的用户消息编号（# 后整数）。"
        '只输出 JSON 数组：[{"title":"<=16字标题","content":"1-2句事实","tags":["标签"]}]，没有值得记的就输出 []。'
    )
    raw = await ctx.core.complete_summary(
        [{"role": "system", "content": system}, {"role": "user", "content": dialog}],
        max_tokens=400,
    )
    m = re.search(r"\[[\s\S]*\]", str(raw or ""))
    if not m:
        return
    entries = _json.loads(m.group(0))
    if not isinstance(entries, list):
        return
    existing = await asyncio.to_thread(store.list_items, None)
    for item in entries[:2]:
        if not isinstance(item, dict):
            continue
        title = str(item.get("title") or "").strip()[:40]
        content = str(item.get("content") or "").strip()[:400]
        if not title or not content:
            continue
        mids = sources(item, user_ids)
        if forget_policy.is_suppressed(text=f"{title}\n{content}", msg_ids=mids):
            continue
        if _is_dup(title, content, existing):
            continue
        tags = item.get("tags") if isinstance(item.get("tags"), list) else []
        meta = await asyncio.to_thread(store.save, title, content, tags=tags, source_msg_ids=mids)
        from app_core.host import audit
        audit.record("md_mem_save", target=meta["id"], actor="system", status="done", session=session)
        existing.append({"id": meta["id"], "title": title, "body": content})


def register_handlers(ctx: Any, store: Any) -> None:
    if bool(ctx.config.get("tools_enabled", True)):
        ctx.add_tool(
            "md_mem_search",
            "用本地 FTS5 全文检索 Markdown 长期记忆与知识笔记（仅在需要核实旧事或查找保存过的笔记时调用，日常闲聊无需调用；支持 as_of=YYYY-MM-DD 按日期回溯）。",
            {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "检索关键词"},
                    "limit": {"type": "integer", "description": "返回条数，默认 5"},
                    "as_of": {"type": "string", "description": "可选，回溯某天（YYYY-MM-DD）当时有效的记忆"},
                },
                "required": ["query"],
            },
            lambda core, args: _search_memories(store, args),
            read_only=True,
        )
        ctx.add_tool(
            "md_mem_read",
            "按编号读取某条 Markdown 记忆的完整内容与 Frontmatter。",
            {"type": "object", "properties": {"id": {"type": "string"}}, "required": ["id"]},
            lambda core, args: store.read(str((args or {}).get("id") or "")),
            read_only=True,
        )
        ctx.add_tool(
            "md_mem_save",
            "写入一条长期稳定的事实、决定、偏好或值得留存的知识笔记（可用 tags 区分类型，不记录未定论的临时猜测）；若后续推翻或更新旧结论，必须填 supersedes=旧编号 将旧条目失效。",
            {
                "type": "object",
                "properties": {
                    "title": {"type": "string"},
                    "content": {"type": "string"},
                    "tags": {"type": "array", "items": {"type": "string"}},
                    "supersedes": {"type": "string", "description": "可选，被本条取代的旧记忆编号"},
                    "related": {"type": "array", "items": {"type": "string"}, "description": "可选，关联的已有记忆编号列表（自动双向挂链）"},
                },
                "required": ["title", "content"],
            },
            lambda core, args: _save_memory(store, args),
            read_only=False,
        )

    async def _cmd(cctx) -> str:
        arg = (cctx.args or "").strip()
        if not arg or arg == "list":
            items = store.list_active(15)
            if not items:
                return "Markdown 记忆库目前为空。"
            return "\n".join(f"[{it['id']}] {it['title']} ({it['valid_from']})" for it in items)
        if arg == "rebuild":
            n = await asyncio.to_thread(store.rebuild, repair=True)
            issues = store.issues()
            if store.index.issue:
                return "\n".join(issues)
            return "\n".join([f"FTS5 索引重建完成，共索引 {n} 份 Markdown 文件。", *issues])
        if arg.startswith("search "):
            return _search_memories(store, {"query": arg[7:].strip()})
        if arg.startswith("asof "):
            parts = arg[5:].strip().split(" ", 1)
            if len(parts) < 2:
                return "用法：/mdmem asof YYYY-MM-DD 关键词"
            return _search_memories(store, {"as_of": parts[0], "query": parts[1]})
        if arg == "shadow":
            if not getattr(cctx, "is_owner", False):
                return "仅主人可查看记忆影子日志。"
            from extensions.md_memory.shadow import summarize_shadow

            return summarize_shadow(ctx.data_dir, store=store)
        return "用法：/mdmem [list | search <词> | asof <日期> <词> | rebuild | shadow]"

    ctx.add_command("mdmem", "Markdown 记忆库：/mdmem [list | search | asof | rebuild | shadow]", _cmd)

    async def _cmd_digest(cctx) -> str:
        from extensions.md_memory import digest as _digest

        core_port = ctx.resolve("core_memory")
        arg = str(cctx.args or "").strip()
        if not arg:
            return await _digest.generate(ctx.core, store, ctx.data_dir, cctx.session, days=7, core_port=core_port)
        parts = arg.split(maxsplit=1)
        sub = parts[0].lower()
        rest = parts[1].strip() if len(parts) > 1 else ""
        if sub == "show":
            return _digest.show(ctx.data_dir, cctx.session)
        if sub == "drop":
            return _digest.drop(ctx.data_dir)
        if sub == "keep":
            return await asyncio.to_thread(
                _digest.keep, store, ctx.data_dir, rest, session=cctx.session, core_port=core_port
            )
        if sub.isdigit():
            return await _digest.generate(ctx.core, store, ctx.data_dir, cctx.session, days=int(sub), core_port=core_port)
        return "用法：/digest [天数(1-30) | show | keep <编号|all> | drop]"

    ctx.add_command("digest", "人审记忆轻沉淀：/digest [天数 | show | keep <编号|all> | drop]", _cmd_digest, owner_only=True)
    ctx.add_job("reindex", 4, 20, lambda core, send=None: store.rebuild(), window_minutes=180)

    wd_cfg = ctx.config.get("weekly_digest")
    if isinstance(wd_cfg, dict) and bool(wd_cfg.get("enabled", False)):
        wd_weekday = max(0, min(6, int(wd_cfg.get("weekday", 6) if wd_cfg.get("weekday") is not None else 6)))
        wd_hour = max(0, min(23, int(wd_cfg.get("hour", 21) if wd_cfg.get("hour") is not None else 21)))
        wd_minute = max(0, min(59, int(wd_cfg.get("minute", 0) if wd_cfg.get("minute") is not None else 0)))
        wd_days = max(1, min(30, int(wd_cfg.get("days", 7) or 7)))
        wd_channel = str(wd_cfg.get("channel") or "qq").strip().lower()
        wd_fallback = str(wd_cfg.get("fallback_channel") or "feishu").strip().lower()

        async def _weekly_digest_job(core, send=None):
            del send
            from extensions.md_memory import digest as _digest

            res = await _digest.run_weekly_draft(
                core, store, ctx.data_dir,
                days=wd_days, channel=wd_channel, fallback_channel=wd_fallback,
                core_port=ctx.resolve("core_memory"), weekday=wd_weekday,
            )
            ctx.logger.info(
                "[md_memory] weekly_digest status=%s channel=%s candidates=%s",
                res.get("status"), res.get("channel", ""), res.get("candidates", 0),
            )
            return res

        ctx.add_job("weekly_digest", wd_hour, wd_minute, _weekly_digest_job, window_minutes=180)

    from extensions.md_memory.drafts import redact
    from extensions.md_memory.idle_stager import IdleStager
    from extensions.md_memory.shadow import (
        CooldownTracker,
        parse_recall_mode,
        redact_shadow,
        render_topic_index,
        run_recall_hook,
    )

    recall_mode = parse_recall_mode(ctx.config.get("auto_recall", False))
    recall_arbiter = str(ctx.config.get("recall_arbiter") or "rule").strip().lower()
    if recall_arbiter not in ("rule", "llm"):
        recall_arbiter = "rule"
    shadow_llm = bool(ctx.config.get("shadow_llm", False))
    cooldown_hours = _cfg_float(ctx.config, "mention_cooldown_hours", 48.0, min_val=0.0)
    cooldown = CooldownTracker(ctx.data_dir, ttl_hours=cooldown_hours)
    topic_index = bool(ctx.config.get("topic_index", False))
    auto_extract = bool(ctx.config.get("auto_extract", False))
    auto_extract_every = _cfg_int(ctx.config, "auto_extract_every", 6, min_val=1)
    idle_cfg = ctx.config.get("idle_digest")
    idle_map = idle_cfg if isinstance(idle_cfg, dict) else {}
    idle_enabled = bool(idle_map.get("enabled", False))
    stager = IdleStager(
        ctx.data_dir,
        idle_minutes=_cfg_float(idle_map, "idle_minutes", 30.0, min_val=0.0),
        min_messages=_cfg_int(idle_map, "min_messages", 4, min_val=2),
        days=_cfg_int(idle_map, "days", 3, min_val=1),
    )
    turn_counts: dict[str, int] = {}
    pending_mentions: dict[str, str] = {}

    async def _before_prompt_stable(view: dict) -> str:
        if not topic_index or not view.get("owner"):
            return ""
        return await asyncio.to_thread(render_topic_index, store)

    async def _before_prompt(view: dict) -> str:
        if recall_mode == "off":
            return ""
        return await run_recall_hook(
            ctx, store, view,
            mode=recall_mode, arbiter=recall_arbiter,
            shadow_llm=shadow_llm, cooldown=cooldown,
            pending_mentions=pending_mentions, rid=str(view.get("rid") or ""),
        )

    async def _after_turn(view: dict) -> None:
        if not view.get("owner"):
            return
        rid = str(view.get("rid") or "")
        if rid:
            ref = pending_mentions.pop(rid, "")
            if ref and str(view.get("reply") or view.get("reply_text") or "").strip():
                cooldown.touch(ref)
        user_text = str(view.get("user_text") or "").strip()
        if not user_text or user_text.startswith("/"):
            return
        session = str(view.get("session") or "")
        if not session:
            return
        if idle_enabled:
            stager.on_turn(ctx.core, store, session, core_port=ctx.resolve("core_memory"))
        if not auto_extract:
            return
        cnt = turn_counts.get(session, 0) + 1
        turn_counts[session] = cnt
        if cnt % auto_extract_every != 0:
            return
        if hasattr(ctx.core, "spawn_background"):
            from app_core.host import audit
            if audit.write_needs_approval("md_mem_save", {"tools": ctx.tool_config}):
                return
            ctx.core.spawn_background(_extract_memories(ctx, store, session))

    def _scrub_artifacts(_view: dict) -> None:
        redact(ctx.data_dir)
        redact_shadow(ctx.data_dir, store=store)
        cooldown.prune_suppressed(store=store)

    ctx.add_hook("startup", _scrub_artifacts)
    ctx.add_hook("forgotten", _scrub_artifacts)
    ctx.add_hook("shutdown", lambda _view: stager.cancel_all())
    ctx.add_hook("before_prompt_stable", _before_prompt_stable)
    ctx.add_hook("before_prompt", _before_prompt)
    ctx.add_hook("after_turn", _after_turn)
