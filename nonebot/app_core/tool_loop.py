"""[orchestration] 工具循环：模型要调工具时就跑它，最多 N 轮。

从 chat.py 抽出来的原因：这是唯一一段「进 messages + 工具表，出文本」的纯流程，
也是失败面最大、改得最勤的地方。抽出来以后能脱离 ChatCore 单测
超时 / 重复调用 / 轮数用尽三条路径。

依赖全部由参数注入：complete / stream 是 LLM 调用，tools_mod 是工具模块。
"""
from __future__ import annotations

import asyncio
import json
import logging
import time

from app_core import self_check
from app_core.round_timing import current as current_timing

from app_core.tool_policy import READ_ONLY_TOOLS, SIDE_EFFECT_TOOLS

log = logging.getLogger("qqbot.tool_loop")

# 只读工具可以在一轮里并发跑；写操作必须串行（同名文件别互相覆盖）。
# 工具目录可提供自己的只读名单与 per_turn_cap_for(name)，默认不设硬编码工具上限。

# 并发时情绪事件可能同时落盘，串起来写（state.json 不是并发安全的）
_mood_lock = asyncio.Lock()


async def _mood(core, kind: str) -> None:
    """让 core 记一笔情绪事件。core 在测试里常是桩，所以什么都吞。"""
    fn = getattr(core, "mood_event", None)
    if fn is None:
        return
    try:
        async with _mood_lock:
            await fn(kind)
    except Exception:  # noqa: BLE001
        pass


async def _exec_one(core, exec_fn, name: str, args: dict, images: list[str],
                    tool_timeout: float) -> str:
    """执行单个工具，把超时/异常都变成「喂回模型的文字」。"""
    t0 = time.perf_counter()
    timing = current_timing.get()
    if timing and name in ("web_search", "web_open", "kb_search", "kb_read"):
        timing.checking += 1
        timing.mark("tool_start")
    else:
        timing = None
    try:
        result = await asyncio.wait_for(exec_fn(core, name, args, images),
                                        timeout=tool_timeout)
    except asyncio.TimeoutError:
        result = (f"工具 {name} 超时（>{tool_timeout:.0f}s），"
                  "换个办法或者直接回答")
        log.warning("工具超时：%s", name)
        await _mood(core, "tool_fail")
    except Exception as e:  # noqa: BLE001
        # 单个工具炸了不该让整轮回复失败：把错误原样喂回模型，它还能换个办法
        result = f"工具 {name} 出错了：{type(e).__name__}: {e}"
        log.warning("工具 %s 异常：%s", name, e)
        await _mood(core, "tool_fail")
    finally:
        if timing:
            timing.checking -= 1
            timing.mark("tool_finish")
    log.info("工具 %s %.0fms 结果 %d 字", name,
             (time.perf_counter() - t0) * 1000, len(result or ""))
    return result or ""


