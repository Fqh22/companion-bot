"""[orchestration] 处理跨片段时间前缀和流式投递，保留最后一段做完整性检查。"""
from __future__ import annotations

import re
from dataclasses import replace

from app_core.channel.delivery import Capability, DeliveryPolicy, plan_delivery
from app_core.channel.round_timing import current
from app_core.host import self_check

_LEADING_TS_RE = re.compile(
    r"^(?:\s*\[(?:\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}(?::\d{2})?|现在(?:\s+[^\]\n]{1,24})?)\]\s*)+"
)

def _strip_leading_timestamp(text: str) -> str:
    if not text:
        return ""
    return _LEADING_TS_RE.sub("", text, count=1)


_QUOTE_PAIRS = {"“": "”", "「": "」", "『": "』", "（": "）", "(": ")"}
_QUOTE_CLOSERS = frozenset(_QUOTE_PAIRS.values())
_SENT_END_CHARS = frozenset("。！？!?…")
_NO_BREAK_AFTER = frozenset("”’」』）】\"'。！？!?….,;:；：")


def _find_sentence_cut(text: str, min_chars: int) -> int:
    """找到首个安全句末切点（引号/括号闭合、代码围栏闭合且后继字符非标点收尾）。"""
    if not text or text.count("```") % 2 != 0:
        return 0
    counts = {closer: 0 for closer in _QUOTE_CLOSERS}
    dquote_odd = False
    n = len(text)
    for i, ch in enumerate(text):
        if ch in _QUOTE_PAIRS:
            counts[_QUOTE_PAIRS[ch]] += 1
        elif ch in counts:
            if counts[ch] > 0:
                counts[ch] -= 1
        elif ch == '"':
            dquote_odd = not dquote_odd
        elif (i + 1 >= min_chars
              and ch in _SENT_END_CHARS
              and not dquote_odd
              and all(v == 0 for v in counts.values())
              and i + 1 < n
              and text[i + 1] not in _NO_BREAK_AFTER):
            return i + 1
    return 0


class _StreamEmitter:
    """安全流式分段投递器：无工具与带工具两条链路共用。"""

    def __init__(self, on_sentence, policy: DeliveryPolicy, caps: Capability,
                 max_parts: int, tool_names, *, show_tool_examples: bool = False) -> None:
        self.on_sentence = on_sentence
        self.policy = policy
        self.caps = caps
        self.max_parts = max_parts
        self.tool_names = tool_names
        self.show_tool_examples = show_tool_examples
        self.total_sent: list[str] = []
        self.failed_chunks: list[str] = []
        self.failed = False
        self.marked_first = False
        self.buf = ""
        self.prefix_checked = False
        self.suppressed = False
        self.round_emitted: list[str] = []

    def reset_round(self) -> str:
        emitted = "\n".join(self.round_emitted)
        self.buf = ""
        self.prefix_checked = False
        self.suppressed = False
        self.round_emitted = []
        return emitted

    async def _emit(self, part: str) -> None:
        if self.failed or await self.on_sentence(part) is False:
            self.failed = True
            self.failed_chunks.append(part)
        else:
            self.total_sent.append(part)
            self.round_emitted.append(part)

    def _is_safe_chunk(self, seg: str) -> bool:
        if self.caps.max_text_chars > 0 and len(seg) > self.caps.max_text_chars:
            return False
        return self_check.is_stream_safe(
            seg, self.tool_names, show_tool_examples=self.show_tool_examples)

    async def feed(self, delta: str) -> None:
        if not delta:
            return
        if not self.marked_first:
            self.marked_first = True
            if timing := current.get():
                timing.mark("model_first")
        self.buf += delta
        if self.suppressed:
            return
        if not self.round_emitted and not self.prefix_checked:
            stripped_head = self.buf.lstrip()
            if not stripped_head:
                return
            if (stripped_head.startswith("[") and "]" not in stripped_head
                    and len(stripped_head) < 24 and "\n\n" not in stripped_head):
                return
            self.buf = _strip_leading_timestamp(self.buf)
            self.prefix_checked = True
        if self.buf.lstrip().startswith(("{", "<")):
            self.suppressed = True
            return
        while not self.failed and not self.suppressed and len(self.total_sent) < self.max_parts - 1:
            if "\n\n" in self.buf:
                para, rest = self.buf.split("\n\n", 1)
                if para.count("```") % 2 != 0:
                    break
                seg = para.strip()
                if not seg:
                    self.buf = rest
                    continue
                if not self._is_safe_chunk(seg):
                    self.suppressed = True
                    break
                self.buf = rest
                await self._emit(seg)
            else:
                min_chars = 36 if not self.total_sent else min(140, 40 + 40 * len(self.total_sent))
                cut = _find_sentence_cut(self.buf, min_chars)
                if cut <= 0:
                    break
                cand = self.buf[:cut].strip()
                if not cand or not self._is_safe_chunk(cand):
                    self.suppressed = True
                    break
                self.buf = self.buf[cut:].lstrip()
                await self._emit(cand)

    async def finish_round(self, full_clean_text: str) -> list[str]:
        rem_parts = max(1, self.max_parts - len(self.total_sent) - len(self.failed_chunks))
        rem_policy = replace(self.policy, max_parts=rem_parts)
        rem_caps = replace(self.caps, max_parts=rem_parts)
        if not self.round_emitted:
            if full_clean_text:
                for part in plan_delivery(full_clean_text, rem_policy, rem_caps):
                    await self._emit(part)
        else:
            raw_tail = self.buf if self.prefix_checked else _strip_leading_timestamp(self.buf)
            clean_tail = self_check.clean_reply(
                raw_tail, self.tool_names, show_tool_examples=self.show_tool_examples).strip()
            if clean_tail:
                for part in plan_delivery(clean_tail, rem_policy, rem_caps):
                    await self._emit(part)
        return list(self.failed_chunks)
