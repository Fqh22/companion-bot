"""/digest 候选规则：NOOP 优先、记忆分级、完结降权与草稿格式化。"""
from __future__ import annotations

import json
from typing import Any

from extensions.md_memory.drafts import sources, visible
from extensions.md_memory.policy import normalize_bool, normalize_confidence, normalize_kind

_KIND_BADGES = {
    "preference": "长期偏好",
    "habit": "相处习惯·隐式",
    "milestone": "重要经历",
    "ongoing": "进行中",
    "sensitive": "敏感·默认不主动提",
}


def _grams(s: str) -> set[str]:
    t = "".join(str(s or "").split())
    return {t[i:i + 2] for i in range(len(t) - 1)} if len(t) >= 2 else ({t} if t else set())


def _is_similar(a: str, b: str, threshold: float = 0.65) -> bool:
    g_a = _grams(a)
    g_b = _grams(b)
    if not g_a or not g_b:
        return False
    return len(g_a & g_b) / len(g_a | g_b) >= threshold


def _is_dup(title: str, content: str, existing: list[dict]) -> bool:
    text = f"{title} {content}".strip()
    if not _grams(text):
        return True
    for it in existing:
        other = f"{it.get('title', '')} {it.get('body', '')}".strip()
        if _is_similar(text, other, 0.65):
            return True
    return False


def _is_dup_thread(line: str, cur_threads: str) -> bool:
    clean = " ".join(str(line or "").strip().lstrip("-·• ").split())
    if not clean:
        return True
    for ln in (cur_threads or "").splitlines():
        bare = ln.strip().lstrip("-·• ").strip()
        if not bare:
            continue
        if clean in bare or bare in clean or _is_similar(clean, bare, 0.65):
            return True
    return False


def _parse_candidates(raw: str) -> list[dict[str, Any]]:
    """仅完整 JSON 能推进整理进度。兼容旧模型的数组及完整代码块。"""
    text = str(raw or "").strip()
    if text.startswith("```") and text.endswith("```"):
        text = text[3:-3].removeprefix("json").strip()
    parsed = json.loads(text)
    items = parsed.get("candidates") if isinstance(parsed, dict) else parsed
    if not isinstance(items, list):
        raise ValueError("invalid digest envelope")
    for item in items:
        if not isinstance(item, dict):
            raise ValueError("invalid digest item")
        kind = item.get("kind", "add")
        if kind in ("prune", "resolve"):
            value = item.get("target_id") or item.get("id")
        elif kind in ("add", "thread"):
            if kind == "add" and not (isinstance(item.get("title"), str) and item["title"].strip()):
                raise ValueError("missing digest title")
            value = item.get("content")
        else:
            raise ValueError("unknown digest action")
        if not isinstance(value, str) or not value.strip():
            raise ValueError("invalid digest fields")
    return items


def _format_add_badge(item: dict[str, Any]) -> str:
    mk = normalize_kind(str(item.get("memory_kind") or ""))
    sens = bool(item.get("sensitive"))
    labels: list[str] = []
    if mk and mk in _KIND_BADGES:
        labels.append(_KIND_BADGES[mk])
    if sens and mk != "sensitive":
        labels.append(_KIND_BADGES["sensitive"])
    return f"（{' / '.join(labels)}）" if labels else ""


