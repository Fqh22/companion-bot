"""Memory use policy: offline rule filter + optional LLM silence/mention arbiter."""
import json
import math
import re
from dataclasses import dataclass

MEMORY_KINDS = ("preference", "habit", "milestone", "ongoing", "sensitive")
MEMORY_STATUSES = ("active", "resolved")


def normalize_kind(val: str) -> str:
    clean = str(val or "").strip().lower()
    return clean if clean in MEMORY_KINDS else ""


def normalize_status(val: str) -> str:
    return "resolved" if str(val or "").strip().lower() == "resolved" else "active"


def normalize_bool(val) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, str):
        return val.strip().lower() in ("true", "1", "yes", "on")
    return bool(val)


def normalize_confidence(val, default: float = 1.0) -> float:
    if val is None or isinstance(val, bool):
        return default
    try:
        f = float(val)
        return max(0.0, min(1.0, f)) if math.isfinite(f) else default
    except (TypeError, ValueError, OverflowError):
        return default


_NOISE = ("这件事", "那个", "那件", "我们的", "我们", "上次", "之前", "以前", "当时",
          "最后", "最终", "还记得", "怎么样", "怎么", "现在", "后来", "说过", "聊过",
          "发过", "了吗", "昨天", "前天", "上周", "前几天", "这个", "再说一下", "还有效")
_TOKENS = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.+-]+|[\u3400-\u9fff]+")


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

_REFUSAL_RE = re.compile(r"别提|不聊|换个话题|先不说|忘掉")
_STRONG_CONT_RE = re.compile(r"终于|那件事|那个|这次|到时候|又要|结果出来|搞定了|签证|接它|他|她|它")
_MEDIA_RE = re.compile(
    r"(?:看(?:了|到|过)?|刷(?:了|到)|听(?:了|到))[^，。！？?!]{0,12}(电影|剧|视频|新闻|帖子|文章|小说|综艺|直播)"
)
_THIRD_PARTY_RE = re.compile(r"(朋友|同事|同学|别人|网友|邻居|老板|室友|闺蜜|哥们)")
_FOR_THIRD_PARTY_RE = re.compile(
    r"(?:帮|陪|给|替|听|跟)[^，。！？?!]{0,4}(?:朋友|同事|同学|别人|网友|邻居|老板|室友|闺蜜|哥们)"
)
_EXPLICIT_ASK_RE = re.compile(
    r"还记得|上次说|之前说|哪天|叫什么|在哪|什么时候|忘了|帮我回忆|我那(?:场|次|个|份).{0,8}(?:是|在|几|哪|吗|\?|？)"
)
_JSON_OBJ_RE = re.compile(r"\{[\s\S]*\}")


@dataclass(frozen=True)
class Decision:
    action: str = "silent"
    context: str = ""
    ref: str = ""


def _filter_candidates(current, candidates, *, owner, suppressed, recently_mentioned=()):
    """Hard safety & privacy gates shared by rule and LLM arbiters."""
    if not owner or _REFUSAL_RE.search(current or ""):
        return []
    cooldown_refs = {str(r) for r in (recently_mentioned or ()) if r}
    explicit_ask = bool(_EXPLICIT_ASK_RE.search(current or ""))
    eligible = []
    for item in candidates:
        meta = item.payload
        if meta.get("invalid") or meta.get("source_role") != "user" or not item.ref:
            continue
        if cooldown_refs and str(item.ref) in cooldown_refs and not explicit_ask:
            continue
        try:
            if suppressed(doc_id=item.ref, text=item.text, msg_ids=meta.get("source_msg_ids", ())):
                continue
        except Exception:
            continue
        if any(left in current and right in item.text for left, right in (
                ("旧", "新"), ("新", "旧"), ("现在", "以前"), ("现任", "前任"))):
            continue
        eligible.append(item)
    return eligible


def _is_third_party_switch(current: str, item_text: str) -> bool:
    media_match = _MEDIA_RE.search(current or "")
    if media_match:
        return media_match.group(1) not in item_text
    tp_match = _THIRD_PARTY_RE.search(current or "")
    if not tp_match:
        return False
    subject = tp_match.group(1)
    if subject in item_text:
        return False
    if _FOR_THIRD_PARTY_RE.search(current or ""):
        return True
    if _EXPLICIT_ASK_RE.search(current or ""):
        return False
    return True


