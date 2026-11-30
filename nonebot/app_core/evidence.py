"""[domain] 统一证据信封与选材规则：按来源、说话人、时间、窗口与撤回状态裁决可用依据。"""
from __future__ import annotations

from dataclasses import dataclass
import re

from app_core.grounding import direct_words

_STATE_MARK = re.compile(r"取消|撤销|改到|改成|延期|推迟|提前|已完成|已经完成|已提交|已部署|就定|不用做|不做了|不去了|搞定")
_TOKEN_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.+-]+|[\u3400-\u9fff]+")
_STOP_TERMS = ("上次", "之前", "以前", "昨天", "今天", "明天", "现在", "后来", "最终", "最后", "已经", "可以", "一下")


@dataclass(frozen=True)
class EvidenceItem:
    source: str
    ref: str
    speaker: str
    ts: float
    window: str
    text: str
    accepted: bool = True
    reason: str = ""

    def to_dict(self) -> dict:
        return {
            "source": self.source,
            "ref": self.ref,
            "speaker": self.speaker,
            "ts": round(float(self.ts or 0.0), 3),
            "window": self.window,
            "accepted": self.accepted,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class EvidenceBundle:
    items: tuple[EvidenceItem, ...]
    memories: list[dict]
    lessons: str
    profile_block: str
    search_blocks: list[tuple[int, str]]
    prior_images: list[dict]
    digest: str
    quote_speaker: str = ""


def _terms(text: str) -> set[str]:
    cleaned = str(text or "")
    for word in _STOP_TERMS:
        cleaned = cleaned.replace(word, " ")
    out: set[str] = set()
    for frag in _TOKEN_RE.findall(cleaned.lower()):
        if frag[0].isascii():
            out.add(frag)
        else:
            out.update(frag[i:i + 2] for i in range(len(frag) - 1))
    return out


def _conflicts_with_state(candidate_text: str, state_text: str) -> bool:
    if not (candidate_text and state_text):
        return False
    clean_state = direct_words(state_text)
    if not _STATE_MARK.search(clean_state):
        return False
    overlap = _terms(candidate_text) & _terms(clean_state)
    if len(overlap) < 2:
        return False
    return candidate_text.strip("。！？!? ") != clean_state.strip("。！？!? ")


def _scrub_clauses(text: str, suppressed_fn) -> str:
    if not text or suppressed_fn is None:
        return text
    parts = re.split(r"([。！？!?\n｜]+)", text)
    kept: list[str] = []
    idx = 0
    while idx < len(parts):
        seg = parts[idx]
        sep = parts[idx + 1] if idx + 1 < len(parts) else ""
        idx += 2
        if seg.strip() and suppressed_fn(text=seg):
            continue
        if seg or sep:
            kept.append(seg + sep)
    return "".join(kept).strip("｜ \n")


def select_evidence(
    *,
    turn_window: str = "",
    quote_text: str = "",
    quote_speaker: str = "",
    quote_ref: str = "",
    history_messages: tuple | list = (),
    state_id: int = 0,
    caption_text: str = "",
    prior_images: list[dict] | tuple[dict, ...] = (),
    memories: list[dict] | tuple[dict, ...] = (),
    existing_msg_ids: set[int] | None = None,
    digest: str = "",
    lessons: str = "",
    profile_block: str = "",
    search_blocks: list[tuple[int, str]] | tuple[tuple[int, str], ...] = (),
    suppressed_fn=None,
    now: float = 0.0,
) -> EvidenceBundle:
    """按来源、说话人、时间与窗口统一筛选本轮证据，并产出可审计的采用/拒绝理由。"""
    items: list[EvidenceItem] = []
    state_text = ""

    for msg in history_messages or ():
        mid = int(getattr(msg, "id", 0) or 0)
        mrole = str(getattr(msg, "role", "user") or "user")
        mtext = str(getattr(msg, "text", "") or "")
        mts = float(getattr(msg, "ts", 0.0) or 0.0)
        if mid and mid == state_id and mrole == "user":
            state_text = mtext
        blocked = bool(suppressed_fn and suppressed_fn(msg_ids=(mid,) if mid else (), text=mtext))
        speaker = "user" if mrole == "user" else "assistant"
        if blocked:
            reason = "suppressed"
        elif mid and mid == state_id:
            reason = "state_anchor"
        elif mrole == "user":
            reason = "user_anchored"
        else:
            reason = "assistant_context"
        items.append(EvidenceItem(
            source="user_direct" if mrole == "user" else "assistant_prior",
            ref=f"msg:{mid}" if mid else "msg:0",
            speaker=speaker,
            ts=mts,
            window="",
            text=mtext[:240],
            accepted=not blocked,
            reason=reason,
        ))

    verified_speaker = quote_speaker if quote_speaker in ("user", "assistant") else ""
    if quote_text:
        q_blocked = bool(suppressed_fn and suppressed_fn(text=quote_text))
        items.append(EvidenceItem(
            source="platform_quote",
            ref=quote_ref or "quote",
            speaker=verified_speaker or "unknown",
            ts=now,
            window=turn_window,
            text=quote_text[:240],
            accepted=not q_blocked,
            reason="suppressed" if q_blocked else (
                f"verified_quote:{verified_speaker}" if verified_speaker else "unverified_quote"
            ),
        ))

    if caption_text:
        items.append(EvidenceItem(
            source="image_caption",
            ref="turn:caption",
            speaker="unknown",
            ts=now,
            window=turn_window,
            text=caption_text[:240],
            accepted=True,
            reason="window_caption",
        ))

    kept_prior_images: list[dict] = []
    for row in prior_images or ():
        rid = int(row.get("id") or 0)
        rwin = str(row.get("window") or "")
        rtext = str(row.get("content") or "")
        rts = float(row.get("ts") or 0.0)
        if rwin and turn_window and rwin != turn_window:
            items.append(EvidenceItem(
                source="image_caption", ref=f"msg:{rid}", speaker="unknown",
                ts=rts, window=rwin, text=rtext[:200], accepted=False, reason="window_mismatch",
            ))
            continue
        if suppressed_fn and suppressed_fn(msg_ids=(rid,) if rid else (), text=rtext):
            items.append(EvidenceItem(
                source="image_caption", ref=f"msg:{rid}", speaker="unknown",
                ts=rts, window=rwin or turn_window, text=rtext[:200], accepted=False, reason="suppressed",
            ))
            continue
        kept_prior_images.append(row)
        items.append(EvidenceItem(
            source="image_caption", ref=f"msg:{rid}", speaker="unknown",
            ts=rts, window=rwin or turn_window, text=rtext[:200], accepted=True, reason="window_prior_image",
        ))

    kept_memories: list[dict] = []
    for mem in memories or ():
        doc_id = str(mem.get("doc_id") or "")
        mtype = str(mem.get("type") or "fact")
        mtext = str(mem.get("text") or "")
        mts = float(mem.get("create_time") or mem.get("anchor_ts") or 0.0)
        raw_sids = mem.get("source_msg_ids") or ()
        sids = tuple(int(x) for x in raw_sids if str(x).isdigit())
        src_kind = "model_insight" if mtype == "insight" else "memory_fact"
        speaker = "assistant" if mtype == "insight" else "user"
        if suppressed_fn and suppressed_fn(doc_id=doc_id, msg_ids=sids, text=mtext):
            items.append(EvidenceItem(
                source=src_kind, ref=doc_id or "mem", speaker=speaker,
                ts=mts, window="", text=mtext[:200], accepted=False, reason="suppressed",
            ))
            continue
        if sids and existing_msg_ids is not None and not (set(sids) & existing_msg_ids):
            items.append(EvidenceItem(
                source=src_kind, ref=doc_id or "mem", speaker=speaker,
                ts=mts, window="", text=mtext[:200], accepted=False, reason="source_deleted",
            ))
            continue
        older_than_state = bool(state_id and (not sids or max(sids) < state_id))
        if older_than_state and _conflicts_with_state(mtext, state_text):
            items.append(EvidenceItem(
                source=src_kind, ref=doc_id or "mem", speaker=speaker,
                ts=mts, window="", text=mtext[:200], accepted=False,
                reason=f"superseded_by_msg:{state_id}",
            ))
            continue
        kept_memories.append(mem)
        items.append(EvidenceItem(
            source=src_kind, ref=doc_id or "mem", speaker=speaker,
            ts=mts, window="", text=mtext[:200], accepted=True,
            reason="model_inference" if mtype == "insight" else "active_fact",
        ))

    clean_digest = _scrub_clauses(digest, suppressed_fn)
    if digest:
        items.append(EvidenceItem(
            source="digest",
            ref="session_digest",
            speaker="mixed",
            ts=now,
            window="",
            text=clean_digest[:200],
            accepted=bool(clean_digest),
            reason="session_digest" if clean_digest else "suppressed",
        ))

    if lessons:
        kept_lessons = [
            ln for ln in lessons.splitlines()
            if ln.strip() and not (suppressed_fn and suppressed_fn(text=ln))
        ]
        clean_lessons = "\n".join(kept_lessons)
    else:
        clean_lessons = ""

    clean_profile = _scrub_clauses(profile_block, suppressed_fn)

    kept_search: list[tuple[int, str]] = []
    for order, block in search_blocks or ():
        kept_search.append((order, block))
        items.append(EvidenceItem(
            source="search",
            ref=f"search:{order}",
            speaker="external",
            ts=now,
            window="",
            text=str(block)[:200],
            accepted=True,
            reason="explicit_search",
        ))

    return EvidenceBundle(
        items=tuple(items),
        memories=kept_memories,
        lessons=clean_lessons,
        profile_block=clean_profile,
        search_blocks=kept_search,
        prior_images=kept_prior_images,
        digest=clean_digest,
        quote_speaker=verified_speaker,
    )
