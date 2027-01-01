"""Owner-only, read-only unified recall tool (Codex-style neutral interface)."""
from __future__ import annotations

from datetime import datetime

API_VERSION = 1

_MAX_CHARS = 1200


def setup(ctx) -> None:
    async def _recall(core, args: dict) -> str:
        session = core.private_session()
        if not session or not core.is_owner(session):
            return "No past context available."
        query = str((args or {}).get("query") or "").strip()
        if not query:
            return "Empty query."
        try:
            limit = max(1, min(5, int((args or {}).get("limit") or 4)))
        except (TypeError, ValueError):
            limit = 4

        lines: list[str] = []
        seen: set[str] = set()

        mem = ctx.resolve("memory")
        if mem is not None:
            try:
                items = await mem.recall(query, limit=min(3, limit))
            except Exception:  # noqa: BLE001
                items = []
            for it in items:
                text = " ".join(str(getattr(it, "text", "") or "").split())[:220]
                if text and text not in seen:
                    seen.add(text)
                    payload = getattr(it, "payload", None) or {}
                    if payload.get("sensitive"):
                        prefix = "[note|敏感·除非对方主动细问否则勿展开]"
                    elif payload.get("status") == "resolved":
                        prefix = "[note|已完结·背景参考]"
                    elif payload.get("kind") == "habit":
                        prefix = "[note|相处习惯·隐式顺从勿复述]"
                    else:
                        prefix = "[note]"
                    lines.append(f"{prefix} {text}")

        try:
            anchor = int((getattr(core, "_history_anchors", None) or {}).get(session, 0) or 0)
            hits = await core.search_history(
                session, query, limit=limit, context_window=1,
                roles=("user",), context_roles=("user", "assistant"), min_chars=8,
                before_id=anchor,
            )
        except Exception:  # noqa: BLE001
            hits = []
        for hit in hits:
            body = " ".join(str(hit.get("content") or "").split())[:180]
            if not body or body in seen:
                continue
            seen.add(body)
            raw_snip = str(hit.get("snippet") or "").strip()
            if raw_snip:
                entry = " | ".join(ln.strip()[:160] for ln in raw_snip.splitlines() if ln.strip())[:280]
                lines.append(entry)
                continue
            ts = hit.get("ts")
            try:
                stamp = datetime.fromtimestamp(float(ts)).strftime("%Y-%m-%d") if ts else ""
            except (TypeError, ValueError, OSError):
                stamp = ""
            prefix = f"[{stamp}] " if stamp else ""
            lines.append(f"{prefix}{body}")

        if not lines:
            return "No matching past notes or messages."
        out: list[str] = []
        used = 0
        for line in lines:
            if out and used + len(line) + 1 > _MAX_CHARS:
                break
            out.append(line)
            used += len(line) + 1
        return "\n".join(out)[:_MAX_CHARS]

    ctx.add_tool(
        *tool_spec(ctx.config),
        _recall,
        read_only=True,
        public=False,
    )


def tool_spec(config):
    guidance = ("Prefer one focused search. If empty, try one different keyword when useful, "
                "then acknowledge uncertainty. " if config.get("recall_guidance", True) else "")
    return (
        "recall",
        "Look up the user's older notes or messages by keyword only when the current conversation lacks "
        "a needed fact. " + guidance + "Do not search personal history just because someone else's story "
        "sounds similar. Answer factual lookups with just the requested facts, without anecdotes or "
        "links to other events. Never announce tool use or volunteer sensitive notes.",
        {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Keyword or short phrase to look up"},
                "limit": {"type": "integer", "description": "Max items (1-5, default 4)"},
            },
            "required": ["query"],
        },
    )
