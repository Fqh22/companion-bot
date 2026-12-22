"""只读 GitHub 信号源：严格 HTTP GET，采集未读通知与关注/Star 仓库新 Release。"""
from __future__ import annotations

import datetime as dt
import urllib.parse
from typing import Any

import httpx

from ..base import Signal


async def gh_get(
    client: httpx.AsyncClient,
    path: str,
    token: str,
    api_bases: list[str],
    params: dict[str, Any] | None = None,
) -> Any:
    """严格只读 HTTP GET，遇网络或 5xx 错误依次回退镜像基址。"""
    qs = f"?{urllib.parse.urlencode(params)}" if params else ""
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "companion-bot-heartbeat/1.0",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"

    last_err: Exception | None = None
    for base in api_bases:
        url = base.rstrip("/") + path + qs
        try:
            resp = await client.get(url, headers=headers)
            if resp.status_code in (401, 403, 404, 422):
                resp.raise_for_status()
            if resp.status_code >= 500:
                last_err = httpx.HTTPStatusError("server error", request=resp.request, response=resp)
                continue
            resp.raise_for_status()
            return resp.json()
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code in (401, 403, 404, 422):
                raise
            last_err = exc
        except Exception as exc:  # noqa: BLE001
            last_err = exc
    if last_err is not None:
        raise last_err
    return None


def _clean_repo(name: str) -> str:
    s = str(name or "").strip().strip("/")
    return s if "/" in s and " " not in s else ""


class GitHubSource:
    name = "github"

    def __init__(self, cfg: dict, full_cfg: dict) -> None:
        del full_cfg
        self._cfg = dict(cfg or {})

    async def collect(
        self,
        state: dict,
        *,
        now: dt.datetime,
        force: bool = False,
    ) -> tuple[list[Signal], list[str]]:
        del state
        from app_core.kernel import keys

        key_ref = str(self._cfg.get("key_ref") or "github").strip()
        token = str(keys.get(key_ref) or "").strip()
        if not token:
            return [], ["github: 缺少 github token"]

        bases = [str(b).strip() for b in (self._cfg.get("api_bases") or ["https://api.github.com"]) if str(b).strip()]
        if not bases:
            bases = ["https://api.github.com"]
        timeout = float(self._cfg.get("timeout_seconds", 8.0) or 8.0)
        release_hours = max(1, int(self._cfg.get("release_hours", 48) or 48))
        max_notifs = max(1, min(30, int(self._cfg.get("max_notifications", 15) or 15)))
        max_star_rels = max(0, min(20, int(self._cfg.get("max_star_releases", 10) or 10)))
        watch_repos = [_clean_repo(r) for r in (self._cfg.get("watch_repos") or [])]
        watch_repos = [r for r in watch_repos if r]

        now_utc = now.astimezone(dt.timezone.utc) if now.tzinfo else now.replace(tzinfo=dt.timezone.utc)
        rel_since = (now_utc - dt.timedelta(hours=release_hours)).strftime("%Y-%m-%dT%H:%M:%SZ")
        notif_since = (now_utc - dt.timedelta(hours=48)).strftime("%Y-%m-%dT%H:%M:%SZ")

        signals: list[Signal] = []
        errors: list[str] = []

        async with httpx.AsyncClient(timeout=timeout) as client:
            # 1. 通知（平时仅看未读；force 预览时看近 48h 全部以便确认链路）
            try:
                params = {"all": "true", "since": notif_since, "per_page": max_notifs} if force else {
                    "all": "false",
                    "per_page": max_notifs,
                }
                notifs = await gh_get(client, "/notifications", token, bases, params=params) or []
                for n in notifs:
                    if not isinstance(n, dict):
                        continue
                    nid = str(n.get("id") or "").strip()
                    subj = n.get("subject") or {}
                    repo = str((n.get("repository") or {}).get("full_name") or "").strip()
                    ntype = str(subj.get("type") or "").strip()
                    title = str(subj.get("title") or "").strip()
                    reason = str(n.get("reason") or "").strip()
                    unread = bool(n.get("unread"))
                    updated_at = str(n.get("updated_at") or "").strip()
                    html_url = str((n.get("repository") or {}).get("html_url") or "").strip()
                    if not html_url and repo:
                        html_url = f"https://github.com/{repo}"
                    signals.append(
                        Signal(
                            id=f"github:notif:{nid}:{updated_at}",
                            source="github",
                            title=f"[{repo}] ({ntype}) {title}" if repo else title,
                            summary=f"原因: {reason} | 未读: {'是' if unread else '否'}",
                            ts=updated_at[:16].replace("T", " "),
                            url=html_url,
                        )
                    )
            except Exception as exc:  # noqa: BLE001
                errors.append(f"github.notifications: {type(exc).__name__}")

            # 2. 关注仓库 + 最近 Star 仓库的新 Release
            repos_to_check: list[str] = list(dict.fromkeys(watch_repos))
            if max_star_rels > 0:
                try:
                    stars = await gh_get(
                        client, "/user/starred", token, bases,
                        params={"per_page": max_star_rels},
                    ) or []
                    for s in stars[:max_star_rels]:
                        rname = _clean_repo((s or {}).get("full_name") or "") if isinstance(s, dict) else ""
                        if rname and rname not in repos_to_check:
                            repos_to_check.append(rname)
                except Exception as exc:  # noqa: BLE001
                    errors.append(f"github.starred: {type(exc).__name__}")

            for repo in repos_to_check:
                try:
                    rel = await gh_get(client, f"/repos/{repo}/releases/latest", token, bases)
                except httpx.HTTPStatusError as exc:
                    if exc.response.status_code == 404:
                        continue
                    errors.append(f"github.release({repo}): HTTP{exc.response.status_code}")
                    continue
                except Exception:  # noqa: BLE001
                    continue
                if not isinstance(rel, dict):
                    continue
                pub = str(rel.get("published_at") or "").strip()
                if not pub or pub < rel_since:
                    continue
                tag = str(rel.get("tag_name") or "").strip()
                if not tag:
                    continue
                notes = str(rel.get("body") or "").strip().replace("\r\n", "\n")[:300]
                rel_name = str(rel.get("name") or "").strip()
                summary = f"{rel_name} | {notes}" if rel_name and rel_name != tag else (notes or "新版本发布")
                signals.append(
                    Signal(
                        id=f"github:release:{repo}:{tag}",
                        source="github",
                        title=f"{repo} 发布 {tag}",
                        summary=summary,
                        ts=pub[:16].replace("T", " "),
                        url=str(rel.get("html_url") or f"https://github.com/{repo}/releases"),
                    )
                )

        return signals, errors
