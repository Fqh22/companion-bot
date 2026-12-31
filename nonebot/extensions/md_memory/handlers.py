"""md_memory 扩展工具、命令、定时任务与前后钩子装配。"""
from __future__ import annotations

import asyncio
import json as _json
import re
from typing import Any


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
    if not view.get("owner"):
        return ""
    user_text = str(view.get("user_text") or "").strip()
    if not user_text or user_text.startswith("/"):
        return ""
    from app_core.storage import forget_policy
    from app_core.storage.memory_port import MemoryItem
    from extensions.md_memory.policy import choose, terms

    recent: list[str] = []
    session = str(view.get("session") or "")
    if session and hasattr(ctx.core, "history"):
        try:
            rows = await ctx.core.history(session, max_items=10, max_chars=1200)
            recent = [
                str(r.get("content") or "").strip()
                for r in rows if r.get("role") == "user" and str(r.get("content") or "").strip()
            ]
            if recent and recent[-1] == user_text:
                recent.pop()
            recent = recent[-6:]
        except Exception:  # noqa: BLE001
            recent = []

    found_ids: set[str] = set()
    for part in [user_text, *recent]:
        words = sorted(terms(part))
        for offset in range(0, len(words), 6):
            q = " ".join(words[offset:offset + 6])
            if not q:
                continue
            for hit in await asyncio.to_thread(store.search, q, limit=5):
                found_ids.add(str(hit["id"]))
    if not found_ids:
        return ""
    matched_items = await asyncio.to_thread(store.get_items, sorted(found_ids))
    candidates = [
        MemoryItem(
            type="fact",
            text=f"{it['title']}：{it['body']}" if it["title"] and it["title"] not in it["body"] else it["body"],
            ref=it["id"],
            confidence=it["confidence"],
            payload={
                "source_role": "user",
                "invalid": False,
                "sensitive": it["sensitive"],
                "source_msg_ids": tuple(it["source_msg_ids"]),
            },
        )
        for it in matched_items
    ]
    if not candidates:
        return ""
    decision = choose(user_text, recent, candidates, owner=True, suppressed=forget_policy.is_suppressed)
    if decision.action == "mention":
        return f"[相关记忆，自然承接即可，勿生硬背诵]\n{decision.context}"
    if decision.action == "verify":
        return f"[记忆核实提示]\n{decision.context}"
    if decision.action == "implicit":
        return f"[表达风格提示，仅顺从勿复述]\n{decision.context}"
    return ""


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
        return "用法：/mdmem [list | search <词> | asof <日期> <词> | rebuild]"

    ctx.add_command("mdmem", "Markdown 记忆库：/mdmem [list | search | asof | rebuild]", _cmd)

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

    auto_recall = bool(ctx.config.get("auto_recall", False))
    auto_extract = bool(ctx.config.get("auto_extract", False))
    auto_extract_every = max(1, int(ctx.config.get("auto_extract_every", 6) or 6))
    turn_counts: dict[str, int] = {}

    async def _before_prompt(view: dict) -> str:
        return await _run_auto_recall(ctx, store, view) if auto_recall else ""

    async def _after_turn(view: dict) -> None:
        if not auto_extract or not view.get("owner"):
            return
        user_text = str(view.get("user_text") or "").strip()
        if not user_text or user_text.startswith("/"):
            return
        session = str(view.get("session") or "")
        if not session:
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

    from extensions.md_memory.drafts import redact
    ctx.add_hook("forgotten", lambda _view: redact(ctx.data_dir))
    ctx.add_hook("before_prompt", _before_prompt)
    ctx.add_hook("after_turn", _after_turn)
