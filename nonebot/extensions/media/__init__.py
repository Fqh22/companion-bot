"""Opt-in adapters for channel speech IO and proactive voice_send tool."""


def setup(ctx):
    from extensions.media import asr, tts

    ctx.provide("media.asr", asr)
    ctx.provide("media.tts", tts)

    async def _voice_send(core, args: dict) -> str:
        text = " ".join(str((args or {}).get("text") or "").split()).strip()
        if not text:
            return "语音内容不能为空。"
        from app_core.runtime import ACTIVE_SESSION

        session = ACTIVE_SESSION.get() or (core.private_session() if hasattr(core, "private_session") else "")
        if not hasattr(core, "queue_voice"):
            return "当前环境不支持主动发语音，请直接用文字回复。"
        ok = core.queue_voice(session or "_default", text[:300])
        if not ok:
            return "这一轮已经安排过一条语音了，其余内容直接用文字补充即可。"
        return "语音已安排发送。如无需补充文字，直接返回空内容结束本轮即可，不要复述语音内容。"

    if bool(ctx.config.get("voice_tool", True)):
        ctx.add_tool(
            "voice_send",
            "直接发一条语音消息给对方。短句闲聊、吐槽、安慰、晚安用嘴说更自然时调用；含代码、链接或数字列表时继续打字。每轮最多一条。",
            {
                "type": "object",
                "properties": {
                    "text": {"type": "string", "description": "要说出来的口语短句（≤300 字）"},
                },
                "required": ["text"],
            },
            _voice_send,
            read_only=False,
            public=False,
            per_turn_cap=1,
        )
