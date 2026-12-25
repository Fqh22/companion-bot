"""heartbeat_ext 调度引擎：护栏、去重、主模型 SILENT 裁判、dry_run/真实投递与日志持久化。"""
from __future__ import annotations

import asyncio
import datetime as dt
import json
import os
import re
from pathlib import Path
from typing import Any

from .base import Signal
from .sources import build_sources

_DEFAULT_SOURCES = ["email", "github", "ai_radar"]
_HM_RE = re.compile(r"^(\d{1,2}):(\d{2})$")
_WEEKDAYS = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")
_SEEN_MAX = 1000
_SEEN_TTL_DAYS = 14
_TOPIC_MAX = 15
_TOPIC_TTL_DAYS = 5
_SLOTS_MAX = 30
_LOG_MAX = 200
_SOURCE_TIMEOUT = 18.0
_JUDGE_TIMEOUT = 25.0


def _parse_hm(text: str) -> int | None:
    m = _HM_RE.fullmatch(str(text or "").strip())
    if not m:
        return None
    hh, mm = int(m.group(1)), int(m.group(2))
    if 0 <= hh < 24 and 0 <= mm < 60:
        return hh * 60 + mm
    return None


def in_quiet_hours(now: dt.datetime, start_hm: str, end_hm: str) -> bool:
    start = _parse_hm(start_hm)
    end = _parse_hm(end_hm)
    if start is None or end is None or start == end:
        return False
    cur = now.hour * 60 + now.minute
    if start < end:
        return start <= cur < end
    return cur >= start or cur < end


def parse_config(ext_cfg: dict | None) -> dict[str, Any]:
    raw = dict(ext_cfg or {})
    sources_raw = raw.get("sources")
    if isinstance(sources_raw, list):
        sources = [str(x).strip().lower() for x in sources_raw if str(x).strip()]
    else:
        sources = list(_DEFAULT_SOURCES)
    return {
        "dry_run": bool(raw.get("dry_run", True)),
        "channel": str(raw.get("channel") or "feishu").strip().lower(),
        "interval_minutes": max(5, int(raw.get("interval_minutes", 60) or 60)),
        "quiet_start": str(raw.get("quiet_start") or "23:30").strip(),
        "quiet_end": str(raw.get("quiet_end") or "08:30").strip(),
        "max_daily": max(0, int(raw.get("max_daily", 2) if raw.get("max_daily") is not None else 2)),
        "chat_cooldown_minutes": max(0, int(raw.get("chat_cooldown_minutes", 20) if raw.get("chat_cooldown_minutes") is not None else 20)),
        "unanswered_cooldown_hours": max(0, int(raw.get("unanswered_cooldown_hours", 12) if raw.get("unanswered_cooldown_hours") is not None else 12)),
        "sources": sources,
        "sources_config": dict(raw.get("sources_config") or {}),
    }


def _is_silent_reply(text: str) -> bool:
    s = (text or "").strip()
    if not s:
        return True
    upper = s.upper()
    return upper == "SILENT" or upper.startswith(("SILENT\n", "SILENT ", "SILENT:", "SILENT：")) or s == "静默"


def _default_state() -> dict[str, Any]:
    return {
        "paused": False,
        "seen": {},
        "ai_radar_slots_done": [],
        "recent_topics": [],
        "sent_day": "",
        "sent_today": 0,
        "last_sent_ts": 0.0,
        "last_tick": None,
    }


