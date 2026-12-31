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

from app_core.host import self_check
from app_core.channel.round_timing import current as current_timing

from app_core.host.tool_policy import READ_ONLY_TOOLS, ToolResult, valid_arguments

log = logging.getLogger("qqbot.tool_loop")

# 只读工具可以在一轮里并发跑；写操作必须串行（同名文件别互相覆盖）。
# 工具目录可提供自己的只读名单与 per_turn_cap_for(name)，默认不设硬编码工具上限。


async def _exec_one(core, exec_fn, name: str, args: dict, images: list[str],
                    tool_timeout: float, *, uncertain: set[str] | None = None) -> str:
    """执行单个工具，把超时/异常都变成「喂回模型的文字」。"""
    if tool_timeout <= 0:
        return "本轮工具时间已用完，没有执行。"
    t0 = time.perf_counter()
    timing = current_timing.get()
    if timing and name in ("web_search", "web_open", "md_mem_search", "md_mem_read"):
        timing.checking += 1
        timing.mark("tool_start")
    else:
        timing = None
    try:
        result = await asyncio.wait_for(exec_fn(core, name, args, images),
                                        timeout=tool_timeout)
        if uncertain is not None and isinstance(result, ToolResult) and result.status == "unknown":
            uncertain.add(name)
    except Exception as exc:
        reason = "超时" if isinstance(exc, TimeoutError) else "暂时不可用"
        if uncertain is not None:
            uncertain.add(name)
            result = f"工具 {name} {reason}，执行结果不明。不要重试，先请用户核实结果。"
        else:
            result = f"工具 {name} {reason}，请基于已有信息回答，不要声称已查到。"
        log.warning("工具 %s 异常：%s", name, type(exc).__name__)
    finally:
        if timing:
            timing.checking -= 1
            timing.mark("tool_finish")
    log.info("工具 %s %.0fms 结果 %d 字", name,
             (time.perf_counter() - t0) * 1000, len(result or ""))
    return result or ""


def _partition_tool_calls(calls: list[dict], *, tools_mod, allowed: dict[str, dict],
                          done: dict[str, str], st: dict) -> tuple[list[str], list[tuple[int, str, dict, str]]]:
    results: list[str] = [""] * len(calls)
    pending: list[tuple[int, str, dict, str]] = []
    seen: set[str] = set()
    for i, tc in enumerate(calls):
        fn = tc.get("function") or {}
        name = fn.get("name") if isinstance(fn, dict) else None
        if not isinstance(name, str) or name not in allowed:
            results[i] = "工具不在允许名单里，没有执行"
            continue
        try:
            raw = fn.get("arguments")
            args = raw if isinstance(raw, dict) else json.loads(raw)
            if not valid_arguments(allowed[name], args):
                raise ValueError("expected object")
            # 只在整轮内保留完整比较键。两条长笔记的前 200 个字符可能相同。
            key = name + "|" + json.dumps(args, sort_keys=True, ensure_ascii=False, allow_nan=False)
        except (TypeError, ValueError, RecursionError):
            results[i] = "工具参数不符合声明，请检查 JSON 对象和必需字段，没有执行。"
            continue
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
        else:
            seen.add(key)
            pending.append((i, name, args, key))
            if cap is not None and cap > 0:
                st.setdefault("per_tool", {})
                st["per_tool"][name] = st["per_tool"].get(name, 0) + 1
    return results, pending


async def _execute_tool_batch(core, pending: list[tuple[int, str, dict, str]], *,
                              tools_mod, read_only: set[str], images: list[str],
                              tool_timeout: float, results: list[str],
                              done: dict[str, str], st: dict, deadline: float,
                              uncertain: set[str]) -> None:
    def _timeout_for(tname: str) -> float:
        timeout = (float(tools_mod.tool_timeout_for(tname, tool_timeout))
                   if hasattr(tools_mod, "tool_timeout_for") else tool_timeout)
        return min(timeout, deadline - time.perf_counter())

    par = [p for p in pending if p[1] in read_only]
    seq = [p for p in pending if p[1] not in read_only]
    if par:
        outs = await asyncio.gather(*[
            _exec_one(core, tools_mod.execute, name, args, images, _timeout_for(name))
            for _, name, args, _ in par])
        for (i, _, _, key), out in zip(par, outs):
            results[i] = out
            done[key] = out
            st["tools"] += 1
    for i, name, args, key in seq:
        if name in uncertain:
            results[i] = "前一次执行的结果不明，本轮不重复操作，请先核实。"
            continue
        timeout = _timeout_for(name)
        if timeout <= 0:
            results[i] = "本轮工具时间已用完，没有执行。"
            continue
        st["side_effect"] = True
        if timing := current_timing.get():
            timing.mark("side_effect")
        out = await _exec_one(core, tools_mod.execute, name, args, images,
                              timeout, uncertain=uncertain)
        if name in uncertain:
            st["uncertain"] = True
        results[i] = out
        done[key] = out
        st["tools"] += 1


