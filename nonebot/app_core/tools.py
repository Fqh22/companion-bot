"""[orchestration] LLM 工具定义与执行（OpenAI function calling 格式）。"""
from __future__ import annotations

import asyncio
from contextvars import ContextVar
import logging

from app_core import audit, diary, kb, learn, meme, remind, turn_journal, web, wiki
from app_core.round_timing import current
from app_core.tool_policy import BUILTIN_POLICIES, PUBLIC_TOOLS, READ_ONLY_TOOLS

log = logging.getLogger("qqbot.tools")
ACTIVE_SESSION: ContextVar[str] = ContextVar("tools_active_session", default="")

TOOLS = [
    {"type": "function", "function": {
        "name": "note_write",
        "description": "把一条值得长期保留的知识或做法写成笔记。学到新知识、被教了一个做法、或搞清楚了之前没懂的问题时主动调用，不要等复盘。写成能照着用的手册，不是读书笔记：什么情况下用、具体怎么做、别怎么做以及为什么。超过 800 字就拆成几页，别堆在一页里。",
        "parameters": {"type": "object", "properties": {
            "title": {"type": "string", "description": "短而具体的标题"},
            "content": {"type": "string",
                        "description": "正文。分点写：① 什么时候用 ② 怎么做（带关键数字）③ 别做：…（因为…）"},
            "tag": {"type": "string",
                    "description": "可选分类，如 技术/他的偏好/面试；写项目名，他以后能按项目查到"},
            "stale_days": {"type": "integer",
                           "description": "这条知识多久会过时（天）。价格/行情/在售 14；版本/发布/新功能 30；公司或岗位近况、政策 90；长期有效的道理、他的偏好、做事方法 0（默认）"}},
            "required": ["title", "content"]}}},
    {"type": "function", "function": {
        "name": "note_list",
        "description": "列出最近写过的学习笔记。",
        "parameters": {"type": "object", "properties": {}}}},
    {"type": "function", "function": {
        "name": "web_search",
        "description": "联网搜索。需要查实时信息、新闻、最新版本、你不确定的事实，或者想确认某件事时用。",
        "parameters": {"type": "object", "properties": {
            "query": {"type": "string", "description": "搜索词，具体一点更好，1-128 字"},
            "count": {"type": "integer", "description": "返回几条，默认 5，最多 10"}},
            "required": ["query"]}}},
    {"type": "function", "function": {
        "name": "web_open",
        "description": "打开一个网页读正文；值得记的内容会提炼成学习笔记。",
        "parameters": {"type": "object", "properties": {"url": {"type": "string"}},
                       "required": ["url"]}}},
    {"type": "function", "function": {
        "name": "diary_read",
        "description": "读某天的日记，day 为 YYYY-MM-DD，留空读最近一篇。",
        "parameters": {"type": "object", "properties": {"day": {"type": "string"}}}}},
    {"type": "function", "function": {
        "name": "kb_read",
        "description": "打开知识索引里的一页看全文。索引里列出的标题都能打开；用户问起之前记过的做法、结论时先用它。",
        "parameters": {"type": "object", "properties": {
            "title": {"type": "string", "description": "索引里的标题，也可以只写关键词"}},
            "required": ["title"]}}},
    {"type": "function", "function": {
        "name": "kb_search",
        "description": "在知识库里按意思搜索（索引里没有合适的标题时用）。返回最相关的几段原文。",
        "parameters": {"type": "object", "properties": {
            "query": {"type": "string", "description": "要搜的内容，一句具体的话"}},
            "required": ["query"]}}},
    {"type": "function", "function": {
        "name": "memory_search",
        "description": "按关键词检索长期记忆摘要。默认不自动塞旧记忆，聊到过去的事、以前提过的决定或背景时主动调用。",
        "parameters": {"type": "object", "properties": {"query": {"type": "string"}},
                       "required": ["query"]}}},
    {"type": "function", "function": {
        "name": "memory_read",
        "description": "把某条长期记忆的全文读出来。想还原总结细节时调用。",
        "parameters": {"type": "object", "properties": {
            "query": {"type": "string", "description": "想找的那件事，一句话"}},
            "required": ["query"]}}},
    {"type": "function", "function": {
        "name": "history_search",
        "description": "直接检索历史聊天原话（带前后上下文）。当他问起更早以前说过的具体话、数字、IP、价格、截图或某次讨论的原委，而当前窗口里没有时，优先调用这个查原话，不要凭印象猜。",
        "parameters": {"type": "object", "properties": {
            "query": {"type": "string", "description": "关键词，多个词用空格分开"},
            "limit": {"type": "integer", "description": "返回几条命中片段，默认 5"}},
            "required": ["query"]}}},
    {"type": "function", "function": {
        "name": "remind_me",
        "description": "给对方设一个一次性提醒，到点主动发消息。用户说「明天九点提醒我」「一小时后叫我」时调用。时间要你算好，用 YYYY-MM-DD HH:MM 格式。",
        "parameters": {"type": "object", "properties": {
            "text": {"type": "string", "description": "到点要说的内容，简短具体"},
            "when": {"type": "string",
                     "description": "触发时间，YYYY-MM-DD HH:MM（24 小时制，本地时间）"}},
            "required": ["text", "when"]}}},
    {"type": "function", "function": {
        "name": "remind_list",
        "description": "列出还没到点的提醒（方括号里是编号）。",
        "parameters": {"type": "object", "properties": {}}}},
    {"type": "function", "function": {
        "name": "remind_cancel",
        "description": "取消一条还没到点的提醒。用户说「那个提醒不用了 / 取消掉」时调用；不知道编号就先调 remind_list 看。",
        "parameters": {"type": "object", "properties": {
            "id": {"type": "integer",
                   "description": "提醒编号，就是 remind_list 里方括号中的数字"}},
            "required": ["id"]}}},
    {"type": "function", "function": {
        "name": "meme_send",
        "description": "发一张表情包。他开玩笑、你自嘲、情绪明显、或者一句话太干时优先用它，别只用文字。query 写一句具体的话描述你想表达的情绪或场景（比如「被夸得很爽」「无语到笑」「累得想躺」「代码又报错了」），比只写分类名准得多；写完不用再描述这张图。每轮最多一张，别连着发。",
        "parameters": {"type": "object", "properties": {
            "query": {"type": "string", "description": "关键词或分类，比如 开心/技术/困"}},
            "required": ["query"]}}},
    {"type": "function", "function": {
        "name": "voice_send",
        "description": "直接发一条语音消息给对方。不需要等对方先发语音——你觉得这句话用嘴说比打字更自然、更有温度或更有感觉时（短句、闲聊、吐槽、安慰、晚安都可以），直接调它；含代码、链接或一堆数字时继续打字。每轮最多发一条，发完不用在文字里重复同一句话。",
        "parameters": {"type": "object", "properties": {
            "text": {"type": "string", "description": "要说出来的口语内容，自然流畅，不带 Markdown 和表情符号"}},
            "required": ["text"]}}},
]


