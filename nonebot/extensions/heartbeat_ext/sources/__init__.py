"""heartbeat_ext 内置信号源注册表与装配入口。"""
from __future__ import annotations

from ..base import SignalSource, get_source_factory, register_source
from .ai_radar import AiRadarSource
from .countdown import CountdownSource
from .email_imap import EmailSource
from .feed_watch import FeedWatchSource
from .github_source import GitHubSource

register_source("email", EmailSource)
register_source("github", GitHubSource)
register_source("ai_radar", AiRadarSource)
register_source("countdown", CountdownSource)
register_source("feed_watch", FeedWatchSource)


def build_sources(
    enabled_names: list[str],
    sources_cfg: dict,
    full_cfg: dict,
    logger,
) -> list[SignalSource]:
    out: list[SignalSource] = []
    seen: set[str] = set()
    for raw in enabled_names:
        name = str(raw or "").strip().lower()
        if not name or name in seen:
            continue
        seen.add(name)
        factory = get_source_factory(name)
        if factory is None:
            logger.warning("[heartbeat_ext] 未注册的信号源，已跳过：%s", name)
            continue
        out.append(factory(dict(sources_cfg.get(name) or {}), full_cfg))
    return out
