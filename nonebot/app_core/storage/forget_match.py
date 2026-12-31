"""[domain] 一次生成一条消息的比对信息，不在进程中保留原话。"""
from __future__ import annotations

import hashlib
import json
import re
from functools import cached_property

from app_core.host.grounding import CAPTION_MARK, direct_words

_SPLIT_RE = re.compile(r"[。！？!?\n；;｜]+")
_NORM_RE = re.compile(r"[\s，。、；：！？!?「」“”\"'（）()\[\]【】\-—…~,.:;]+")

def _norm(text: str) -> str:
    raw = direct_words(str(text or ""))
    if CAPTION_MARK in raw:
        raw = raw.split(CAPTION_MARK, 1)[0]
    raw = re.sub(r"^\[(?:语音|图片|文件|文字|通用)[^\]]*\]\s*", "", raw)
    return _NORM_RE.sub("", raw).lower()


def _has_cjk(text: str) -> bool:
    return any("\u4e00" <= ch <= "\u9fff" for ch in text)


def _shingle_hashes(norm_str: str, *, max_items: int = 0) -> list[str]:
    if not norm_str:
        return []
    raw: list[str] = []
    if len(norm_str) >= 10:
        for i in range(len(norm_str) - 9):
            w = norm_str[i : i + 10]
            if _has_cjk(w):
                raw.append("s10:" + hashlib.sha256(w.encode("utf-8")).hexdigest()[:20])
    if len(norm_str) >= 16:
        for i in range(len(norm_str) - 15):
            w = norm_str[i : i + 16]
            if not _has_cjk(w):
                raw.append("s10:" + hashlib.sha256(w.encode("utf-8")).hexdigest()[:20])
    dedup = list(dict.fromkeys(raw))
    if max_items > 0 and len(dedup) > max_items:
        step = len(dedup) / max_items
        return [dedup[int(i * step)] for i in range(max_items)]
    return dedup


def _legacy_shingle_hashes(norm_str: str) -> list[str]:
    if not norm_str:
        return []
    raw: list[str] = []
    if len(norm_str) >= 6:
        for i in range(len(norm_str) - 5):
            w = norm_str[i : i + 6]
            if _has_cjk(w):
                raw.append("s:" + hashlib.sha256(w.encode("utf-8")).hexdigest()[:20])
    if len(norm_str) >= 12:
        for i in range(len(norm_str) - 11):
            w = norm_str[i : i + 12]
            if not _has_cjk(w):
                raw.append("s:" + hashlib.sha256(w.encode("utf-8")).hexdigest()[:20])
    return list(dict.fromkeys(raw))


def hash_clause(text: str) -> str:
    n = _norm(text)
    if len(n) < 2:
        return ""
    return hashlib.sha256(n.encode("utf-8")).hexdigest()[:24]


def raw_fingerprint(session: str, role: str, text: str, ts: float) -> str:
    """身份包括存储时间与会话。图注可以晚于备份补写，指纹以正文为准。"""
    original = str(text or "").split(CAPTION_MARK, 1)[0]
    packed = json.dumps([session, role, original, float(ts)], ensure_ascii=False)
    return "raw:" + hashlib.sha256(packed.encode("utf-8")).hexdigest()


def clause_hashes(text: str, *, extra_texts: list[str] | tuple[str, ...] = ()) -> list[str]:
    out: list[str] = []
    shingles: list[str] = []
    for src in (text, *(extra_texts or ())):
        if not src:
            continue
        full = hash_clause(src)
        if full and full not in out:
            out.append(full)
        for part in _SPLIT_RE.split(str(src)):
            h = hash_clause(part)
            np = _norm(part)
            if h and h not in out and len(np) >= 4:
                out.append(h)
            shingles.extend(_shingle_hashes(np, max_items=16))
    for sh in _shingle_hashes(_norm(" ".join([str(text or ""), *(str(x) for x in (extra_texts or ()))] )), max_items=24):
        if sh not in shingles:
            shingles.append(sh)
    for sh in shingles[:32]:
        if sh not in out:
            out.append(sh)
    return out


def literal(text: str) -> str:
    # 禁提同样适用于转述、文件、图注，不能按提取用户原话的规则先丢掉这些部分。
    return _NORM_RE.sub("", str(text or "")).lower()


class TextMatch:
    def __init__(self, text: str):
        self.text = text

    @cached_property
    def literal(self):
        return literal(self.text)

    @cached_property
    def normalized(self):
        return _norm(self.text)

    @cached_property
    def exact(self):
        values = {self.normalized}
        values.update(_norm(part) for part in _SPLIT_RE.split(self.text))
        return {hashlib.sha256(v.encode("utf-8")).hexdigest()[:24] for v in values if len(v) >= 2}

    @cached_property
    def modern(self):
        return set(_shingle_hashes(self.normalized))

    @cached_property
    def legacy(self):
        return set(_legacy_shingle_hashes(self.normalized))

    def matches(self, hashes: set[str]) -> bool:
        if not self.text or not hashes or not self.normalized:
            return False
        if not self.exact.isdisjoint(hashes):
            return True
        if any(h.startswith("s10:") for h in hashes):
            hits = len(self.modern & hashes)
            if hits >= 2 or (len(self.modern) == hits == 1):
                return True
        return any(h.startswith("s:") for h in hashes) and len(self.legacy & hashes) >= 2


def matches_records(recs, *, doc_id="", msg_ids=(), text="", purge_only=False) -> bool:
    """运行中和只读快照使用相同的来源、短语和禁提匹配。"""
    if not recs:
        return False
    mset = {int(x) for x in (msg_ids or ()) if str(x).isdigit() and int(x) > 0}
    match = TextMatch(text)
    for rec in recs:
        if purge_only and rec["tier"] == "mute":
            continue
        if doc_id and rec["doc_id"] and rec["doc_id"] == doc_id:
            return True
        if mset and not mset.isdisjoint(rec["msg_ids"]):
            return True
        if rec["mute_term"] and (term := literal(rec["mute_term"])) and term in match.literal:
            return True
        if match.matches(set(rec["hashes"])):
            return True
    return False