def _format_candidates(candidates: list[dict[str, Any]], days: int) -> str:
    lines = [f"待确认记忆修剪草稿（近 {days} 天，共 {len(candidates)} 条）："]
    for idx, item in enumerate(candidates, 1):
        if not visible(item):
            lines.append(f"{idx}. 已按遗忘规则隐藏，不能写入。")
            continue
        kind = str(item.get("kind") or "add")
        if kind == "prune":
            tid = str(item.get("target_id") or "")
            ttitle = str(item.get("title") or tid)
            reason = str(item.get("reason") or "已过时或与近期事实冲突")
            lines.append(f"{idx}. [修剪] [{tid}] {ttitle}\n   原因：{reason}")
        elif kind == "resolve":
            tid = str(item.get("target_id") or "")
            ttitle = str(item.get("title") or tid)
            reason = str(item.get("reason") or "已告一段落或结束")
            lines.append(f"{idx}. [完结] [{tid}] {ttitle}\n   原因：{reason}（降权保留，可随时查到）")
        elif kind == "thread":
            lines.append(f"{idx}. [线头] 写入 threads：{item['content']}")
        else:
            badge = _format_add_badge(item)
            tags = " / ".join(str(t) for t in (item.get("tags") or []))
            tag_part = f" [{tags}]" if tags else ""
            sup = str(item.get("supersedes") or "").strip()
            sup_part = f"（拟取代 {sup}）" if sup else ""
            rel = [str(r) for r in (item.get("related") or []) if str(r).strip()]
            rel_part = f"（关联 {', '.join(rel)}）" if rel else ""
            lines.append(
                f"{idx}. [新增] {item['title']}{badge}{tag_part}{sup_part}{rel_part}\n   {item['content']}"
            )
    lines.append("回复 /digest keep <编号...>（如 /digest keep 1 3 或 /digest keep all）落盘，或 /digest drop 丢弃。")
    return "\n".join(lines)


def build_digest_prompt(core_port: Any) -> str:
    thread_rule = (
        '- {"kind":"thread","content":"一句值得延续的共同线头/梗/未完好奇心，<=48字"}\n'
        if core_port is not None
        else ""
    )
    return (
        "你是私人记忆花园的克制整理助手。默认 NOOP：绝大多数日常对话不需要记忆改动，"
        "没有真正值得长期记住的新变化就直接返回 {\"candidates\":[]}。\n"
        "允许的建议类型（合计最多 5 条，宁缺毋滥）：\n"
        '- {"kind":"add","title":"<=20字","content":"1-2句清晰陈述","memory_kind":"preference|habit|milestone|ongoing|sensitive",'
        '"sensitive":false,"confidence":1.0,"tags":["标签"],"supersedes":"","related":[]}\n'
        "  最多 3 条；memory_kind 语义：preference=长期偏好，habit=相处习惯/表达偏好（隐式使用），"
        "milestone=重要经历，ongoing=正在进行的事（结束后可完结降权），sensitive=敏感经历（谨慎记录且默认不主动提）。\n"
        "  更新或推翻旧记忆时填 supersedes=旧编号，相关旧记忆填 related=[编号]。\n"
        '- {"kind":"resolve","target_id":"已有活跃ongoing编号","reason":"已结束或告一段落的原因"}\n'
        "  最多 2 条；仅把已结束的阶段性事项标为完结降权，不物理删除。\n"
        '- {"kind":"prune","target_id":"已有活跃编号","reason":"过时或与近期事实矛盾的原因"}\n'
        "  最多 2 条；仅在明确失效或矛盾时提出修剪归档。\n"
        f"{thread_rule}"
        "拒收规则：跳过临时情绪（如今天好烦/好累）、日常琐事（如中午吃了碗面）、一次性吐槽，"
        "以及朋友/同事/影视视频里的第三方经历；严禁把某一天的状态固化成长期性格标签。\n"
        "每条建议在 source_msg_ids 中列出直接依据的用户消息编号（# 后的整数），没有依据就不记。\n"
        "只输出 JSON 对象。"
    )