async def run(core, msgs: list[dict], *,
              complete, stream, tools_mod, tools_banned: set[str],
              max_rounds: int, tool_timeout: float, total_timeout: float,
              images: list[str] | None = None,
              on_text=None, on_live_delta=None, on_live_reset=None,
              stats: dict | None = None, show_tool_examples: bool = False) -> str:
    """跑工具循环，返回最终正文（可能为空串，表示模型没给出正文）。

    complete(msgs, tools_arg) -> dict
    stream(msgs, tools_arg, on_text) -> dict
    stats：可选计数器，会填 rounds（跑了几轮 LLM）和 tools（执行了几次工具）。
    """
    st = stats if stats is not None else {}
    st.setdefault("rounds", 0)
    st.setdefault("tools", 0)
    images = images if images is not None else []
    catalog = tools_mod.all_tools() if hasattr(tools_mod, "all_tools") else tools_mod.TOOLS
    tools_arg = [t for t in catalog
                 if (t.get("function") or {}).get("name") not in tools_banned]
    allowed = {t["function"]["name"]: t for t in tools_arg if (t.get("function") or {}).get("name")}
    work = [dict(m) for m in msgs]
    tool_names = {(t.get("function") or {}).get("name", "") for t in catalog}
    done: dict[str, str] = {}
    deadline = time.perf_counter() + total_timeout
    uncertain: set[str] = set()
    candidate: list[str] = []

    async def hold_text(delta: str) -> None:
        if not candidate and (timing := current_timing.get()):
            timing.mark("model_first")
        candidate.append(delta)
        if on_live_delta:
            await on_live_delta(delta)

    async def publish(message: dict) -> str:
        if not isinstance(message, dict) or message.get("stream_finished") is False:
            st["stream_dropped"] = True
            return ""
        if message.get("tool_calls"):
            return ""
        raw = message.get("content") or "".join(candidate)
        if not isinstance(raw, str):
            return ""
        text = self_check.clean_reply(raw, tool_names, show_tool_examples=show_tool_examples)
        if raw.strip() != text:
            log.info("回复投递前过滤了内部格式")
        if on_text and text:
            parts = candidate if candidate and "".join(candidate).strip() == text else [text]
            for part in parts:
                await on_text(part)
        return text

    for _ in range(max_rounds):
        if time.perf_counter() >= deadline:
            log.warning("工具总预算 %.0fs 用尽，提前收尾", total_timeout)
            break
        candidate.clear()
        if on_live_reset:
            on_live_reset()
        msg = await stream(work, tools_arg, hold_text) if (on_text or on_live_delta) else await complete(work, tools_arg)
        if not isinstance(msg, dict) or msg.get("stream_finished") is False:
            st["stream_dropped"] = True
            return ""
        st["rounds"] += 1
        calls = msg.get("tool_calls") or []
        if not calls:
            return await publish(msg)
        if not tools_arg or not isinstance(calls, list) or not all(isinstance(tc, dict) for tc in calls):
            return ""
        emitted = (on_live_reset() or "") if on_live_reset else ""
        dropped = msg.get("content") or ""
        if isinstance(dropped, str) and dropped and not emitted:
            log.info("工具轮未投递的中间正文（%d 字）已丢弃，下一轮将完整回复", len(dropped))
        work.append({"role": "assistant", "content": emitted, "tool_calls": calls})
        if msg.get("reasoning_content"):
            work[-1]["reasoning_content"] = msg["reasoning_content"]
        read_only = (tools_mod.read_only_names() if hasattr(tools_mod, "read_only_names")
                     else getattr(tools_mod, "READ_ONLY_TOOLS", READ_ONLY_TOOLS))
        results, pending = _partition_tool_calls(
            calls, tools_mod=tools_mod, allowed=allowed, done=done, st=st)
        await _execute_tool_batch(
            core, pending, tools_mod=tools_mod, read_only=read_only, images=images,
            tool_timeout=tool_timeout, results=results, done=done, st=st, deadline=deadline, uncertain=uncertain)
        for i, tc in enumerate(calls):
            work.append({"role": "tool", "tool_call_id": tc.get("id", ""), "content": results[i]})

    try:
        candidate.clear()
        if on_live_reset:
            on_live_reset()
        final = await stream(work, None, hold_text) if (on_text or on_live_delta) else await complete(work, None)
        return await publish(final)
    except Exception as e:  # noqa: BLE001
        log.warning("工具轮数用尽后补问失败：%s", type(e).__name__)
        return ""
