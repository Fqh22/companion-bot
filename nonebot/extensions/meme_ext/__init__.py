"""外置扩展：meme_ext（表情包发送与统计）。

在 kernel.mode=minimal 下把表情包能力作为可插拔扩展按需挂载；
直接复用原有 meme_packs 目录与本地元数据匹配。

启用方式：在 config.yaml 的 extensions.enabled 中加入 "meme_ext"。
"""
from __future__ import annotations


def setup(ctx) -> None:
    from extensions.meme_ext import meme

    async def _meme_tool(core, args: dict, images: list[str]) -> str:
        query = str((args or {}).get("query") or "").strip()
        if not query:
            return "请提供想表达的情绪或场景关键词。"
        path, mode, score = await meme.find_ex(query)
        if not path:
            return f"没找到合适的表情包（{query}）。"
        images.append(str(path))
        return f"已选好表情包（{mode}，相似度 {score:.2f}），会随本轮一起发出去，无需文字描述。"

    ctx.add_tool(
        "meme_send",
        "发一张表情包。开玩笑、自嘲、情绪明显或一句话太干时使用，每轮最多一张。",
        {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "情绪或场景描述，如 开心/无语到笑/代码又报错了"}
            },
            "required": ["query"],
        },
        _meme_tool,
        read_only=False,
        public=True,
        irreversible=True,
        per_turn_cap=1,
    )

    async def _cmd_meme_stats(cctx) -> str:
        s = meme.stats()
        hits = s.get("hits") or {}
        return (
            f"表情包统计：总计 {s.get('total', 0)} 张｜"
            f"语义命中 {hits.get('semantic', 0)}｜分类回退 {hits.get('category', 0)}｜未命中 {hits.get('none', 0)}"
        )

    ctx.add_command("meme_ext_stats", "查看表情包命中统计", _cmd_meme_stats)
