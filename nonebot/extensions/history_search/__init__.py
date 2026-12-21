"""Owner-only, read-only raw history search."""
def setup(ctx):
    async def search(core, args):
        session = core.private_session()
        if not session or not core.is_owner(session):
            return "没有可用的主人会话。"
        hits = await core.search_history(session, args.get("query", ""), limit=5)
        return "\n---\n".join(hit["snippet"] for hit in hits) or "没有找到相关原话。"

    ctx.add_tool("history_search", "按关键词核实主人更早以前说过的原话（仅在需要查证超出近期上下文的旧原话时调用，普通闲聊无需调用）。",
                 {"type":"object", "properties":{"query":{"type":"string"}}, "required":["query"]}, search)
