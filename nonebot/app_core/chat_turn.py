"""[orchestration] chat 的一轮流水线：prepare / compose / generate / commit。

从 chat.py 抽出来，目的是让 ChatCore 只剩组装和对外接口。
"""
from __future__ import annotations

import asyncio
import json
import logging
import random
import re
import sqlite3
import sys
import time
import uuid
from dataclasses import dataclass, field

from app_core import recall_context
from app_core.round_timing import current as current_timing
from app_core import (attention, config, correction, followup, grounding, intent, kb, memory_instant,
                      learn, mood, perception, relational, shadow)
from app_core import prompt as prompt_mod
from app_core import self_check as self_check_mod
from app_core import web as web_mod
from app_core.prompt import split_reply


from app_core.chat_turn_commit import CommitMixin
# ChatTurnMixin 对 ChatCore 的隐式依赖（P4 的低成本版，2026-11-16 盘点）。
# Mixin 仍通过 self 访问，但这张表把「隐式」变成「可检查的」：
# 新增一个 self.xxx、或 ChatCore 改名/删成员，ops/lint-plugins.py 会红。
# 完整的一等上下文（TurnContext）没做——见 docs/04 §10。
TURN_DEPS = {
    "_affect_port", "_context_format", "_memory_port", "_recall_context", "_run_tools",
    "_select_model_for_turn", "_style_mode", "_thinking_for", "build_messages", "caption_images",
    "first_token_budget", "get_digest", "history", "history_max_chars", "image_history", "interpret_intent",
    "history_evidence", "history_evidence_images", "last_user_ts", "max_tokens", "meme_allowed", "memory", "persist_inbound", "persona_for",
    "recalled_image", "save_image_references", "trailing_unanswered_images",
    "recall_query_items", "reply_deadline", "reply_min_tokens", "fallback_lines", "seg_max",
}

from app_core.chat_turn_base import (  # noqa: F401  兼容老调用方
    GEN_RESERVE, GENERATE, POST_WRITE, PREFETCH, READ_HISTORY, RENDER_SLOTS, SLOTS,
    StageError, Slot, Turn, _PATH_TIMEOUT, _chat, _share_tier_on, _topic_overlap,
    log,
)