async def run(core, msgs: list[dict], *,
              complete, stream, tools_mod, tools_banned: set[str],
              max_rounds: int, tool_timeout: float, total_timeout: float,
              images: list[str] | None = None,
              on_text=None, on_live_delta=None, on_live_reset=None,
              stats: dict | None = None, show_tool_examples: bool = False) -> str:
    """跑工具循环，返回最终正文（可能为空串，表示模型没给出正文）。

    complete(msgs, tools_arg) -> dict
    stream(msgs, tools_arg, on_text) -> dict
    stats：可选计数器，会填 rounds（跑了几轮 LLM）和 tools（执行了几次工具），
    调用方用它算「这一轮有多费劲」——查三次资料再写长答案，比寒暄累得多。
    """
    st = stats if stats is not None else {}
    st.setdefault("rounds", 0)
    st.setdefault("tools", 0)
    images = images if images is not None else []
    catalog = tools_mod.all_tools() if hasattr(tools_mod, "all_tools") else tools_mod.TOOLS
    tools_arg = [t for t in catalog
                 if (t.get("function") or {}).get("name") not in tools_banned]
    # 发给模型的名单不是执行许可。模型可以回一个清单外、但进程里已注册的工具
    # （外人轮次把 note_list / memory_read 禁掉之后仍可能被点名）。进队列前再核一次。
    allowed = {
        ((t.get("function") or {}).get("name") or "")
        for t in tools_arg
    }
    allowed.discard("")
    work = [dict(m) for m in msgs]
    tool_names = {(t.get("function") or {}).get("name", "") for t in catalog}
    done: dict[str, str] = {}
    started = time.perf_counter()

    candidate: list[str] = []

    async def hold_text(delta: str) -> None:
        # 工具 JSON 可能在正文增量之后才到。未接 on_live_delta 时仍全量缓冲。
        if not candidate and (timing := current_timing.get()):
            timing.mark("model_first")
        candidate.append(delta)
        if on_live_delta:
            await on_live_delta(delta)

    async def publish(message: dict) -> str:
        if message.get("tool_calls") or message.get("stream_finished") is False:
            return ""
        raw = message.get("content") or ""
        text = self_check.clean_reply(raw, tool_names, show_tool_examples=show_tool_examples)
        if raw.strip() != text:
            log.info("回复投递前过滤了内部格式")
        if on_text and text:
            parts = candidate if candidate and "".join(candidate).strip() == text else [text]
            for part in parts:
                await on_text(part)
        return text

    for _ in range(max_rounds):
        if time.perf_counter() - started > total_timeout:
            log.warning("工具总预算 %.0fs 用尽，提前收尾", total_timeout)
            break
        candidate.clear()
        if on_live_reset:
            on_live_reset()
        msg = await stream(work, tools_arg, hold_text) if (on_text or on_live_delta) else await complete(work, tools_arg)
        if msg.get("stream_finished") is False:
            return ""
        st["rounds"] += 1
        calls = msg.get("tool_calls") or []
        if not calls:
            return await publish(msg)
        emitted = (on_live_reset() or "") if on_live_reset else ""
        dropped = msg.get("content") or ""
        if dropped and not emitted:
            log.info("工具轮未投递的中间正文（%d 字）已丢弃，下一轮将完整回复", len(dropped))
        work.append({"role": "assistant",
                     "content": emitted,
                     "tool_calls": calls})
        # 官方要求：带 tools 的请求必须把每轮 reasoning_content 原样回传，
        # 否则后续请求可能 400。关闭思考时该字段为空，不用带。
        if msg.get("reasoning_content"):
            work[-1]["reasoning_content"] = msg["reasoning_content"]
        read_only = (tools_mod.read_only_names() if hasattr(tools_mod, "read_only_names")
                     else getattr(tools_mod, "READ_ONLY_TOOLS", READ_ONLY_TOOLS))
        results: list[str] = [""] * len(calls)
        pending: list[tuple[int, str, dict, str]] = []
        seen: set[str] = set()
        for i, tc in enumerate(calls):
            fn = (tc.get("function") or {})
            name = fn.get("name") or ""
            try:
                args = json.loads(fn.get("arguments") or "{}")
            except Exception:
                args = {}
            if not isinstance(args, dict):
                args = {}
            key = name + "|" + json.dumps(args, sort_keys=True, ensure_ascii=False)[:200]
            cap = (tools_mod.per_turn_cap_for(name)
                   if hasattr(tools_mod, "per_turn_cap_for") else None)
            if key in done:
                results[i] = done[key] + "\n（重复调用已跳过：同样的参数刚执行过）"
                log.info("工具 %s 重复调用被跳过", name)
            elif key in seen:
                results[i] = "（同样的参数这一轮已经调用过，结果见上一条）"
                log.info("工具 %s 本轮重复，已跳过", name)
            elif cap is not None and cap > 0 and st.get("per_tool", {}).get(name, 0) >= cap:
                results[i] = f"这一轮已经调用过 {name} 达到上限，不要重复调用"
                log.info("工具 %s 达到每轮上限，已跳过", name)
            elif name not in allowed:
                results[i] = f"工具 {name} 本轮不在允许名单里，没有执行"
                log.warning("拒绝清单外工具：%s", name)
            else:
                seen.add(key)
                pending.append((i, name, args, key))
                if cap is not None and cap > 0:
                    st.setdefault("per_tool", {})
                    st["per_tool"][name] = st["per_tool"].get(name, 0) + 1

        # 一轮里的多个工具并发跑：只读的并行，写操作的串行。
        # 实测一轮 5 个工具串行要 12 秒（两次搜索 + 两次开网页），并行后约 3 秒。
        par = [p for p in pending if p[1] in read_only]
        seq = [p for p in pending if p[1] not in read_only]
        def _timeout_for(tname: str) -> float:
            if hasattr(tools_mod, "tool_timeout_for"):
                return float(tools_mod.tool_timeout_for(tname, tool_timeout))
            return tool_timeout

        if par:
            outs = await asyncio.gather(*[
                _exec_one(core, tools_mod.execute, name, args, images, _timeout_for(name))
                for _, name, args, _ in par])
            for (i, _, _, key), out in zip(par, outs):
                results[i] = out
                done[key] = out
                st["tools"] += 1
        for i, name, args, key in seq:
            if name in SIDE_EFFECT_TOOLS:
                st["side_effect"] = True
                if timing := current_timing.get():
                    timing.marks["side_effect"] = time.monotonic()
            out = await _exec_one(core, tools_mod.execute, name, args, images,
                                  _timeout_for(name))
            results[i] = out
            done[key] = out
            st["tools"] += 1

        for i, tc in enumerate(calls):
            work.append({"role": "tool", "tool_call_id": tc.get("id", ""),
                         "content": results[i]})

    # 轮数用尽时模型可能还在调工具。这时去掉 tools 再问一次，逼它给正文，
    # 否则用户会收到一句莫名其妙的兜底「在」。
    try:
        candidate.clear()
        if on_live_reset:
            on_live_reset()
        final = await stream(work, None, hold_text) if (on_text or on_live_delta) else await complete(work, None)
        return await publish(final)
    except Exception as e:  # noqa: BLE001
        log.warning("工具轮数用尽后补问失败：%s", e)
        return ""