class HeartbeatStore:
    def __init__(self, data_dir: Path) -> None:
        self.data_dir = Path(data_dir)
        self.state_path = self.data_dir / "state.json"
        self.log_path = self.data_dir / "history.jsonl"

    def load(self) -> dict[str, Any]:
        st = _default_state()
        if not self.state_path.exists():
            return st
        try:
            data = json.loads(self.state_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                st.update(data)
        except Exception:  # noqa: BLE001
            return _default_state()
        if not isinstance(st.get("seen"), dict):
            st["seen"] = {}
        if not isinstance(st.get("ai_radar_slots_done"), list):
            st["ai_radar_slots_done"] = []
        if not isinstance(st.get("recent_topics"), list):
            st["recent_topics"] = []
        return st

    def prune(self, state: dict[str, Any], now_ts: float) -> None:
        seen_cutoff = now_ts - _SEEN_TTL_DAYS * 86400
        seen = {
            str(k): float(v)
            for k, v in (state.get("seen") or {}).items()
            if isinstance(v, (int, float)) and float(v) >= seen_cutoff
        }
        if len(seen) > _SEEN_MAX:
            keep = sorted(seen.items(), key=lambda kv: kv[1], reverse=True)[:_SEEN_MAX]
            seen = dict(keep)
        state["seen"] = seen

        slots = [str(x) for x in (state.get("ai_radar_slots_done") or []) if x]
        state["ai_radar_slots_done"] = slots[-_SLOTS_MAX:]

        topic_cutoff = now_ts - _TOPIC_TTL_DAYS * 86400
        topics = [
            t for t in (state.get("recent_topics") or [])
            if isinstance(t, dict) and float(t.get("ts") or 0) >= topic_cutoff and t.get("summary")
        ]
        state["recent_topics"] = topics[-_TOPIC_MAX:]

    def save(self, state: dict[str, Any], now_ts: float) -> None:
        clean = {k: v for k, v in state.items() if not str(k).startswith("_")}
        self.prune(clean, now_ts)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        tmp = self.state_path.with_name(self.state_path.name + ".tmp")
        tmp.write_text(json.dumps(clean, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, self.state_path)

    def append_log(self, entry: dict[str, Any]) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        lines: list[str] = []
        if self.log_path.exists():
            try:
                lines = [ln for ln in self.log_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
            except Exception:  # noqa: BLE001
                lines = []
        lines.append(json.dumps(entry, ensure_ascii=False))
        lines = lines[-_LOG_MAX:]
        tmp = self.log_path.with_name(self.log_path.name + ".tmp")
        tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
        os.replace(tmp, self.log_path)

    def recent_logs(self, limit: int = 5) -> list[dict[str, Any]]:
        if not self.log_path.exists():
            return []
        try:
            lines = [ln for ln in self.log_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
        except Exception:  # noqa: BLE001
            return []
        out: list[dict[str, Any]] = []
        for ln in reversed(lines[-max(1, min(15, int(limit))):]):
            try:
                obj = json.loads(ln)
                if isinstance(obj, dict):
                    out.append(obj)
            except Exception:  # noqa: BLE001
                continue
        return out


def _pick_balanced(signals: list[Signal], limit: int = 12) -> list[Signal]:
    """按信号源轮询挑选候选，防止单一高频源挤掉邮件或 GitHub 通知。"""
    if len(signals) <= limit:
        return list(signals)
    buckets: dict[str, list[Signal]] = {}
    order: list[str] = []
    for sig in signals:
        if sig.source not in buckets:
            buckets[sig.source] = []
            order.append(sig.source)
        buckets[sig.source].append(sig)
    picked: list[Signal] = []
    idx = 0
    while len(picked) < limit:
        added = False
        for src in order:
            items = buckets[src]
            if idx < len(items):
                picked.append(items[idx])
                added = True
                if len(picked) >= limit:
                    break
        if not added:
            break
        idx += 1
    return picked


def _format_signals(signals: list[Signal], seen_ids: set[str], max_chars: int = 4200) -> str:
    blocks: list[str] = []
    used = 0
    for idx, sig in enumerate(signals, 1):
        tag = "旧/已见过" if sig.id in seen_ids else "新"
        lines = [f"{idx}. [{sig.source} | {tag}] {sig.title}"]
        if sig.ts:
            lines.append(f"   时间: {sig.ts}")
        if sig.summary:
            lines.append(f"   摘要: {sig.summary}")
        if sig.url:
            lines.append(f"   链接: {sig.url}")
        chunk = "\n".join(lines)
        if blocks and used + len(chunk) + 2 > max_chars:
            break
        blocks.append(chunk)
        used += len(chunk) + 2
    return "\n\n".join(blocks)


class HeartbeatEngine:
    def __init__(self, core: Any, ext_cfg: dict | None, data_dir: Path, logger) -> None:
        self.core = core
        self.ext_cfg = dict(ext_cfg or {})
        self.store = HeartbeatStore(data_dir)
        self.logger = logger
        self._lock = asyncio.Lock()

    def _full_cfg(self) -> dict[str, Any]:
        full = getattr(self.core, "cfg", None)
        if isinstance(full, dict) and full:
            return full
        try:
            from app_core import config as _cfg
            return _cfg.load()
        except Exception:  # noqa: BLE001
            return {}

    def _owner_session(self, full_cfg: dict[str, Any]) -> str:
        try:
            from app_core import config as _cfg
            sess = str(_cfg.owner_session() or "").strip()
            if sess:
                return sess
        except Exception:  # noqa: BLE001
            pass
        admin_uid = str(getattr(self.core, "admin_uid", "") or (full_cfg.get("admin") or {}).get("user_id") or "").strip()
        if admin_uid and admin_uid != "0":
            return f"private:{admin_uid}"
        return str(getattr(self.core, "platform_owner_session", "") or "").strip()

    def _persona_prompt(self, session: str) -> str:
        fn = getattr(self.core, "persona_for", None)
        if callable(fn):
            try:
                p = fn(session) or {}
                if isinstance(p, dict):
                    return str(p.get("system_prompt") or "").strip()
            except Exception:  # noqa: BLE001
                pass
        return ""

    async def _check_chat_guard(
        self,
        session: str,
        now_ts: float,
        state: dict[str, Any],
        settings: dict[str, Any],
    ) -> str:
        hist_fn = getattr(self.core, "history", None)
        if not session or not callable(hist_fn):
            return ""
        try:
            rows = await hist_fn(session, max_items=4)
        except Exception:  # noqa: BLE001
            return ""
        if not rows:
            return ""

        last_user_ts = 0.0
        for row in rows:
            if row.get("role") == "user":
                last_user_ts = max(last_user_ts, float(row.get("ts") or 0))
        chat_cd = settings["chat_cooldown_minutes"] * 60
        if chat_cd > 0 and last_user_ts > 0 and (now_ts - last_user_ts) < chat_cd:
            return "recent_chat"

        unans_cd = settings["unanswered_cooldown_hours"] * 3600
        last_sent_ts = float(state.get("last_sent_ts") or 0)
        if (
            unans_cd > 0
            and last_sent_ts > 0
            and (now_ts - last_sent_ts) < unans_cd
            and last_user_ts < last_sent_ts
            and rows[-1].get("role") == "assistant"
        ):
            return "awaiting_reply"
        return ""

    def _build_judge_messages(
        self,
        session: str,
        now: dt.datetime,
        candidates: list[Signal],
        seen_ids: set[str],
        recent_topics: list[dict[str, Any]],
    ) -> list[dict[str, str]]:
        persona = self._persona_prompt(session)
        rules = (
            "你正在进行一次后台主动巡检（Heartbeat）。请判断是否值得现在专门给对方发一条轻消息。\n"
            "原则：\n"
            "1. 默认保持静默：只要没有明显新意、不够重要、像是广告/水文/旧闻，或与最近提过的话题重复，就**只输出 SILENT**（不要加标点或解释）。\n"
            "2. 只有真正值得顺手提一嘴时才开口：\n"
            "   - email：真人来信、官方/面试/账单/重要服务变更通知（忽略推广、周刊、常规通知）；\n"
            "   - github：需要对方关注的新 Issue/PR/评论，或关注仓库的实质性大版本更新；\n"
            "   - ai_radar：优先关注新发布的一线大模型、新上架的免费/白嫖模型、近期限时免费或明显降价活动；**忽略长期常驻的新用户注册送额度/常规推广**，严防旧闻当新闻和营销号水文；\n"
            "   - countdown：临近到期、续费或重要日子的倒计时提醒（如 7/3/1/0 天节点）；\n"
            "   - feed_watch：精选订阅博客出现有意思的实质性新文章时才轻提一句。\n"
            "3. 若决定开口：像熟悉的朋友顺手戳他一句，1～3 句短话，总长不超过 180 字；不要早报标题/分点汇报腔，不要编造未在信号中出现的细节；有链接时顺手带上链接。"
        )
        system = f"{persona}\n\n{rules}" if persona else rules
        wd = _WEEKDAYS[now.weekday()]
        topics_text = (
            "\n".join(f"- {t.get('day', '')} {t.get('summary', '')}" for t in recent_topics[-10:])
            if recent_topics
            else "（无）"
        )
        sig_text = _format_signals(candidates, seen_ids)
        user = (
            f"当前时间：{now.strftime('%Y-%m-%d %H:%M')} {wd}\n"
            f"最近已主动提过的话题（避免重复）：\n{topics_text}\n\n"
            f"本次采集到的候选信号：\n{sig_text}\n\n"
            "请直接输出 SILENT，或者直接输出要发给他的那一两句话。"
        )
        return [{"role": "system", "content": system}, {"role": "user", "content": user}]

    def set_paused(self, paused: bool) -> dict[str, Any]:
        now_ts = dt.datetime.now().timestamp()
        state = self.store.load()
        state["paused"] = bool(paused)
        self.store.save(state, now_ts)
        return state

    async def tick(
        self,
        *,
        now: dt.datetime | None = None,
        force: bool = False,
        dry_run_override: bool | None = None,
        commit_seen: bool = True,
        only_sources: list[str] | None = None,
    ) -> dict[str, Any]:
        async with self._lock:
            now_dt = now or dt.datetime.now()
            now_ts = now_dt.timestamp()
            today = now_dt.strftime("%Y-%m-%d")
            full_cfg = self._full_cfg()
            settings = parse_config(self.ext_cfg)
            effective_dry_run = settings["dry_run"] if dry_run_override is None else bool(dry_run_override)
            state = self.store.load()
            if state.get("sent_day") != today:
                state["sent_day"] = today
                state["sent_today"] = 0

            def _finish(result: dict[str, Any], *, persist_state: bool) -> dict[str, Any]:
                entry = {
                    "at": now_dt.strftime("%Y-%m-%d %H:%M:%S"),
                    "decision": result["decision"],
                    "reason": result.get("reason", ""),
                    "mode": "dry_run" if effective_dry_run else "live",
                    "force": force,
                    "signals": result.get("signal_count", 0),
                    "candidates": result.get("candidate_count", 0),
                    "errors": result.get("errors", []),
                    "draft": str(result.get("draft") or "")[:200],
                }
                if persist_state:
                    state["last_tick"] = entry
                    self.store.save(state, now_ts)
                if commit_seen or force:
                    self.store.append_log(entry)
                return result

            session = self._owner_session(full_cfg)
            if not force:
                if state.get("paused"):
                    return _finish({"decision": "SKIPPED", "reason": "paused", "errors": []}, persist_state=True)
                if in_quiet_hours(now_dt, settings["quiet_start"], settings["quiet_end"]):
                    return _finish({"decision": "SKIPPED", "reason": "quiet_hours", "errors": []}, persist_state=True)
                if not effective_dry_run and int(state.get("sent_today") or 0) >= settings["max_daily"]:
                    return _finish({"decision": "SKIPPED", "reason": "daily_cap", "errors": []}, persist_state=True)
                guard_reason = await self._check_chat_guard(session, now_ts, state, settings)
                if guard_reason:
                    return _finish({"decision": "SKIPPED", "reason": guard_reason, "errors": []}, persist_state=True)

            enabled = settings["sources"]
            if only_sources:
                want = {str(x).strip().lower() for x in only_sources if str(x).strip()}
                enabled = [s for s in enabled if s in want]
                if not enabled:
                    enabled = list(want)
            sources = build_sources(enabled, settings["sources_config"], full_cfg, self.logger)
            if not sources:
                return _finish(
                    {"decision": "NO_SIGNAL", "reason": "no_sources", "signal_count": 0, "candidate_count": 0, "errors": []},
                    persist_state=commit_seen,
                )

            work_state = {
                "ai_radar_slots_done": list(state.get("ai_radar_slots_done") or []),
                "_pending_ai_slots": [],
            }

            async def _run_one(src) -> tuple[list[Signal], list[str]]:
                try:
                    return await asyncio.wait_for(
                        src.collect(work_state, now=now_dt, force=force),
                        timeout=_SOURCE_TIMEOUT,
                    )
                except asyncio.TimeoutError:
                    return [], [f"{src.name}: timeout"]
                except Exception as exc:  # noqa: BLE001
                    return [], [f"{src.name}: {type(exc).__name__}"]

            results = await asyncio.gather(*(_run_one(s) for s in sources))
            all_signals: list[Signal] = []
            errors: list[str] = []
            for sigs, errs in results:
                all_signals.extend(sigs)
                errors.extend(errs)

            pending_slots = list(dict.fromkeys(work_state.get("_pending_ai_slots") or []))
            if commit_seen and pending_slots:
                state["ai_radar_slots_done"] = list(dict.fromkeys([*state["ai_radar_slots_done"], *pending_slots]))

            seen_ids = set(state.get("seen") or {})
            unseen = [s for s in all_signals if s.id not in seen_ids]
            if force:
                already_seen = [s for s in all_signals if s.id in seen_ids]
                candidates = _pick_balanced(unseen, 12)
                if len(candidates) < 12:
                    candidates.extend(_pick_balanced(already_seen, 12 - len(candidates)))
            else:
                candidates = _pick_balanced(unseen, 12)

            if not candidates:
                return _finish(
                    {
                        "decision": "NO_SIGNAL",
                        "reason": "empty",
                        "signal_count": len(all_signals),
                        "candidate_count": 0,
                        "unseen_count": 0,
                        "titles": [],
                        "errors": errors,
                    },
                    persist_state=commit_seen,
                )

            messages = self._build_judge_messages(
                session, now_dt, candidates, seen_ids, list(state.get("recent_topics") or [])
            )
            try:
                if hasattr(self.core, "complete_raw"):
                    res = await asyncio.wait_for(
                        self.core.complete_raw(messages, max_tokens=2048, thinking=False, purpose="heartbeat"),
                        timeout=_JUDGE_TIMEOUT,
                    )
                    raw_reply = res.get("content", "") if isinstance(res, dict) else str(res or "")
                else:
                    raw_reply = await asyncio.wait_for(
                        self.core.complete(messages, max_tokens=2048),
                        timeout=_JUDGE_TIMEOUT,
                    )
            except Exception as exc:  # noqa: BLE001
                errors.append(f"judge: {type(exc).__name__}")
                return _finish(
                    {
                        "decision": "ERROR",
                        "reason": f"judge_{type(exc).__name__}",
                        "signal_count": len(all_signals),
                        "candidate_count": len(candidates),
                        "unseen_count": len(unseen),
                        "titles": [s.title for s in candidates],
                        "errors": errors,
                    },
                    persist_state=commit_seen,
                )

            draft = str(raw_reply or "").strip()
            if commit_seen:
                for sig in candidates:
                    state["seen"][sig.id] = now_ts

            base_result: dict[str, Any] = {
                "signal_count": len(all_signals),
                "candidate_count": len(candidates),
                "unseen_count": len(unseen),
                "titles": [f"[{s.source}] {s.title}" for s in candidates],
                "errors": errors,
            }

            if _is_silent_reply(draft):
                base_result["decision"] = "SILENT"
                base_result["reason"] = "model_silent"
                base_result["draft"] = ""
                return _finish(base_result, persist_state=commit_seen)

            draft = draft[:600]
            base_result["draft"] = draft

            if effective_dry_run:
                base_result["decision"] = "DRY_RUN"
                base_result["reason"] = "dry_run"
                return _finish(base_result, persist_state=commit_seen)

            # 真实投递（仅在 dry_run=false 时触发）
            receipt = False
            pc = getattr(self.core, "proactive_channels", None)
            if pc is not None:
                receipt = await pc.send(draft, settings["channel"])
            if receipt:
                rec_fn = getattr(self.core, "record_assistant", None)
                if session and callable(rec_fn):
                    await rec_fn(session, draft, kind="proactive:heartbeat")
                state["sent_today"] = int(state.get("sent_today") or 0) + 1
                state["last_sent_ts"] = now_ts
                state["recent_topics"].append({
                    "ts": now_ts,
                    "day": today,
                    "summary": draft.replace("\n", " ")[:60],
                })
                base_result["decision"] = "SENT"
                base_result["reason"] = settings["channel"]
            else:
                base_result["decision"] = "SEND_FAILED"
                base_result["reason"] = f"channel:{settings['channel']}"
            return _finish(base_result, persist_state=commit_seen)
