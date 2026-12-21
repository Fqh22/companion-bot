"""HKUDS/nanobot 通道外设薄桥接层。

仅在运行时延迟导入 `nanobot`，不修改上游源码，也不成为 `companion-bot` 的强制依赖。
只依赖门面模块（engine / runner / delivery / turn / inbound_turns / kernel.keys），
不触碰内部业务实现，也不依赖 `nonebot`。
"""
from __future__ import annotations

import asyncio
import logging
import re
from pathlib import Path
from typing import Any

from app_core.delivery import BUFFERED, DELIVERY_UNKNOWN, Capability, DeliveryResult, Receipt, plan_delivery
from app_core.engine import InboundMessage
from app_core.inbound_turns import InboundTurns
from app_core.runner import request_supersede, run_private_turn
from app_core.turn import Turn

log = logging.getLogger("qqbot.nanobot")

_QUOTE_PREFIX_RE = re.compile(
    r"^\[Reply to(?:\s+(?:bot|@[^\]:\n]+|external message(?:\s+from\s+[^\]:\n]+)?))?:\s*"
    r"([\s\S]*?)\](?:\r?\n|$)"
)
_SAFE_OUTBOUND_META_KEYS = ("message_id", "chat_type", "thread_id", "message_thread_id", "reply_to")
_IMAGE_EXTS = frozenset({".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".tif", ".tiff"})
_EXPLICIT_FAIL_ERRORS = frozenset({"ChannelNotReadyError", "DeliveryRejectedError"})


def split_quote_prefix(text: str) -> tuple[str, str | None]:
    """拆出 nanobot 通道（飞书/官方 QQ/TG）拼在正文开头的引用块。"""
    raw = str(text or "")
    match = _QUOTE_PREFIX_RE.match(raw)
    if not match:
        return raw, None
    quote = match.group(1).strip() or None
    clean = raw[match.end():].strip()
    return clean, quote


def is_group_message(msg: Any) -> bool:
    """判断 nanobot InboundMessage 是否来自群聊。"""
    meta = getattr(msg, "metadata", None) or {}
    if meta.get("is_group") is True or meta.get("chat_type") == "group":
        return True
    chat_id = str(getattr(msg, "chat_id", "") or "")
    return chat_id.startswith("group:")


def collect_owner_identities(cfg: dict | None) -> set[tuple[str, str]]:
    """汇总所有可信主人外部身份 (platform, user_id)。"""
    data = cfg if isinstance(cfg, dict) else {}
    owners: set[tuple[str, str]] = set()
    admin = data.get("admin") or {}
    uid = str(admin.get("user_id") or "").strip()
    if uid and uid != "0":
        owners.add(("qq", uid))
        owners.add(("napcat", uid))
    for source in (
        admin.get("identities") or (),
        (data.get("nanobot_channels") or {}).get("owner_identities") or (),
    ):
        for item in source:
            if not isinstance(item, dict):
                continue
            plat = str(item.get("platform") or "").strip().lower()
            ext_id = str(item.get("user_id") or "").strip()
            if plat and ext_id:
                owners.add((plat, ext_id))
    return owners


def resolve_session(
    core: Any,
    platform: str,
    sender_id: str,
    *,
    owner_identities: set[tuple[str, str]] | None = None,
) -> str:
    """跨平台单主体身份归一：主人各端汇入同一条 private:<id> 时间线。"""
    plat = str(platform or "").strip().lower()
    uid = str(sender_id or "").strip()
    if not plat or not uid:
        raise ValueError("platform 和 sender_id 不能为空")
    owners = owner_identities or set()
    if (plat, uid) in owners:
        admin_uid = str(getattr(core, "admin_uid", "") or "").strip()
        if admin_uid:
            core.identity.link(plat, uid, admin_uid)
            return f"private:{admin_uid}"
        internal = core.identity.resolve(plat, uid)
        admin_ids = getattr(core, "admin_ids", None)
        if isinstance(admin_ids, list) and internal not in admin_ids:
            admin_ids.append(internal)
        return f"private:{internal}"
    internal = core.identity.resolve(plat, uid)
    return f"private:{internal}"


def classify_send_error(exc: BaseException) -> DeliveryResult:
    """将 nanobot 通道发送异常翻译为三态回执语义。"""
    names = {cls.__name__ for cls in type(exc).__mro__}
    if names & _EXPLICIT_FAIL_ERRORS:
        return False
    return DELIVERY_UNKNOWN


def safe_outbound_metadata(metadata: dict | None) -> dict[str, Any]:
    """仅保留投递安全字段，避免触发 nanobot 内部流式/副作用钩子。"""
    if not isinstance(metadata, dict):
        return {}
    return {
        key: metadata[key]
        for key in _SAFE_OUTBOUND_META_KEYS
        if key in metadata and metadata[key] is not None
    }


def extract_onebot_text(message: Any, *, max_chars: int = 300) -> str:
    """从 OneBot v11 get_msg 的 message（segment 列表或字符串）提取纯文本摘要。"""
    if isinstance(message, str):
        return message.strip()[:max_chars]
    if not isinstance(message, list):
        return ""
    parts: list[str] = []
    for seg in message:
        if not isinstance(seg, dict):
            continue
        stype = seg.get("type")
        data = seg.get("data") if isinstance(seg.get("data"), dict) else {}
        if stype == "text":
            txt = str(data.get("text") or "").strip()
            if txt:
                parts.append(txt)
        elif stype == "image":
            parts.append("[图片]")
        elif stype == "at":
            parts.append(f"@{data.get('qq', '')}")
        elif stype == "face":
            parts.append("[表情]")
    return " ".join(p for p in parts if p).strip()[:max_chars]


async def _fetch_napcat_quote(channel: Any, reply_to: str) -> str | None:
    """经 NapcatChannel 的 OneBot get_msg 动作补拉引用原文，失败安静降级。"""
    if not reply_to or not str(reply_to).isdigit():
        return None
    call_action = getattr(channel, "_call_action", None)
    if not callable(call_action) or getattr(channel, "_ws", None) is None:
        return None
    try:
        resp = await call_action("get_msg", {"message_id": int(reply_to)}, timeout=2.0)
    except Exception as exc:  # noqa: BLE001
        log.debug("[nanobot:napcat] get_msg 拉取引用失败 id=%s：%s", reply_to, type(exc).__name__)
        return None
    data = resp.get("data") if isinstance(resp, dict) else None
    if not isinstance(data, dict):
        return None
    raw = data.get("message")
    text = extract_onebot_text(raw)
    if not text and data.get("raw_message"):
        text = extract_onebot_text(str(data.get("raw_message")))
    return text or None


def _split_media(media: list[str] | tuple[str, ...] | None) -> tuple[list[str], list[str]]:
    images: list[str] = []
    notes: list[str] = []
    for ref in media or ():
        s = str(ref or "").strip()
        if not s:
            continue
        suffix = Path(s.split("?", 1)[0]).suffix.lower()
        if suffix in _IMAGE_EXTS:
            images.append(s)
        else:
            name = Path(s).name or "附件"
            notes.append(f"[收到附件：{name}]")
    return images, notes


class NanobotChannelAdapter:
    """将单个 nanobot BaseChannel 包装为 TurnRunner 的 PrivateChannel。"""

    forms = {"text", "image"}

    def __init__(
        self,
        channel: Any,
        chat_id: str,
        metadata: dict | None = None,
        *,
        send_lock: asyncio.Lock | None = None,
    ) -> None:
        self.channel = channel
        self.chat_id = str(chat_id)
        self.outbound_meta = safe_outbound_metadata(metadata)
        self._send_lock = send_lock if send_lock is not None else asyncio.Lock()
        self.defer_text = False
        self.buffered: list[str] = []
        self.sent_text: list[str] = []

    async def _send_outbound(self, out: Any) -> DeliveryResult:
        async with self._send_lock:
            bot_ids = getattr(self.channel, "_bot_outbound_ids", None)
            before = (len(bot_ids), bot_ids[-1] if bot_ids else None) if bot_ids is not None else None
            try:
                await self.channel.send(out)
            except Exception as exc:  # noqa: BLE001
                log.warning("[nanobot:%s] send 异常：%s", self.channel.name, type(exc).__name__)
                return classify_send_error(exc)
            mid = ""
            if before is not None and bot_ids is not None and len(bot_ids) > 0:
                after = (len(bot_ids), bot_ids[-1])
                if after[0] > before[0] or after[1] != before[1]:
                    mid = str(after[1])
            return Receipt(self.channel.name, mid)

    async def send_text(self, session: str, text: str) -> DeliveryResult:
        if self.defer_text:
            self.buffered.append(text)
            return BUFFERED
        from nanobot.bus.events import OutboundMessage as NanobotOutbound

        out = NanobotOutbound(
            channel=self.channel.name,
            chat_id=self.chat_id,
            content=text,
            metadata=dict(self.outbound_meta),
        )
        res = await self._send_outbound(out)
        if isinstance(res, Receipt):
            self.sent_text.append(text)
        return res

    async def send_part(self, session: str, part: Any) -> DeliveryResult:
        form = getattr(part, "form", "")
        content = getattr(part, "content", "")
        if form == "text":
            return await self.send_text(session, str(content))
        if form == "image":
            from nanobot.bus.events import OutboundMessage as NanobotOutbound

            out = NanobotOutbound(
                channel=self.channel.name,
                chat_id=self.chat_id,
                content="",
                media=[str(content)],
                metadata=dict(self.outbound_meta),
            )
            return await self._send_outbound(out)
        return False

    async def typing(self, session: str, on: bool) -> None:
        return None


async def _noop_async(*args: Any, **kwargs: Any) -> str:
    return ""


class NanobotBridge:
    """消费 nanobot MessageBus，将多平台消息汇入 companion-bot 极薄内核。"""

    def __init__(
        self,
        application: Any,
        cfg: dict | None = None,
        *,
        bus: Any = None,
        channels: dict[str, Any] | None = None,
        allow_groups: bool = False,
    ) -> None:
        self.application = application
        self.engine = application.engine
        self.core = application.core
        self.cfg = cfg if isinstance(cfg, dict) else {}
        self.owner_identities = collect_owner_identities(self.cfg)
        self.allow_groups = bool(allow_groups)
        self._max_text_chars = int(
            ((self.cfg.get("nanobot_channels") or {}).get("max_text_chars") or 4000)
        )

        if bus is None:
            from nanobot.bus.queue import MessageBus

            bus = MessageBus()
        self.bus = bus
        self.channels: dict[str, Any] = dict(channels) if channels is not None else self._load_channels()
        self._send_locks: dict[str, asyncio.Lock] = {}
        self._routes: dict[str, tuple[str, str, str, dict[str, Any]]] = {}
        self._tasks: list[asyncio.Task[Any]] = []

        chat_cfg = self.cfg.get("chat") or {}
        self.inbound_turns: InboundTurns[str] = InboundTurns(
            self._handle_batch,
            text_gap=float(chat_cfg.get("text_settle_seconds", 2.0)),
            media_gap=float(chat_cfg.get("media_settle_seconds", 1.5)),
            media_only_gap=(
                float(chat_cfg["media_only_settle_seconds"])
                if "media_only_settle_seconds" in chat_cfg
                else None
            ),
            on_text_supplement=self._on_supplement,
        )

    @staticmethod
    def available_channels() -> list[str]:
        from nanobot.channels.registry import discover_plugins

        return sorted(discover_plugins().keys())

    @staticmethod
    def diagnose_config(cfg: dict | None) -> list[str]:
        """脱敏配置自检（绝不打印任何密钥或 Token 原文）。"""
        data = cfg if isinstance(cfg, dict) else {}
        lines: list[str] = []
        mode = str((data.get("kernel") or {}).get("mode") or "legacy")
        lines.append(f"kernel.mode: {mode}")
        admin_uid = str((data.get("admin") or {}).get("user_id") or "").strip()
        lines.append(f"admin.user_id: {'已配置' if admin_uid and admin_uid != '0' else '未配置'}")
        owners = collect_owner_identities(data)
        lines.append(f"owner_identities: {len(owners)} 项")
        nb_cfg = data.get("nanobot_channels") or {}
        ch_root = nb_cfg.get("channels") or {}
        enabled = [name for name, item in ch_root.items() if isinstance(item, dict) and item.get("enabled")]
        lines.append(f"enabled_channels: {', '.join(enabled) if enabled else '（无）'}")
        try:
            from app_core.kernel import keys
        except Exception:  # noqa: BLE001
            keys = None
        llm_ref = str((data.get("llm") or {}).get("key_ref") or "deepseek").strip() or "deepseek"
        llm_ok = False
        if keys is not None:
            try:
                llm_ok = bool(keys.get(llm_ref))
            except Exception:  # noqa: BLE001
                llm_ok = False
        lines.append(f"llm.key ({llm_ref}): {'已配置' if llm_ok else '未配置'}")
        plugins: dict[str, Any] = {}
        nanobot_ok = False
        try:
            from nanobot.channels.registry import discover_plugins

            plugins = discover_plugins()
            nanobot_ok = True
        except Exception as exc:  # noqa: BLE001
            lines.append(f"nanobot: 不可用（{type(exc).__name__}）")
        if nanobot_ok:
            lines.append(f"nanobot: 可用（可发现 {len(plugins)} 个通道）")
        for name in enabled:
            raw = dict(ch_root.get(name) or {})
            sec = {}
            if keys is not None:
                try:
                    sec = keys.section(f"nanobot_{name}") or keys.section(name)
                except Exception:  # noqa: BLE001
                    sec = {}
            if name == "napcat":
                ws_url = str(raw.get("ws_url") or sec.get("ws_url") or "").strip()
                lines.append(f"  napcat.ws_url: {'已配置' if ws_url else '未配置'}")
                if raw.get("access_token") not in (None, ""):
                    tok_state = "已配置(配置内)"
                elif isinstance(sec, dict) and sec.get("access_token") not in (None, ""):
                    tok_state = "已配置(来自keys.json)"
                else:
                    tok_state = "未配置"
                lines.append(f"  napcat.access_token: {tok_state}")
            if nanobot_ok:
                plugin = plugins.get(name)
                if plugin is None:
                    lines.append(f"  {name}.plugin: 未找到")
                else:
                    try:
                        plugin.load_channel_class()
                        lines.append(f"  {name}.sdk: 可加载")
                    except Exception as exc:  # noqa: BLE001
                        lines.append(f"  {name}.sdk: 缺失或加载失败（{type(exc).__name__}）")
        return lines

    def _load_channels(self) -> dict[str, Any]:
        nb_cfg = self.cfg.get("nanobot_channels") or {}
        ch_root = nb_cfg.get("channels") or {}
        if not ch_root:
            return {}
        from app_core import paths as _paths
        from app_core.kernel import keys
        from nanobot.channels.registry import load_channel_plugin
        from nanobot.config.home import set_home_path

        set_home_path(_paths.DATA / "nanobot")

        loaded: dict[str, Any] = {}
        for name, raw_cfg in ch_root.items():
            if not isinstance(raw_cfg, dict) or not raw_cfg.get("enabled"):
                continue
            merged = dict(raw_cfg)
            merged.pop("enabled", None)
            # 密钥统一从 keys.json 读取；config.yaml 留空占位也可被覆盖。
            secret_cfg = keys.section(f"nanobot_{name}") or keys.section(name)
            if isinstance(secret_cfg, dict):
                for key, val in secret_cfg.items():
                    if (key not in merged or merged[key] in (None, "")) and val not in (None, ""):
                        merged[key] = val
            # 权限和陌生人人格统一由 companion-bot 内核接管。
            if "allow_from" not in merged and "allowFrom" not in merged:
                merged["allow_from"] = ["*"]
            cls = load_channel_plugin(name).load_channel_class()
            loaded[name] = cls(merged, self.bus)
        return loaded

    def _on_supplement(self, session: str) -> str:
        route = self._routes.get(session)
        if not route:
            return ""
        channel_name, chat_id, sender_id, _ = route
        window = f"{channel_name}:{chat_id or sender_id or session}"
        return request_supersede(session, platform=channel_name, window=window)

    async def _ingest_one(self, msg: Any) -> asyncio.Task[Any] | None:
        if hasattr(msg, "is_user_input") and not msg.is_user_input:
            return None
        if not self.allow_groups and is_group_message(msg):
            return None
        channel_name = str(getattr(msg, "channel", "") or "").strip().lower()
        sender_id = str(getattr(msg, "sender_id", "") or "").strip()
        chat_id = str(getattr(msg, "chat_id", "") or sender_id).strip()
        if not channel_name or not sender_id:
            return None
        raw_meta = dict(getattr(msg, "metadata", None) or {})
        clean_text, quote_text = split_quote_prefix(str(getattr(msg, "content", "") or ""))
        images, attach_notes = _split_media(getattr(msg, "media", None))
        texts: list[str] = []
        if clean_text.strip():
            texts.append(clean_text.strip())
        texts.extend(attach_notes)

        event_id = raw_meta.get("message_id")
        reply_to = raw_meta.get("reply_to") or raw_meta.get("reply_to_message_id") or raw_meta.get("parent_id")
        turn_meta: dict[str, Any] = {}
        if event_id is not None and str(event_id).strip():
            turn_meta["event_id"] = str(event_id).strip()
        if reply_to is not None and str(reply_to).strip():
            turn_meta["reply_to"] = str(reply_to).strip()
            if channel_name == "napcat" and not quote_text:
                fetched = await _fetch_napcat_quote(self.channels.get(channel_name), turn_meta["reply_to"])
                if fetched:
                    quote_text = fetched
        if quote_text:
            turn_meta["quote_text"] = quote_text

        turn = Turn(texts=texts, images=images, meta=turn_meta)
        if turn.empty():
            return None

        session = await asyncio.to_thread(
            resolve_session,
            self.core,
            channel_name,
            sender_id,
            owner_identities=self.owner_identities,
        )
        self._routes[session] = (channel_name, chat_id, sender_id, raw_meta)
        return self.inbound_turns.submit(session, turn)

    async def _consume_loop(self) -> None:
        while True:
            msg = await self.bus.consume_inbound()
            try:
                await self._ingest_one(msg)
            except Exception:  # noqa: BLE001
                log.exception("[nanobot] 入站消息处理失败")

    async def _handle_batch(self, session: str, turn: Turn) -> None:
        route = self._routes.get(session)
        if not route:
            log.warning("[nanobot] 找不到会话路由：%s", session)
            return
        channel_name, chat_id, sender_id, raw_meta = route
        channel = self.channels.get(channel_name)
        if channel is None:
            log.warning("[nanobot] 未注册通道：%s（session=%s）", channel_name, session)
            return

        inbound = InboundMessage(
            session=session,
            text="",
            images=list(turn.images),
            platform=channel_name,
            external_user_id=sender_id,
            external_chat_id=chat_id,
            event_id=turn.meta.get("event_id"),
            reply_to=turn.meta.get("reply_to"),
            quote_text=turn.meta.get("quote_text"),
            event_ids=turn.meta.get("event_ids", ()),
        )
        adapter = NanobotChannelAdapter(
            channel,
            chat_id,
            raw_meta,
            send_lock=self._send_locks.setdefault(channel_name, asyncio.Lock()),
        )
        caps = Capability(
            name=channel_name,
            max_text_chars=self._max_text_chars,
            max_parts=6,
            supports_images=True,
        )

        # 斜杠命令直通，避免命令输入与回复经由 TurnRunner._remember_confirmed 写入 chat.db。
        raw_text = "\n".join(turn.texts).strip()
        if not turn.images and not turn.file and raw_text.startswith("/"):
            ext = getattr(self.core, "extensions", None)
            if ext is not None:
                try:
                    cmd_out = await ext.dispatch_text(
                        raw_text,
                        session=session,
                        user_id=sender_id,
                        is_owner=self.core.is_owner(session),
                    )
                except Exception:  # noqa: BLE001
                    log.exception("[nanobot:%s] 斜杠命令执行失败：%s", channel_name, raw_text[:40])
                    cmd_out = "命令暂时不可用。"
                if cmd_out is not None:
                    for part in plan_delivery(cmd_out, caps=caps):
                        await adapter.send_text(session, part)
                    return

        async def _notify(message: str) -> DeliveryResult:
            return await adapter.send_text(session, message)

        async def _on_timeout(sent_any: bool) -> None:
            if not sent_any:
                await adapter.send_text(session, "刚才想得有点久，没来得及回完，可以再发一次。")

        await run_private_turn(
            turn,
            inbound,
            adapter,
            engine=self.engine,
            caps=caps,
            voice_mode="text_then_voice",
            synthesize=_noop_async,
            speak=_noop_async,
            draw=_noop_async,
            notify=_notify,
            on_timeout=_on_timeout,
        )

    async def _run_channel(self, name: str, channel: Any) -> None:
        try:
            await channel.start()
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            log.exception("[nanobot:%s] 通道运行异常退出", name)

    async def start(self) -> None:
        await self.application.start(catch_up=False)
        self._tasks.append(asyncio.create_task(self._consume_loop(), name="nanobot-consume"))
        for name, channel in self.channels.items():
            self._tasks.append(
                asyncio.create_task(self._run_channel(name, channel), name=f"nanobot-ch-{name}")
            )

    async def stop(self) -> None:
        tasks = list(self._tasks)
        self._tasks.clear()
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        for name, channel in self.channels.items():
            try:
                await channel.stop()
            except Exception:  # noqa: BLE001
                log.warning("[nanobot:%s] 通道停止失败", name, exc_info=True)
        await self.application.stop()