class ChatTurnMixin(CommitMixin):
    @staticmethod
    def _explicit_lookup(text: str) -> bool:
        return any(term in text for term in ("帮我查", "查一下", "搜一下", "帮我搜", "核实", "查证"))

    def _prep_left(self, turn: Turn) -> float:
        elapsed = time.perf_counter() - turn.t0
        budget = self.first_token_budget
        if self._explicit_lookup(turn.user_text):
            budget = max(budget, 18.0)
        return max(0.0, min(budget, self.reply_deadline - GEN_RESERVE) - elapsed)

    async def _prepare_fetches(self, turn: Turn, user_text: str) -> None:
        """并发开关只改变调度方式，两条取数路径共用首字预算。"""
        cfg = (config.load().get("llm") or {}).get("prepare_parallel") or {}
        tasks = []
        timing = current_timing.get()

        async def fetch(key: str) -> None:
            seconds = min(_PATH_TIMEOUT[key], self._prep_left(turn))
            if seconds <= 0:
                turn.budget_exhausted = True
                turn.fetch_metrics[key] = "budget_exhausted"
                return
            started = time.perf_counter()
            if timing:
                timing.checking += 1
                timing.mark(key + "_start")
            try:
                async with asyncio.timeout(seconds):
                    if key == "search":
                        await self._prepare_search(turn, user_text)
                    else:
                        result = await self._fetch_weather(turn)
                        if result:
                            turn.prefetch["weather"] = result
                turn.fetch_metrics.setdefault(key, "ok")
            except TimeoutError:
                turn.budget_exhausted = True
                turn.fetch_metrics[key] = "timeout"
            except Exception:
                turn.fetch_metrics[key] = "error"
            finally:
                turn.fetch_metrics[key + "_ms"] = int((time.perf_counter() - started) * 1000)
                if timing:
                    timing.checking -= 1
                    timing.mark(key + "_finish")

        keys = []
        if self._wants_search(turn, user_text):
            keys.append("search")
        if not grounding.forbids_web(turn.store_text or user_text) and perception.should_read(user_text):
            keys.append("weather")
        try:
            for key in keys:
                if cfg.get(key):
                    tasks.append(asyncio.create_task(fetch(key)))
            turn.parallel = bool(tasks) and len(keys) > 1
            for key in keys:
                if not cfg.get(key):
                    await fetch(key)
            await asyncio.gather(*tasks)
        finally:
            if any(not task.done() for task in tasks):
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)

    def _wants_search(self, turn: Turn, text: str) -> bool:
        return (turn.owner and not turn.images and not grounding.forbids_web(text)
                and bool((config.load().get("chat") or {}).get("force_search", True))
                and self._explicit_lookup(grounding.direct_words(text))
                and not turn.prior_images and not turn.quote_text
                and not (turn.history and intent.refers_to_previous(text)))

    async def _turn_prepare(self, session: str, user_text: str,
                            images: list | None, store_text: str | None,
                            quote_text: str | None = None, reply_to: str | None = None,
                            turn_intent=None, image_sources: dict[str, list[str]] | None = None) -> Turn:
        """取证：历史、记忆、知识、画像、情绪。"""
        turn = Turn(session=session, user_text=user_text, images=list(images or []),
                    store_text=store_text, owner=self._is_owner(session),
                    rid=(timing.rid if (timing := current_timing.get()) else uuid.uuid4().hex[:6]),
                    t0=time.perf_counter(),
                    quote_text=(quote_text or "").strip())
        # 只有本人那一轮才动记忆/情绪/知识/工具。别人可以聊，但聊的是一个
        # 「不记得他、也不知道我」的版本——否则他一句话就能把我的记忆念出来，
        # 或者把话写进我的库（2026-11-05 实测：陌生人问「我是谁」，它答了 QQ 号）。
        _ap = self._affect_port() if turn.owner else None
        turn.m = _ap.read() if turn.owner else {
            "valence": 0.0, "valence_base": 0.0, "energy": 0.7, "social": 0.5}

        if store_text is not None:
            turn.stored = store_text
        else:
            turn.stored = user_text

        turn.stored = grounding.add_image_count(turn.stored, len(turn.images))

        try:
            turn.digest = await self.get_digest(session)
        except Exception:
            turn.digest = ""
        hist_budget = self.history_max_chars
        turn.stage = READ_HISTORY
        # 先读历史、后写本轮：否则刚写进去的这句会被 history() 读回来，
        # 再在 build_messages 末尾追加一次 —— 同一句话在 prompt 里出现两遍。
        turn.history = await self.history(session, max_chars=hist_budget)
        recalled = None
        if reply_to and not turn.images:
            try:
                recalled = await self.recalled_image(session, reply_to)
            except (sqlite3.Error, OSError, ValueError):
                log.debug("读取历史图片引用失败", exc_info=True)
        if recalled:
            turn.prior_images = [recalled]
            turn.recalled_image_paths = recalled["paths"]
        elif not turn.images and grounding.refers_to_image(user_text):
            candidates = await self.image_history(session)
            if candidates:
                if "最早" in user_text or "第一张" in user_text:
                    turn.prior_images = candidates[-1:] if len(candidates) < 12 else []
                elif any(word in user_text for word in ("刚才", "刚刚", "最后一张", "上一张")):
                    turn.prior_images = candidates[:1]
                else:
                    existing = {row.get("content") for row in turn.history}
                    if len(candidates) > 1 or candidates[0]["content"] not in existing:
                        turn.prior_images = candidates[:3]
        if not turn.images and not turn.recalled_image_paths:
            trailing_fn = getattr(self, "trailing_unanswered_images", None)
            if trailing_fn is not None:
                try:
                    _trailing = await trailing_fn(session)
                    if _trailing:
                        turn.recalled_image_paths = _trailing
                except (sqlite3.Error, OSError, ValueError):
                    log.debug("继承前序未答图片失败", exc_info=True)
        recent_user = [x["content"] for x in turn.history if x["role"] == "user"][-self.recall_query_items:]
        turn.query = " ".join(recent_user + [user_text])[-400:]

        if turn_intent is None and turn.owner:
            turn_intent = await self.interpret_intent(
                session, store_text or user_text, quote_text=quote_text, reply_to=reply_to)

        # gap 用「上一条用户消息的时间」冻结。历史读完后再落本轮，避免 prompt 里出现两遍。
        turn.gap_basis = await self.last_user_ts(session)
        turn.gap = (max(0.0, (time.time() - turn.gap_basis) / 3600.0)
                    if turn.gap_basis else 0.0)
        # 历史已经读完，这时落库不会把本轮重复塞进 prompt。
        # 生成超时如果发生在提交之前，下一轮仍能读到这句。
        if turn.stored and not turn.user_msg_id:
            turn.user_msg_id = await asyncio.shield(
                self.persist_inbound(turn.session, turn.stored)) or 0

        if image_sources and turn.user_msg_id:
            try:
                await self.save_image_references(session, turn.user_msg_id, image_sources)
            except (sqlite3.Error, OSError, ValueError):
                log.warning("保存入站图片引用失败", exc_info=True)

        self._prepare_followup(turn, store_text or user_text, reply_to=reply_to, decision=turn_intent)
        if turn.followup_control_reply:
            return turn
        await self._prepare_fetches(turn, user_text)
        if timing:
            timing.mark("vectors_start")
        await self._prepare_vectors(turn, user_text)
        if timing:
            timing.mark("vectors_finish")
        if turn.owner and self._prep_left(turn) > 0:
            try:
                async with asyncio.timeout(self._prep_left(turn)):
                    if not turn.skip_recall:
                        await self._prepare_recall(turn, user_text)
                    await self._prepare_knowledge(turn, user_text)
            except TimeoutError:
                turn.budget_exhausted = True
        if timing:
            timing.mark("recall_finish")

        await self._prepare_history_evidence(turn, reply_to)
        await self._prepare_profile(turn)
        return turn

    # 分析类信号：他问的是「该不该/怎么办/形势」，不是随口聊。
    # 这类问题最容易空——先搜一轮，给它材料，而不是靠规则逼它。
    _ANALYTIC_HINTS = ("该不该", "怎么办", "为什么", "形势", "趋势", "分析",
                       "对比", "缺口", "问题在哪", "值不值", "怎么看")

    async def _prepare_search(self, turn: Turn, user_text: str) -> None:
        """对明确、可独立理解的查证请求预取来源。"""
        if not turn.owner:
            return
        text = grounding.direct_words(user_text)
        if not self._wants_search(turn, text):
            return
        # 长消息保留末尾的实际提问。指代类问题交给看到上下文的主模型。
        query = text if len(text) <= 2000 else text[:350] + "\n…\n" + text[-1600:]
        res = await self._fetch_search(turn, query)
        if not res or res.startswith("没搜到") or res.startswith("搜索失败"):
            return
        turn.prefetch["search"] = [
            (0, "【本轮搜索（可作依据；引用时标 [n]；没用到的别硬塞）】\n" + res[:1200])]

    async def _fetch_weather(self, turn: Turn) -> list[tuple[int, str]]:
        """查天气。被调用即计数：矩阵靠它区分「没走」和「走了但降级」。"""
        turn.calls["weather"] = turn.calls.get("weather", 0) + 1
        try:
            _w = await asyncio.wait_for(perception.read(), timeout=10)
        except asyncio.TimeoutError:
            log.info("天气超时（>10s），本轮不注入")
            turn.fetch_metrics["weather"] = "timeout"
            _w = None
        except Exception:  # noqa: BLE001
            _w = None
        if _w:
            return [(0, "【天气】" + str(_w.get("text") or "")[:200]
                     + "（" + time.strftime("%H:%M", time.localtime(_w.get("as_of") or time.time()))
                     + " 查的；只作依据，别把没说的天气硬塞进去）")]
        return [(0, "【天气】这次没查到，不知道就直说，别编。")]

    async def _fetch_search(self, turn: Turn, q: str) -> str:
        """跑一次分析类预搜索。被调用即计数（超时/失败也算走过）。"""
        turn.calls["search"] = turn.calls.get("search", 0) + 1
        try:
            # 全家桶搜索：服务端完成检索 + 引用，返回消化过的答案。
            # 实测 8 秒、带 annotations 来源、不用清 HTML。
            return await asyncio.wait_for(web_mod.search_via_model(q), timeout=25.0) or ""
        except asyncio.TimeoutError:
            log.info("分析类预搜索超时（>25s），本轮不注入")
            # 记下来：metrics 里永远没有 timeout，就分不清「没走」和「走了但超时」
            turn.fetch_metrics["search"] = "timeout"
            return ""
        except Exception as e:  # noqa: BLE001
            log.debug("分析类预搜索失败：%s", e)
            return ""

    def _prepare_followup(self, turn: Turn, user_text: str, reply_to: str | None = None,
                          decision=None) -> None:
        """他提到某件事的进展 → 对应 followup 推进状态，别反复追问同一件事。

        上一版只要命中完成信号词就关闭，「那个还没搞定」也会被当成办完了。
        """
        # 全局 followup 表没有 session/owner 列：非本人轮次里的一句「对」「是」
        # 会把本人的待办直接置 done。和 650 行 due_for_asking 的写法保持一致。
        if not turn.owner:
            return
        text = grounding.direct_words(user_text)
        if not text or grounding.reported_speech(text):
            return
        quoted = (turn.quote_text or "").strip() or None
        try:
            turn.followup_control_reply = followup.control_turn(
                text, turn.session, turn.user_msg_id, quote_text=quoted, reply_to=reply_to,
                suggested=decision.control if decision else None,
                expected_question=decision.question if decision else "")
            if turn.followup_control_reply:
                return
            context = "\n".join([text] + [
                str(m.get("content") or "") for m in turn.history[-4:]])
            quiet = [topic for topic in followup.quiet_topics()
                     if followup.shared_span(topic, context, 3)]
            if quiet:
                turn.prefetch.setdefault("followup", []).append(
                    (3, "他已要求停止主动提起这些事项：" + "、".join(quiet)
                     + "。只回应他明确提起的内容，别主动问进展。"))
            res = followup.answer_turn(text, turn.session, turn.user_msg_id,
                                       quote_text=quoted, reply_to=reply_to,
                                       report=decision.report if decision else "",
                                       expected_question=decision.question if decision else "")
            if res.get("done"):
                turn.prefetch.setdefault("followup", []).append(
                    (0, "他刚说这件事办完了，你已经记成完成——"
                    "这轮别再问进展，也别再说「记得跟我说」。"))
            if res.get("touched") or res.get("status"):
                turn.prefetch.setdefault("followup", []).append(
                    (0, "他刚回应了这件事（不一定是办完了）——别再问进展，也别催。"))
            if res.get("drop"):
                turn.prefetch.setdefault("followup", []).append(
                    (2, "他刚把之前提的那件事放掉了（忘了/算了/不弄了）——"
                    "这轮别提它，也别追问进展。"))
        except Exception as e:
            log.warning("跟进回应入账失败：%s", e)

    @staticmethod
    def _recall_gate_mode() -> str:
        try:
            mode = str((config.load().get("memory") or {}).get(
                "recall_gate", "off")).strip().lower()
        except Exception:  # noqa: BLE001
            mode = "off"
        return mode if mode in ("shadow", "on") else "off"

    async def _prepare_vectors(self, turn: Turn, user_text: str) -> None:
        """算本轮向量并观察情绪。

        两条向量一次算完：本轮这句（判话题推进）+ 召回 query（含前几轮）。
        之前分两次串行 embed，同一个 provider 要握手两遍，白等一趟 HTTP。
        """
        mode = self._recall_gate_mode() if turn.owner else "off"
        need, why = True, "off"
        if mode != "off":
            from app_core import recall_gate

            need, why = recall_gate.decide(
                user_text, refers_previous=intent.refers_to_previous(user_text),
                has_images=bool(turn.images))
        turn.recall_gate = (mode, need, why)
        turn.skip_recall = not turn.owner or (mode == "on" and not need)
        try:
            seconds = min(2.0, self._prep_left(turn))
            texts = [user_text] if user_text.strip() and not turn.skip_recall and seconds > 0 else []
            if texts and turn.query and turn.query != user_text:
                texts.append(turn.query)
            if texts:
                async with asyncio.timeout(seconds):
                    vecs = await self.memory.embed(texts)
                if user_text.strip():
                    turn.mvec, turn.qv = vecs[0], vecs[-1]
                else:
                    turn.qv = vecs[0]
        except TimeoutError:
            turn.fetch_metrics["embedding"] = "timeout"
            turn.mvec, turn.qv = [], []
        except Exception:
            turn.mvec, turn.qv = [], []
        if turn.qv is None:
            turn.qv = []
        # 情绪要等向量出来才能算「推进 / 重复 / 换话题」，所以 observe 挪到这里。
        # 不是本人就不观察也不保存：情绪是全局单例，别人几句话能把他的心情带跑。
        if turn.owner:
            _ap = self._affect_port()
            _ap.observe(turn.m, user_text, vec=turn.mvec)
            _ap.write(turn.m)
        turn.seg_max = self.seg_max(turn.m)

    async def _prepare_recall(self, turn: Turn, user_text: str) -> None:
        """召回事实并记录本轮的候选注入与影子判断。"""
        _t_recall = time.perf_counter()
        _gm, _need, _why = turn.recall_gate
        if _gm != "off":
            turn.memory_trace.append({"type": "gate", "need": _need, "why": _why})
        port = None
        try:
            port = self._memory_port() if turn.owner else None
            if port is not None:
                if _gm == "on" and not _need:
                    items = []
                    log.info("[门控] 判不需要回忆（%s），本轮跳过 fact 召回", _why)
                else:
                    old_topic = (recall_context.classify(grounding.direct_words(user_text), None) == "past"
                                 and len(recall_context.terms(user_text)) >= 2
                                 and (config.load().get("context") or {}).get("history_evidence", "on")
                                 in ("on", True))
                    query, vector = ((user_text, turn.mvec) if old_topic else
                                     (turn.query if turn.qv else user_text, turn.qv))
                    items = await port.recall(query, ("fact",), 5, qv=vector,
                                              trace=turn.memory_trace)
                turn.memories = [{
                    "doc_id": i.ref,
                    "text": i.text,
                    # fact / insight：渲染时要分开——洞察是推断，不是他说过的话
                    "type": getattr(i, "type", "fact") or "fact",
                    "meta": {"create_time": i.created,
                             "last_access_time": i.last_used},
                    "age_days": i.age_days,
                    # 原始余弦分：trace 里要能看出「注入的是不是勉强过线的」
                    "score": (i.payload or {}).get("score"),
                    "source_msg_ids": (i.payload or {}).get("source_msg_ids") or (),
                    "source_range": (i.payload or {}).get("source_range") or "",
                } for i in items]
            else:
                # 旧路径已删除：port 是唯一入口。为 None 只可能是配置关掉了契约
                # （chat.memory_port=false），这时给空记忆 + 告警——
                # 而不是悄悄走一条行为不同的老路（type 字段缺失、洞察会和事实混渲染）。
                turn.memories = []
                if turn.owner:
                    log.warning("记忆契约不可用（chat.memory_port=false），本轮无记忆")
                    from app_core import alerts as _alerts3
                    _alerts3.record("warn", "memory_port_off", "配置关闭了记忆契约", turn.session)
        except Exception as e:  # noqa: BLE001
            log.debug("召回失败（%s），本轮无记忆", e)
            turn.memories = []
        # 本轮注入的洞察：用户下一句否定时要知道标掉哪几条
        turn.injected_insights = [m.get("doc_id") for m in (turn.memories or [])
                                  if m.get("type") == "insight" and m.get("doc_id")]
        # P4：这一轮读了什么，落一条轨迹，/trace 可查。
        # 轨迹由 recall 直接追加进 turn.memory_trace——port 是共享单例，
        # 不能再当「上一轮读了什么」的状态容器，否则并发轮次会互相覆盖。
        if turn.owner and port is not None:
            try:
                import json as _json

                from app_core import paths as _paths

                with (_paths.DATA / "memory_trace.jsonl").open("a", encoding="utf-8") as f:
                    f.write(_json.dumps({
                        "ts": time.time(),
                        "turn_id": turn.rid,
                        "session": turn.session,
                        "query": (turn.query or "")[:80],
                        "ids": [m.get("doc_id") for m in turn.memories],
                        # 注入明细：评测要回答「注入的是哪条、多旧、原文是什么」，
                        # 只记 ids 不够——召回了错的看不出来。
                        "injected": [{"id": m.get("doc_id"),
                                      "score": m.get("score"),
                                      # 非 active 已在 _docs_by_ids 被过滤，
                                      # 能进 prompt 的一定没被软删。
                                      "deleted": False,
                                      "age_days": m.get("age_days"),
                                      "text": (m.get("text") or "")[:120]}
                                     for m in turn.memories],
                        "probe_id": "",
                        "t_recall_ms": round((time.perf_counter() - _t_recall) * 1000, 1),
                        "trace": turn.memory_trace,
                    }, ensure_ascii=False) + "\n")
            except Exception:  # noqa: BLE001
                pass
        # 门控影子：判断 + 实际召回条数成对落盘，事后才能算「判不需要的轮次
        # 里，召回到底有没有被用上」。默认 off 时连这段都不进。
        if _gm in ("shadow", "on") and turn.owner:
            try:
                shadow.record_recall_gate(turn.query, user_text, _need, _why,
                                          len(turn.memories or []), _gm)
            except Exception as e:  # noqa: BLE001
                log.debug("门控影子失败：%s", e)
    async def _prepare_history_evidence(self, turn: Turn, reply_to: str | None) -> None:
        if not turn.owner:
            return
        text = grounding.direct_words(turn.store_text or turn.user_text)
        kind = recall_context.classify(text, reply_to)
        mode = (config.load().get("context") or {}).get("history_evidence", "on")
        if not kind or mode in ("off", False) or self._prep_left(turn) <= 0:
            return
        # 最近话题已有材料时继续走普通上下文。隔时回问、点名旧事、引用仍回查。
        if (kind == "continuation" and turn.history and turn.gap <= 0.5
                and not any(x in text for x in ("最终", "最后", "还有效", "截图", "那张图", "状态"))):
            return
        method = getattr(self, "history_evidence", None)
        if method is None:
            return
        semantic = set()
        for item in turn.memories:
            if (item.get("score") or 0) < 0.47:
                continue
            source, _, span = str(item.get("source_range") or "").rpartition(":")
            if source != turn.session:
                continue
            semantic.update(int(mid) for mid in item.get("source_msg_ids", ())
                            if str(mid).isdigit())
            if not item.get("source_msg_ids") and "-" in span:
                endpoint = span.rpartition("-")[-1]
                if endpoint.isdigit():
                    semantic.add(int(endpoint))
        try:
            async with asyncio.timeout(min(0.35, self._prep_left(turn))):
                selected = await method(
                    turn.session, text, kind, before=turn.user_msg_id, reference=reply_to,
                    semantic=semantic, now=time.time())
                block = selected.render() if mode != "shadow" else ""
                turn.history_evidence_block = block
                if (block and not selected.ambiguous and not turn.images and not turn.recalled_image_paths
                        and recall_context.wants_image(text)):
                    images = [message.id for message in selected.messages if message.image]
                    if len(images) == 1:
                        turn.recalled_image_paths = await self.history_evidence_images(turn.session, images[0])
                log.info("[history_evidence] turn=%s mode=%s kind=%s candidates=%s prompt=%s state=%s ambiguous=%s",
                         turn.rid, mode, kind, selected.candidates,
                         tuple(m.id for m in selected.messages) if block else (),
                         selected.state_id, selected.ambiguous)
        except (TimeoutError, OSError, ValueError, sqlite3.Error) as exc:
            log.info("[history_evidence] turn=%s kind=%s unavailable=%s", turn.rid, kind, type(exc).__name__)

    async def _prepare_knowledge(self, turn: Turn, user_text: str) -> None:
        """知识、技能、纠正清单——只有本人才注入。"""
        # 使用本轮主题；只有明确回问笔记时才从相邻对话补齐指代。
        if turn.owner:
            query = grounding.direct_words(user_text)
            knowledge_request = bool(re.search(r"知识库|笔记里|我(?:写|记|存)过|翻.{0,5}笔记", query))
            if knowledge_request and intent.refers_to_previous(query):
                query = turn.query
            turn.knowledge = await self._recall_context("knowledge", query, turn.memory_trace)
            if not turn.knowledge and knowledge_request:
                try:
                    turn.knowledge = "\n\n".join(await kb.recall(
                        query, 2, min_score=0.55, qv=(turn.qv if query == turn.query else turn.mvec) or []))
                except Exception:
                    turn.knowledge = ""
            turn.skills = learn.skill_match(user_text, 2)
        # 他纠正过的事要真进 prompt，否则「学到了」只是写了个文件。
        # 按场景分流：「别瞎猜糊图」只在有图的那轮才有意义。
        # 纠正清单是全局文件，不是本人就别注入——里面写满了他的私事。
        if turn.owner:
            try:
                turn.lessons = "\n".join(
                    f"- {x}" for x in learn.recent_corrections(
                        6, scene="image" if turn.images else "text"))
            except Exception:
                turn.lessons = ""

    async def _prepare_profile(self, turn: Turn) -> None:
        """画像注入准备。

        画像一周才变一次，属于稳定前缀，放在纪要之前几乎不打断缓存。
        默认 shadow —— 只把「本来会注入的这 200 字」落盘，不改 messages。
        """
        try:
            if turn.owner:
                _pm = (config.load().get("profile") or {}).get("inject", "shadow")
                _pmode = "on" if _pm is True else ("off" if _pm is False else str(_pm))
                text = await self._recall_context("profile", turn.query, turn.memory_trace)
                if _pmode == "on":
                    turn.profile_block = text
        except Exception as e:  # noqa: BLE001
            log.debug("画像注入准备失败：%s", e)

    async def _turn_compose(self, turn: Turn) -> None:
        """拼 prompt：风格块、待办、相处状态、画像、知识合成一条 system 消息。"""
        turn.stage = RENDER_SLOTS
        # 取数与渲染分离：PREFETCH/READ_HISTORY 只写 turn.prefetch，
        # 到这里按 SLOTS 的固定顺序落槽位。
        for _k in ("weather", "search", "followup"):
            for _o, _v in turn.prefetch.get(_k) or ():
                turn.set_slot(_k, _v, _o)
        # 这一轮怎么说：长度 / 形式 / 图片 / 时效 / 纠正 合成**一条**消息。
        # 合并的原因：原来五条 system 消息会互相打架（allow_short 就是打过的补丁），
        # 现在冲突规则集中在一个函数里，可测、只需查一处。
        if self._style_mode() != "model":
            try:
                recent_lens = [len(h.get("content") or "") for h in turn.history
                               if h.get("role") == "assistant"][-3:]
                _user_lens = [len(h.get("content") or "") for h in turn.history
                              if h.get("role") == "user"][-3:]
                block = prompt_mod.style_block(
                    turn.user_text, turn.history, turn.m, recent_lens,
                    burst=turn.user_text.count("\n") + 1,
                    images=len(turn.images) if turn.images else 0,
                    recent_user_lens=_user_lens)
                if block:
                    turn.set_slot("style", block)
            except Exception as e:  # noqa: BLE001
                log.debug("风格块生成失败：%s", e)
        else:
            try:
                recent_lens = [len(h.get("content") or "") for h in turn.history
                               if h.get("role") == "assistant"][-3:]
                nudge = prompt_mod.model_nudge(
                    turn.user_text, turn.history, recent_lens,
                    images=len(turn.images) if turn.images else 0,
                    meme_ok=bool(turn.owner and self.meme_allowed(turn.m)))
                if nudge:
                    turn.set_slot("style", nudge)
            except Exception as e:  # noqa: BLE001
                log.debug("model_nudge 失败：%s", e)

        # 他发表情/贴图/纯图时，优先用表情回应：文字接不住一张梗图。
        # 只在 reaction 轮加，正经问题不加，避免每轮都想发表情。
        try:
            _fix = bool(turn.images) and prompt_mod.image_mode(turn.user_text) == "fix"
            if prompt_mod.is_reaction_turn(turn.user_text, len(turn.images or []), _fix):
                turn.set_slot("reaction",
                              "（他发的是表情/贴图，不是题目：可以先用 meme_send 回一个，"
                              "再配一句很短的话；别分析画面。）")
        except Exception as e:  # noqa: BLE001
            log.debug("表情回应提示失败：%s", e)

        # 当前轮就能"看见"图：图注原本只在事后补进历史，等于这一轮模型只看到
        # 「附了 1 张图」，问「这是什么」时答不出来。这里先给一次图注，再进 prompt。
        _cap = ""
        if turn.images:
            turn.calls["caption"] = turn.calls.get("caption", 0) + 1
            try:
                async with asyncio.timeout(min(5.0, self._prep_left(turn) or 0.01)):
                    if grounding.wants_image_text(turn.user_text):
                        _cap = await self.caption_images(turn.images, text_first=True)
                    else:
                        _cap = await self.caption_images(turn.images)
                if _cap:
                    turn.set_slot("caption",
                                  "[图注] " + _cap + "（机器人生成，图中发言人未核实；细节不确定就别硬说）")
                    # 只生成文本。**写回历史留到 POST_WRITE**：RENDER_SLOTS 不许写库，
                    # 否则「POST_WRITE 唯一写库」这条不变量在 S1a 之后一直是被违反的。
                    turn.caption_text = _cap
            except Exception as e:  # noqa: BLE001
                log.debug("当前轮图注失败：%s", e)

        # 分享轮档位：判「他给了多少授权」，给一个读深度的上限。
        # 求助图不判档——那是「帮我看这个」，该分析就分析。
        try:
            if turn.owner and _share_tier_on():
                from app_core import share_tier

                _is_fix = bool(turn.images) and prompt_mod.image_mode(turn.user_text) == "fix"
                if not _is_fix:
                    _tier, _why = share_tier.judge(turn.user_text, _cap)
                    turn.share_tier = _tier
                    turn.set_slot("share", share_tier.block(_tier, _why))
        except Exception as e:  # noqa: BLE001
            log.debug("分享档位判定失败：%s", e)

        # 此刻：他最近在聊什么、还挂着什么、情绪如何——状态，不是事实。
        try:
            from app_core import situation

            _sit = situation.describe(turn.session, turn.m, latest=turn.stored)
            if _sit:
                turn.set_slot("situation", "[此刻]\n" + _sit)
        except Exception:  # noqa: BLE001
            pass

        # 关系小抄：称呼、梗、雷区——每轮注入，不走向量检索。
        try:
            from app_core import relation_notes

            _rel = relation_notes.load() if turn.owner else ""
            if _rel:
                turn.set_slot("relation", "[我们之间]\n" + _rel)
        except Exception:  # noqa: BLE001
            pass

        # 我答应过还没跟进的事：只取 3 条、每条截短，塞进 prompt 让它记得。
        # 关键：**只注入本轮聊到相关词的**——否则它会在无关话题里翻旧账，
        # 把用户随口一提的事当成议程（2026-11-11 反馈：base_url 那句被反复追问）。
        try:
            _open = followup.for_prompt(user_text, 3) if turn.owner else []
            turn.open_items = "\n".join(f"- {x}" for x in _open)
        except Exception:  # noqa: BLE001
            turn.open_items = ""

        # 相处状态：说「他那边怎么样、这一轮该做什么」，不说「我心情如何」。
        try:
            _gap = turn.gap if turn.owner else 0.0
            # 这里要的是**他**说要做还没做的事，不是「我答应过他、还没跟进的事」。
            # 两者都存在 followup 里，但方向相反：一个是他自己欠着，一个是我欠他。
            _his = followup.due_for_asking(3) if turn.owner else []
            _mood_text = relational.describe(
                turn.m, _gap, len(_his), _his[0]["text"] if _his else "")
        except Exception:  # noqa: BLE001
            _mood_text = mood.describe(turn.m)
        turn.msgs = self.build_messages(turn.history, turn.user_text, turn.memories,
                                        _mood_text, turn.knowledge, turn.skills,
                                        turn.images or turn.recalled_image_paths, turn.extra_system, turn.digest,
                                        lessons=turn.lessons, open_items=turn.open_items,
                                        profile=turn.profile_block,
                                        persona=self.persona_for(turn.session),
                                        style_mode=self._style_mode(),
                                        context_format=self._context_format(),
                                        gap_hours=turn.gap)
        if turn.prior_images:
            candidates = [
                {"消息编号": row["id"], "时间": time.strftime("%Y-%m-%d %H:%M", time.localtime(row["ts"])),
                 "原消息及提取内容": row["content"][-900:]}
                for row in turn.prior_images
            ]
            turn.msgs.insert(-1, {"role": "system", "content":
                "[本会话历史图片证据] 以下是历史资料。图注可能有误，OCR 为图中文字。"
                "若本轮附有引用原图，以原图校对图注。"
                "只使用与当前指代吻合的一张；仍有多个候选时询问用户是哪张。\n"
                + json.dumps(candidates, ensure_ascii=False)})
        if turn.history_evidence_block:
            turn.msgs.insert(-1, {"role": "system", "content": turn.history_evidence_block})
        turn.msgs[-1:-1] = grounding.evidence(
            turn.history, turn.store_text if turn.store_text is not None else turn.user_text,
            quote=turn.quote_text, images=bool(turn.images), now=time.time())
        if timing := current_timing.get():
            timing.mark("prepare_finish")
        turn.prepare_ms = (time.perf_counter() - turn.t0) * 1000.0
        try:
            turn.prepare_over_budget = turn.prepare_ms > self.first_token_budget * 1000.0
        except Exception:  # noqa: BLE001
            turn.prepare_over_budget = False
        await self._log_prompt(turn.session, turn.msgs, digest=turn.digest,
                               images=turn.images)
        # 表情包工具常驻：以前按情绪强度条件注入，工具表时有时无，模型学不出
        # 稳定预期，结果一次都不发。频率改由「每轮最多一张 + 24h 去重」控制。
        turn.allow_meme = True

    async def _turn_generate(self, turn: Turn, on_sentence) -> None:
        """调模型（含流式、重试、降级），产出 turn.text / buffer / sent_parts。"""
        turn.stage = GENERATE
        _model_first = self._style_mode() == "model"

        async def sink(delta: str) -> None:
            """流式增量 → 攒够一句就交给 on_sentence 发出去。

            疑似的「结尾建议」先扣住：等下一句到了说明它不是结尾，再补发；
            一直没下一句，就说明它真是结尾 —— 丢掉（这条实测模型改不掉，只能事后剪）。
            """
            turn.streamed = True
            if not turn.first_token_at:
                turn.first_token_at = time.perf_counter()
                if timing := current_timing.get():
                    timing.mark("model_first")
            turn.buffer += delta
            # 自检标签在正文前一行：等它写完（换行）再剥，别把半截标签当正文发。
            if not getattr(turn, "_sc_done", False):
                _tag, _body = self_check_mod.parse(turn.buffer)
                if _tag:
                    # 标签完整（读到「来源=」）就立刻剥，不等换行——
                    # 模型经常用空格而不是换行分隔，等换行会把标签当正文发出去。
                    turn.self_check = _tag
                    turn.buffer = _body
                    turn._sc_done = True
                elif (self_check_mod.looks_like_tag(turn.buffer)
                        and len(turn.buffer) < 200):
                    return
                else:
                    turn._sc_done = True
            cut = max(turn.buffer.rfind(c) for c in "。！？!?~…\n")
            if cut >= 0:
                chunk, turn.buffer = turn.buffer[:cut + 1], turn.buffer[cut + 1:]
                for part in split_reply(chunk, turn.seg_max):
                    # 兜底：不管前面剥没剥，发送前再剥一次（幂等，正文里不会有 [自检]）
                    _p_tag, part = self_check_mod.parse(part)
                    if _p_tag and not turn.self_check:
                        turn.self_check = _p_tag
                    if not _model_first:
                        part = prompt_mod.soften_tone(part)  # 去掉「哈哈哈」这类轻浮语气
                    if not part.strip():
                        continue
                    if self_check_mod.is_meta(part):
                        log.warning("[chat] 丢弃元叙述片段：%s", part[:60])
                        turn.meta_leak = True
                        continue
                    if turn.held:
                        if await on_sentence(turn.held):
                            turn.sent_parts.append(turn.held)
                        else:
                            turn.failed_parts.append(turn.held)
                        turn.held = ""
                    # 规则模式才扣结尾建议；model 模式让模型自己决定
                    if not _model_first and not prompt_mod.wants_advice(turn.user_text) \
                            and prompt_mod.is_advice_sentence(part):
                        turn.held = part
                    else:
                        if await on_sentence(part):
                            turn.sent_parts.append(part)
                        else:
                            turn.failed_parts.append(part)

        turn.img_budget = max(self.max_tokens, self.reply_min_tokens)
        sel_model, sel_route, turn.think = self._select_model_for_turn(turn)
        own_text = grounding.direct_words(turn.store_text or turn.user_text)
        allow_web = not grounding.forbids_web(own_text)
        show_tool_examples = bool(re.search(
            r"(?:示例|示范|样例|格式|代码|调试|解释).{0,24}(?:tool_calls?|function.call|DSML|工具调用)|"
            r"(?:tool_calls?|function.call|DSML|工具调用).{0,24}(?:示例|示范|样例|格式|代码|调试|解释)",
            own_text, re.I))
        try:
            turn.text = await self._run_tools(
                turn.msgs, turn.allow_meme, turn.ai_images,
                on_text=sink if on_sentence else None,
                budget=turn.img_budget, stats=turn.task_stats,
                thinking=turn.think, allow_tools=turn.owner, allow_web=allow_web,
                show_tool_examples=show_tool_examples,
                model=sel_model, route=sel_route)
            if not turn.text:
                # 重试也要守住白名单：漏传 allow_tools 会默认 True，
                # 等于给外人一次「首次回复为空」的机会拿回全部工具（能读笔记和记忆）。
                turn.text = await self._run_tools(
                    turn.msgs, turn.allow_meme, turn.ai_images, retry=True,
                    budget=turn.img_budget, stats=turn.task_stats,
                    thinking=turn.think, allow_tools=turn.owner, allow_web=allow_web,
                    show_tool_examples=show_tool_examples,
                    model=sel_model, route=sel_route)
        except Exception as e:  # noqa: BLE001
            log.warning("生成回复失败：%s", e)
            turn.degraded += 1
            turn.text = ""
            # 流式在首字之前就断了：这时什么都没发出去，退回非流式重来一次，
            # 别直接把兜底的「在」甩给用户。已经吐过字就不能重来。
            if on_sentence and not turn.streamed:
                try:
                    turn.text = await self._run_tools(
                        turn.msgs, turn.allow_meme, turn.ai_images,
                        budget=turn.img_budget, stats=turn.task_stats,
                        thinking=turn.think, allow_tools=turn.owner, allow_web=allow_web,
                        show_tool_examples=show_tool_examples,
                        model=sel_model, route=sel_route)
                    log.info("流式失败，回退非流式成功")
                except Exception as e2:  # noqa: BLE001
                    log.warning("回退非流式也失败：%s", e2)
        # 元叙述：模型把「怎么组织回复」写进了正文。流式片段已在 sink 里拦掉，
        # 这里再兜一次整段（非流式路径）；还没发出去就重试一次，且关掉思考。
        if self_check_mod.is_meta(turn.text or turn.buffer):
            log.warning("[chat] 整段是元叙述，丢弃后重试：%s",
                        (turn.text or turn.buffer)[:80])
            turn.meta_leak = True
            turn.text, turn.buffer = "", ""
            if turn.sent_parts:
                # 已经发了一半：不能重试（会整段重发），后半段只能丢。
                # 记下来——这种轮次用户看到的是「说到一半停了」，比报错更难查。
                turn.meta_leak_partial = True
            if not turn.sent_parts:
                _retry_model = None if (sel_model and "reasoner" in sel_model) else sel_model
                _retry_route = None if _retry_model is None else sel_route
                try:
                    turn.text = await self._run_tools(
                        turn.msgs, turn.allow_meme, turn.ai_images, retry=True,
                        budget=turn.img_budget, stats=turn.task_stats,
                        thinking=False, allow_tools=turn.owner, allow_web=allow_web,
                        show_tool_examples=show_tool_examples,
                        model=_retry_model, route=_retry_route)
                    turn.streamed = False      # 重试是非流式，交回给 reply 发
                except Exception as e:  # noqa: BLE001
                    log.warning("元叙述重试失败：%s", e)
        if not turn.text and not turn.sent_parts:
            turn.text = random.choice(self.fallback_lines)
        # 这一轮到底费不费劲：查了几轮工具、答了多长。问一句答一句几乎不耗，
        # 查三次资料再写长答案才该累——按条数扣钱会把这两件事算成一样。
        try:
            if turn.owner:
                mood.apply_task(turn.task_stats.get("rounds", 0),
                                len(turn.text or turn.buffer))
        except Exception as e:  # noqa: BLE001
            log.debug("结算任务精力失败：%s", e)
        log.info("[chat] req %s %dms streamed=%s degraded=%d rounds=%d tools=%d "
                 "out=%d chars: %s",
                 turn.rid, int((time.perf_counter() - turn.t0) * 1000), turn.streamed,
                 turn.degraded, int(turn.task_stats.get("rounds", 0)),
                 int(turn.task_stats.get("tools", 0)),
                 len(turn.text or turn.buffer),
                 (turn.text or turn.buffer)[:60].replace(chr(10), " "))