# 单次工具返回的上限：超了截断并说明，别让一条记忆撑满上下文。
MAX_RESULT_CHARS = 2000


async def _note_write(core, args, images) -> str:
    try:
        sd = int(args.get("stale_days") or 0)
    except Exception:
        sd = 0
    port = core._memory_port() if hasattr(core, "_memory_port") else None
    if port is not None:
        from app_core.memory_port import MemoryItem

        return await port.remember(MemoryItem(
            type="knowledge", text=args.get("content", ""),
            source="note_write",
            payload={"title": args.get("title", ""), "tag": args.get("tag", ""),
                     "stale_days": max(0, sd)}))
    return learn.note_write(args.get("title", ""), args.get("content", ""),
                            args.get("tag", ""), stale_days=max(0, sd))


async def _note_list(core, args, images) -> str:
    items = learn.note_list()
    return "\n".join(items) if items else "还没有学习笔记"


async def _web_search(core, args, images) -> str:
    return await web.search(args.get("query", ""), args.get("count", 5) or 5)


async def _web_open(core, args, images) -> str:
    return await web.web_open(core, args.get("url", ""))


async def _diary_read(core, args, images) -> str:
    day = (args.get("day") or "").strip()
    if not day:
        days = diary.list_days(1)
        day = days[0] if days else ""
    return diary.read(day) if day else "还没有日记"


async def _kb_read(core, args, images) -> str:
    return wiki.read(args.get("title", ""))


async def _kb_search(core, args, images) -> str:
    hits = await kb.search_meta(args.get("query", ""), 4)
    if not hits:
        return "知识库里没搜到相关内容"
    return "\n\n".join(
        (f"【{h['path']}{h.get('label') or ''}】\n" if h.get("path") else "") + h["text"]
        for h in hits)


async def _memory_read(core, args, images) -> str:
    return await core.memory.read_full(args.get("query", ""))


async def _memory_search(core, args, images) -> str:
    """工具入口也走记忆契约（P3）；read_full 是全文读，不在 recall 契约里，保持原样。"""
    port = core._memory_port() if hasattr(core, "_memory_port") else None
    if port is not None:
        items = await port.recall(args.get("query", ""), ("fact",), 5)
        return "\n".join(f"- {i.text[:200]}" for i in items) if items else "没想起相关的事"
    rows = await core.memory.recall(args.get("query", ""), 5)
    return "\n".join(f"- {r['text'][:200]}" for r in rows) if rows else "没想起相关的事"