def normalize_candidates(
    raw_items: list[dict[str, Any]],
    *,
    active_by_id: dict[str, dict[str, Any]],
    existing_items: list[dict[str, Any]],
    cur_threads: str,
    store: Any,
    core_port: Any,
    source_ids: set[int],
    max_add: int = 3,
    max_prune: int = 2,
    max_resolve: int = 2,
    max_thread: int = 1,
    max_total: int = 5,
) -> list[dict[str, Any]]:
    from app_core.storage import forget_policy

    candidates: list[dict[str, Any]] = []
    counts = {"add": 0, "prune": 0, "resolve": 0, "thread": 0}
    seen_targets: set[str] = set()
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        kind = str(item.get("kind") or "add").strip().lower()
        if kind not in ("add", "prune", "resolve", "thread"):
            kind = "add"

        if kind == "prune":
            if counts["prune"] >= max_prune:
                continue
            tid = str(item.get("target_id") or item.get("id") or "").strip()
            target = active_by_id.get(tid)
            if not tid or target is None or tid in seen_targets:
                continue
            reason = " ".join(str(item.get("reason") or "已过时或与近期对话矛盾").split())[:120]
            seen_targets.add(tid)
            candidates.append({"kind": "prune", "target_id": tid, "title": target["title"], "reason": reason})
            counts["prune"] += 1
        elif kind == "resolve":
            if counts["resolve"] >= max_resolve:
                continue
            tid = str(item.get("target_id") or item.get("id") or "").strip()
            target = active_by_id.get(tid)
            if not tid or target is None or tid in seen_targets or target.get("status") == "resolved":
                continue
            reason = " ".join(str(item.get("reason") or "已告一段落或结束").split())[:120]
            seen_targets.add(tid)
            candidates.append({"kind": "resolve", "target_id": tid, "title": target["title"], "reason": reason})
            counts["resolve"] += 1
        elif kind == "thread":
            if core_port is None or counts["thread"] >= max_thread:
                continue
            content = " ".join(str(item.get("content") or "").strip().lstrip("-·• ").split())[:48]
            if len(content) < 2 or forget_policy.is_suppressed(text=content):
                continue
            if _is_dup_thread(content, cur_threads):
                continue
            candidates.append({"kind": "thread", "content": content})
            counts["thread"] += 1
        else:
            if counts["add"] >= max_add:
                continue
            title = str(item.get("title") or "").strip()[:40]
            content = str(item.get("content") or "").strip()[:400]
            if not title or not content:
                continue
            if forget_policy.is_suppressed(text=f"{title}\n{content}"):
                continue
            sup = str(item.get("supersedes") or "").strip()
            if sup and sup in seen_targets:
                continue
            if sup and sup not in active_by_id:
                sup_path = store._note_path(sup)
                if sup_path is None or not sup_path.exists():
                    sup = ""
            raw_rel = item.get("related")
            related: list[str] = []
            if isinstance(raw_rel, list):
                for r in raw_rel:
                    rid = str(r or "").strip()
                    if rid and rid != sup and rid in active_by_id and rid not in related:
                        related.append(rid)
                    if len(related) >= 4:
                        break
            if not sup and _is_dup(title, content, existing_items):
                continue
            raw_tags = item.get("tags")
            tags = [str(t).strip()[:20] for t in raw_tags if str(t).strip()][:5] if isinstance(raw_tags, list) else []
            mem_kind = normalize_kind(str(item.get("memory_kind") or item.get("type") or ""))
            is_sens = normalize_bool(item.get("sensitive")) or mem_kind == "sensitive"
            conf = normalize_confidence(item.get("confidence"), 1.0)
            cand: dict[str, Any] = {
                "kind": "add",
                "title": title,
                "content": content,
                "tags": tags,
                "supersedes": sup,
                "related": related,
            }
            if mem_kind:
                cand["memory_kind"] = mem_kind
            if is_sens:
                cand["sensitive"] = True
            if conf < 1.0:
                cand["confidence"] = round(conf, 2)
            if sup:
                seen_targets.add(sup)
            candidates.append(cand)
            counts["add"] += 1

        candidates[-1]["source_msg_ids"] = sources(item, source_ids)
        if len(candidates) >= max_total:
            break

    return [candidate for candidate in candidates if visible(candidate)]