def choose(current, recent, candidates, *, owner, suppressed, recently_mentioned=()):
    """Rank explicit topic matches and weak continuations separately."""
    eligible = _filter_candidates(
        current, candidates, owner=owner, suppressed=suppressed,
        recently_mentioned=recently_mentioned,
    )
    if not eligible:
        return Decision()
    now = terms(current)
    previous = set().union(*(terms(t) for t in recent[-6:]))
    continuation = bool(_STRONG_CONT_RE.search(current))
    ranked = []
    for item in eligible:
        if _is_third_party_switch(current, item.text):
            continue
        meta = item.payload
        tokens = terms(item.text)
        direct = len(tokens & now)
        carry = len(tokens & previous)
        if meta.get("sensitive") and direct < 2:
            continue
        is_resolved = meta.get("status") == "resolved"
        if is_resolved and direct < 2:
            continue
        if direct >= 2 or (continuation and carry >= 2):
            score = direct * 4 + min(carry, 3) - (3 if is_resolved else 0)
            ranked.append((score, item))
    if not ranked:
        return Decision()
    ranked.sort(key=lambda pair: -pair[0])
    score, best = ranked[0]
    if len(ranked) > 1 and score == ranked[1][0]:
        return Decision("verify", "先问清具体指哪件事，不猜测细节。")
    if best.confidence < 0.7:
        return Decision("verify", "先问清具体指哪件事，不猜测细节。", best.ref)
    if best.type == "profile" or best.payload.get("kind") == "habit":
        return Decision("implicit", "先倾听，尊重既有表达偏好，不复述背景。", best.ref)
    if any(best.text in text for text in recent[-2:]):
        return Decision()
    return Decision("mention", best.text, best.ref)


async def choose_with_llm(current, recent, candidates, *, complete, owner, suppressed,
                          recently_mentioned=()):
    """Xiaojiujiu-inspired silence vs mention arbiter with safe rule fallback."""
    eligible = _filter_candidates(
        current, candidates, owner=owner, suppressed=suppressed,
        recently_mentioned=recently_mentioned,
    )
    if not eligible:
        return Decision()
    lines = []
    by_ref = {}
    for item in eligible[:8]:
        by_ref[str(item.ref)] = item
        meta = item.payload
        tags = [item.type]
        if meta.get("kind") == "habit" and "profile" not in tags:
            tags.append("habit")
        if meta.get("status") == "resolved":
            tags.append("resolved")
        if item.confidence < 0.7:
            tags.append("uncertain")
        if meta.get("sensitive"):
            tags.append("sensitive")
        lines.append(f"- ref={item.ref} [{'/'.join(tags)}]: {item.text}")
    recent_text = " / ".join(str(x) for x in recent[-4:] if x) or "（无）"
    prompt = (
        "你是个人聊天伙伴的「记忆克制裁判」，决定当前这一句是否该动用某条候选记忆。\n"
        "动作只有四种（必须严格四选一）：\n"
        "1. silent：保持沉默，不提任何记忆（默认优先！不确定、已转话题、仅撞词、说的是朋友/同事/电影/新闻/视频里的事、或刚在近期对话原样说过时必须选 silent；标有 resolved 的已完结事项除非被直接问及否则选 silent；标有 sensitive 的敏感事项除非用户主动提起否则选 silent）。\n"
        "2. mention：当前明确在问这件事或紧接刚才话题延续，且该记忆确定无误（非 uncertain），才允许显式提起。\n"
        "3. implicit：命中表达风格/相处偏好（type=profile 或 tag=habit），只隐式顺从态度，不复述规则原文。\n"
        "4. verify：命中了 uncertain 记忆且用户正在询问/规划相关事项，先轻声核实而非断言。\n"
        "只输出一行 JSON：{\"action\":\"silent|mention|implicit|verify\",\"ref\":\"对应ref或空串\"}\n\n"
        f"近期对话线索：{recent_text}\n"
        f"用户当前这句话：{current}\n"
        "候选记忆：\n" + "\n".join(lines)
    )
    try:
        res = await complete([{"role": "user", "content": prompt}])
        raw = res.get("content", "") if isinstance(res, dict) else str(res or "")
        match = _JSON_OBJ_RE.search(raw)
        data = json.loads(match.group(0) if match else raw.strip())
        action = str(data.get("action") or "silent").strip().lower()
        ref = str(data.get("ref") or "").strip()
        if action not in ("silent", "mention", "implicit", "verify"):
            raise ValueError(f"invalid action: {action}")
        if action == "silent":
            return Decision("silent")
        item = by_ref.get(ref)
        if item is None:
            return Decision("silent")
        if item.payload.get("sensitive") and len(terms(item.text) & terms(current)) < 2:
            return Decision("silent")
        if action == "verify" or item.confidence < 0.7:
            return Decision("verify", "先问清具体指哪件事，不猜测细节。", item.ref)
        if action == "implicit" or item.type == "profile" or item.payload.get("kind") == "habit":
            return Decision("implicit", "先倾听，尊重既有表达偏好，不复述背景。", item.ref)
        if any(item.text in text for text in recent[-2:]):
            return Decision("silent")
        return Decision("mention", item.text, item.ref)
    except Exception:
        return choose(
            current, recent, candidates, owner=owner, suppressed=suppressed,
            recently_mentioned=recently_mentioned,
        )


def setup(ctx):
    ctx.provide("memory.use_policy", choose)