async def _history_search(core, args, images) -> str:
    """直接按关键词翻查主人会话的历史原话片段（带前后上下文）。"""
    q = str(args.get("query") or "").strip()
    if not q:
        return "请给个具体关键词"
    try:
        lim = int(args.get("limit") or 5)
    except Exception:
        lim = 5
    session = core.private_session() if hasattr(core, "private_session") else ""
    if not session or not hasattr(core, "search_history"):
        return "历史检索暂不可用"
    hits = await core.search_history(session, q, limit=lim, context_window=2)
    if not hits:
        return "历史原话里没翻到相关记录"
    return "\n---\n".join(h["snippet"] for h in hits)


async def _remind_me(core, args, images) -> str:
    return remind.add(args.get("text", ""), args.get("when", ""))


async def _remind_list(core, args, images) -> str:
    return remind.describe_pending()


async def _remind_cancel(core, args, images) -> str:
    try:
        rid = int(args.get("id") or 0)
    except Exception:
        return "编号要是数字，先调 remind_list 看方括号里的数字"
    return remind.cancel(rid)


async def _meme_send(core, args, images) -> str:
    path, mode, score = await meme.find_ex(args.get("query", ""))
    if not path:
        return "表情包库里没找到"
    if images is not None:
        images.append(path)
    if mode == "semantic":
        return f"已发了一张表情包（语义匹配 {score:.2f}）"
    return "已发了一张表情包（没找到贴合的，按分类挑的，可能不太对味）"


async def _voice_send(core, args, images) -> str:
    text = " ".join(str(args.get("text") or "").split()).strip()
    if not text:
        return "语音内容不能为空"
    session = ACTIVE_SESSION.get() or (core.private_session() if hasattr(core, "private_session") else "")
    if not hasattr(core, "queue_voice"):
        return "当前环境不支持主动发语音，请直接用文字回复"
    ok = core.queue_voice(session or "_default", text[:300])
    if not ok:
        return "这一轮已经安排过一条语音了，其余内容直接用文字补充即可"
    return "语音已安排发送。直接返回空内容结束本轮即可，不要输出“（语音已发）”或复述语音内容。"


# 工具名 → 实现。新增时登记 schema、实现与权限策略，由模块加载自检。
HANDLERS = {
    "note_write": _note_write,
    "note_list": _note_list,
    "web_search": _web_search,
    "web_open": _web_open,
    "diary_read": _diary_read,
    "kb_read": _kb_read,
    "kb_search": _kb_search,
    "memory_read": _memory_read,
    "memory_search": _memory_search,
    "history_search": _history_search,
    "remind_me": _remind_me,
    "remind_list": _remind_list,
    "remind_cancel": _remind_cancel,
    "meme_send": _meme_send,
    "voice_send": _voice_send,
}


