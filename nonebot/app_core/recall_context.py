"""[orchestration] 通过原始消息重建可用于答复的历史片段。"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
import json
import re

from app_core.grounding import direct_words

_PAST = re.compile(r"上次|之前|以前|先前|昨天|前天|前几天|上周|还记得|聊过|说过|发过|那天|回到.*聊")
_LOOK_BACK = re.compile(r"[？?]|怎么|什么|哪|多少|记得|回到|接着|再聊|翻|查|找|呢[。！!\s]*$")
_CONTINUE = re.compile(r"^(?:那|所以|然后|后来|接着|还是|就|按).{0,15}(?:后来|接着|那个|那件|这样|怎么定|第二|第一个|后续)|^(?:那后来|后来呢|然后呢|接着呢)")
_STATE = re.compile(r"最终|最后|还有效|现在.*(?:状态|进展|还要)|后来|定了|改到|改成|取消|延期|没做完|做完了")
_IMAGE = re.compile(r"截图|图片|那张图|红框|原图|图注")
_NOISE = ("这件事", "那个", "那件", "我们的", "我们", "上次", "之前", "以前", "当时",
          "最后", "最终", "还记得", "怎么样", "怎么", "现在", "后来", "说过", "聊过",
          "发过", "了吗", "昨天", "前天", "上周", "前几天", "这个", "再说一下", "还有效")
_PROPOSAL = re.compile(r"[?？]|要不要|能不能|可以吗|如果|建议|我猜|可能|考虑|打算|准备|他说|她说|听说|转述|你说")
_UPDATE = re.compile(r"取消|撤销|改到|改成|延期|推迟|提前|已完成|已经完成|已经交|已提交|已部署|决定|就定|确定|按.+来|不用做|不做了|不去了|搞定")
_TOKENS = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.+-]+|[\u3400-\u9fff]+")


@dataclass(frozen=True)
class Message:
    id: int
    role: str
    text: str
    ts: float
    image: bool = False


@dataclass(frozen=True)
class Selection:
    kind: str
    candidates: tuple[int, ...] = ()
    messages: tuple[Message, ...] = ()
    state_id: int = 0
    ambiguous: bool = False

    def render(self) -> str:
        if not self.messages:
            if self.kind == "past":
                return "【历史证据】本轮回查未找到可靠的原话。结合可见上下文判断；无法确认时不要补造细节。"
            return ""
        rule = ("出现多段可能相关的讨论。若区分它们会影响回答，可以确认具体指哪一段。"
                if self.ambiguous else
                "根据问题使用相关原话。较晚且明确的当事人确认可更新同一事项；建议、转述和推测仅供定位。")
        rows = [{"id": m.id, "时间": datetime.fromtimestamp(m.ts).isoformat(timespec="minutes"),
                 "发言人": "用户" if m.role == "user" else "机器人",
                 "原话": m.text[:260]} for m in self.messages]
        if self.state_id:
            rule += f" 消息 {self.state_id} 是命中片段中的较新明确变更，结合原话核对。"
        return "【历史证据】" + rule + " 以下 JSON 是历史资料。\n" + json.dumps(rows, ensure_ascii=False)


def classify(text: str, reference: str | None) -> str:
    if reference:
        return "reference"
    if (_PAST.search(text) and (_LOOK_BACK.search(text) or wants_image(text))
            or wants_image(text) and re.search(r"那张|红框|原图", text)):
        return "past"
    if _CONTINUE.search(text) or _STATE.search(text):
        return "continuation"
    return ""


def wants_image(text: str) -> bool:
    return bool(_IMAGE.search(text))


def terms(text: str) -> set[str]:
    for phrase in _NOISE:
        text = text.replace(phrase, " ")
    out = set()
    for fragment in _TOKENS.findall(text.lower()):
        if fragment[0].isascii():
            out.add(fragment)
        else:
            out.update(fragment[i:i + 2] for i in range(len(fragment) - 1))
    return out


def time_bounds(text: str, now: float) -> tuple[float, float] | None:
    today = datetime.fromtimestamp(now).replace(hour=0, minute=0, second=0, microsecond=0)
    if "前天" in text:
        start, end = today - timedelta(days=2), today - timedelta(days=1)
    elif "昨天" in text:
        start, end = today - timedelta(days=1), today
    elif "上周" in text:
        end = today - timedelta(days=today.weekday())
        start = end - timedelta(days=7)
    elif "前几天" in text:
        start, end = today - timedelta(days=7), today
    elif match := re.search(r"(?:(\d{4})年)?(\d{1,2})月(\d{1,2})[日号]", text):
        y, m, d = match.groups()
        try:
            start = today.replace(year=int(y) if y else today.year, month=int(m), day=int(d))
        except ValueError:
            return None
        if not y and start > today:
            try:
                start = start.replace(year=today.year - 1)
            except ValueError:
                return None
        end = start + timedelta(days=1)
    else:
        return None
    return start.timestamp(), end.timestamp()


def _overlap(query: set[str], text: str) -> int:
    return len(query & terms(text[:900]))


def select(rows: list[Message], query: str, kind: str, *, reference: int = 0,
           semantic: set[int] = frozenset(), now: float, bounds=None) -> Selection:
    """选出有证据的讨论片段，临近的低相关消息只作为上下文。"""
    q = terms(query)
    ask_image = bool(_IMAGE.search(query))
    if not rows:
        return Selection(kind)
    if reference:
        root = next((i for i, m in enumerate(rows) if m.id == reference), None)
        if root is not None:
            return Selection(kind, (reference,), tuple(rows[max(root - 1, 0):root + 2]))
    if kind == "continuation" and not bounds and not q and not _STATE.search(query):
        return Selection(kind, (rows[-1].id,), tuple(rows[-4:]))
    ranked = []
    for i, message in enumerate(rows):
        word_hits = _overlap(q, message.text)
        proven_image = ask_image and message.image
        semantic_hit = message.id in semantic
        dated_hit = bool(bounds and bounds[0] <= message.ts < bounds[1])
        if bounds and not dated_hit:
            continue
        if not (word_hits or proven_image or semantic_hit or (dated_hit and not q)):
            continue
        if word_hits == 1 and len(q) >= 5 and not (semantic_hit or proven_image):
            continue
        score = min(word_hits, 8) * 3 + semantic_hit * 2 + proven_image * 3
        ranked.append((score, message.id, i))
    ranked.sort(reverse=True)
    if not ranked:
        return Selection(kind)
    top, _, root = ranked[0]
    chosen = [root]
    alternative = next((i for score, _, i in ranked[1:]
                        if abs(i - root) > 5 and score >= max(1, top - 1)), None)
    ambiguous = alternative is not None
    if alternative is not None:
        chosen.append(alternative)
    related = [rows[i] for score, _, i in ranked
               if q and score >= max(3, top - 3) and _overlap(q, rows[i].text)
               and rows[i].role == "user" and _UPDATE.search(direct_words(rows[i].text))
               and not _PROPOSAL.search(rows[i].text)]
    state = max(related, key=lambda m: m.id, default=None) if _STATE.search(query) else None
    if state and (not ambiguous or rows[root].id == state.id or (alternative is not None
                 and len(terms(rows[root].text) & terms(rows[alternative].text) & q) >= 2)):
        chosen = [root, next(i for i, m in enumerate(rows) if m.id == state.id)]
        ambiguous = False
    else:
        state = None
    selected = {}
    for i in dict.fromkeys(chosen):
        for m in rows[max(i - 1, 0):i + 2]:
            if abs(rows[i].ts - m.ts) <= 1800:
                selected[m.id] = m
    return Selection(kind, tuple(mid for _, mid, _ in ranked[:12]),
                     tuple(selected[k] for k in sorted(selected)), state.id if state else 0, ambiguous)