async def execute(core, name: str, args: dict, images: list[str] | None = None,
                  approved: bool = False, *, request_id: str = "", session: str = "") -> str:
    """执行一个工具。images 是本轮回复要附带的图片，由调用方持有，避免跨会话串图。

    `approved=True` 只由 `/approve <id>` 重放时传入：开了 `tools.require_approval`
    之后，模型自己不能悄悄写入，必须主人显式批准。默认关闭，旧行为不变。
    """
    handler = HANDLERS.get(name)
    if name.startswith("mcp__"):
        # 只读外部工具：失败降级成一句话，不影响本轮（server 起不来 / 超时 / 协议错）
        try:
            from app_core import mcp as mcp_mod
            return await mcp_mod.call(name, args)
        except Exception as e:  # noqa: BLE001
            log.warning("MCP 调用失败 %s：%s", name, e)
            return f"外部工具暂时不可用：{e}"
    if handler is None:
        return f"未知工具：{name}"
    side = name in audit.SIDE_EFFECT_TOOLS
    if side and not approved:
        # 授权门是权限边界，失败必须**关**：检查或登记任何一个失败，都当没批准。
        # 以前这里把异常吞成 side=False，等于审批系统一出故障，写工具就绕开门执行。
        try:
            needs = audit.requires_approval(name)
        except Exception as e:  # noqa: BLE001
            log.warning("授权状态检查失败，写操作已阻止：%s", e)
            return "授权状态检查失败，这次没有执行（见日志）。"
        if needs:
            # 提交阶段就把提醒时间冻成绝对时间：批准时再解析「明天九点」会按
            # 批准那一刻重算，跨午夜就晚一天（2026-11-22）。
            args = dict(args or {})
            frozen_when = ""
            if name == "remind_me" and args.get("when"):
                try:
                    args["when"] = remind.freeze_when(str(args["when"]))
                    frozen_when = str(args["when"])
                except Exception as e:  # noqa: BLE001
                    log.debug("提醒时间冻结失败（照原样登记）：%s", e)
            try:
                timing_now = current.get()
                t_id = timing_now.rid if timing_now is not None else ""
                rid = audit.propose(name, args, session=session, turn_id=t_id)
            except Exception as e:  # noqa: BLE001
                log.warning("授权登记失败，写操作已阻止：%s", e)
                return "授权登记失败，这次没有执行（见日志）。"
            ret = (f"这一步会改动东西，需要你授权：发 /approve {rid}"
                   "（10 分钟内有效）。不发就不做。")
            if frozen_when:
                ret += f"\n提醒时间：{frozen_when}（批准时按这个时间执行，不会重算）"
            return ret
    # 工具使用埋点：只记名字和成败，用来决定「砍哪些」——没有数据时砍工具是拍脑袋。
    try:
        import json as _json
        import time as _t

        from app_core import paths as _p

        with (_p.DATA / "tool_usage.jsonl").open("a", encoding="utf-8") as f:
            f.write(_json.dumps({"ts": _t.time(), "tool": name},
                                ensure_ascii=False) + "\n")
    except Exception:  # noqa: BLE001
        pass
    def _before_snapshot(tool_name: str, tool_args: dict) -> str:
        try:
            if tool_name == "remind_cancel":
                return remind.describe_pending()[:200]
            if tool_name == "note_write":
                title = str((tool_args or {}).get("title") or "").strip()
                if title:
                    hits = [n for n in learn.note_list() if title in n]
                    return ("已存在：" + ", ".join(hits[:3]))[:200] if hits else "新笔记"
        except Exception:  # noqa: BLE001
            pass
        return ""

    before = _before_snapshot(name, args) if side else ""

    def _log(status: str, after: str = "") -> None:
        if not side:
            return
        try:
            if approved and request_id:
                audit.finish_execution(request_id, status, before=before, after=after)
            else:
                timing_now = current.get()
                t_note = f"turn={timing_now.rid}" if timing_now is not None else ""
                audit.record(name, target=audit.target_of(name, args),
                             actor=("owner" if approved else "model"),
                             status=status, before=before, after=after,
                             request_id=request_id, session=session, note=t_note)
        except Exception:  # noqa: BLE001
            pass

    session_token = ACTIVE_SESSION.set(session) if session else None
    try:
        timing = current.get()
        if side and timing is not None and timing.journal:
            out = await turn_journal.run_tool(
                timing.rid, name, lambda: handler(core, args, images))
        else:
            out = await handler(core, args, images)
    except asyncio.CancelledError:
        _log("unknown", "cancelled")
        raise
    except (ValueError, TypeError, KeyError) as e:
        # 参数错要能自我纠正：告诉它「格式不对」，不是「执行失败」。
        _log("failed", str(e))
        return f"参数不对：{e}（检查格式再试一次）"
    except Exception as e:  # noqa: BLE001
        is_timeout = "Timeout" in type(e).__name__
        _log("unknown" if is_timeout else "failed", f"{type(e).__name__}: {e}")
        if is_timeout:
            return f"工具超时：{name}（换种说法或稍后再试）"
        return f"工具执行失败：{type(e).__name__}: {e}"
    finally:
        if session_token is not None:
            ACTIVE_SESSION.reset(session_token)
    _log("done", str(out)[:200])
    # 返回截断：memory_read 这类可能返回几千字，直接撑满上下文。
    s = str(out if out is not None else "")
    if len(s) > MAX_RESULT_CHARS:
        s = s[:MAX_RESULT_CHARS] + f"\n（内容太长已截断，原文共 {len(s)} 字）"
    return s


# 启动自检：schema 与实现必须一一对应。漏了这里会立刻炸，而不是等到模型调工具才报未知。
_SCHEMA_NAMES = {t["function"]["name"] for t in TOOLS}
if _SCHEMA_NAMES != set(HANDLERS):
    raise RuntimeError(
        "工具 schema 与实现不一致：" + ", ".join(sorted(_SCHEMA_NAMES ^ set(HANDLERS))))

if _SCHEMA_NAMES != set(BUILTIN_POLICIES):
    raise RuntimeError("工具 schema 与权限策略不一致：" + ", ".join(
        sorted(_SCHEMA_NAMES ^ set(BUILTIN_POLICIES))))
