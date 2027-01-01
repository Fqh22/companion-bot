"""[infra] Resolve service endpoints, protocol options and credential references."""
from __future__ import annotations

from dataclasses import dataclass
from urllib.parse import urlsplit

from app_core.kernel import keys

DEEPSEEK_CHAT = "https://api.deepseek.com/v1/chat/completions"


@dataclass(frozen=True)
class ModelRoute:
    api: str
    protocol: str = "deepseek"
    key_ref: str = "deepseek"

    def history_hint(self, model: str) -> str:
        """可撤销的中文话题边界提示，限当前已测试的 TokenHub 模型。"""
        if model == "hy4-flash" and provider_host(self.api, "tokenhub.tencentmaas.com"):
            return ("以用户最后一句为中心。先判断它本身能不能独立接话。能，就当作没看过历史来接，"
                    "尤其不要在结尾顺带补一句旧事。只有对方明确问起或缺少指代时才取用必要的背景。")
        return ""

    def request_fields(self, messages: list[dict], *, thinking: bool, stream: bool = False,
                       model: str = "", native_search: bool = False, thinking_budget: int = 0,
                       reasoning_effort: str = "") -> dict:
        if self.protocol == "deepseek":
            think = True if "reasoner" in (model or "") else thinking
            fields = {"messages": messages, "thinking": {"type": "enabled" if think else "disabled"}}
            if stream:
                fields["stream_options"] = {"include_usage": True}
            return fields
        keep_tool_reasoning = (
            provider_host(self.api, "moonshot.cn")
            or provider_host(self.api, "tokenhub.tencentmaas.com")
        )
        fields = {
            "messages": [
                dict(message) if (keep_tool_reasoning and message.get("tool_calls"))
                else {k: v for k, v in message.items() if k != "reasoning_content"}
                for message in messages
            ]
        }
        # Hy4 默认思考。只为明确支持这个协议的模型发送关闭参数。
        if (not thinking and model in {"hy4-flash", "hy4"}
                and provider_host(self.api, "tokenhub.tencentmaas.com")):
            fields["thinking"] = {"type": "disabled"}
        if provider_host(self.api, "aliyuncs.com"):
            # 百炼 GLM-5.4 不支持禁用思考。用最低强度兼容轻量请求，保留聊天默认档。
            glm54 = model.lower() in {"glm-5.4", "zhipu/glm-5.4"}
            if not thinking:
                if glm54:
                    fields["reasoning_effort"] = "low"
                else:
                    fields["enable_thinking"] = False
            if native_search:
                fields["enable_search"] = True
            if thinking and not glm54 and int(thinking_budget or 0) > 0:
                fields["thinking_budget"] = int(thinking_budget)
        effort = str(reasoning_effort or "").strip().lower()
        if thinking and effort:
            fields["reasoning_effort"] = effort
        if stream:
            fields["stream_options"] = {"include_usage": True}
        return fields


def provider_host(api: str, domain: str) -> bool:
    host = urlsplit(api).hostname or ""
    return host == domain or host.endswith("." + domain)


def https_origin(api: str) -> tuple[str, int]:
    """校验发送认证头的目标，比较时必须同时匹配主机和端口。"""
    try:
        url = urlsplit(api)
        if (url.scheme == "https" and url.hostname and url.username is None and not url.fragment
                and url.port != 0 and "\\" not in api and all(ord(c) > 32 and ord(c) != 127 for c in api)):
            return url.hostname, url.port or 443
    except (ValueError, TypeError):
        pass
    raise ValueError("供应商地址须为有效 HTTPS，且不能含用户信息、空白或片段")


def _credential_ref(api: str, default_api: str, value: str, default_key: str) -> str:
    same_origin = https_origin(api) == https_origin(default_api)
    if not same_origin and (not value or value == default_key):
        raise ValueError("替代服务地址须配置单独的 key_ref")
    return value or default_key


def model_route(options: dict) -> ModelRoute:
    protocol = str(options.get("protocol") or "deepseek").strip()
    if protocol not in {"deepseek", "openai_compatible"}:
        raise ValueError("未知的模型接口协议")
    api = str(options.get("api") or DEEPSEEK_CHAT).strip()
    ref = str(options.get("key_ref") or "").strip()
    if protocol == "openai_compatible" and (not options.get("api") or not ref or ref == "deepseek"):
        raise ValueError("OpenAI 兼容协议须配置 API 地址和独立 key_ref")
    return ModelRoute(api, protocol, _credential_ref(api, DEEPSEEK_CHAT, ref, "deepseek"))


def chat_routes(llm: dict, summary: dict) -> tuple[ModelRoute, ModelRoute | None]:
    # 旧配置里 summary 随 llm.api 走。选择新路由时，未另行配置的总结留在原服务。
    legacy = not (llm.get("protocol") or llm.get("key_ref"))
    if legacy:
        # 保留旧配置的共享总结路由，但绝不把默认凭证静默交给其他主机。
        api = str(llm.get("api") or DEEPSEEK_CHAT).strip()
        try:
            same_origin = https_origin(api) == https_origin(DEEPSEEK_CHAT)
        except ValueError:
            same_origin = False
        chat = ModelRoute(api, key_ref="deepseek" if same_origin else "")
    else:
        chat = model_route(llm)
    if any(summary.get(key) for key in ("api", "protocol", "key_ref")):
        return chat, model_route(summary)
    return chat, None if legacy else ModelRoute(DEEPSEEK_CHAT)


@dataclass(frozen=True)
class ServiceRoute:
    api: str
    key_ref: str
    auth: str = "bearer"
    model: str = ""

    def key(self) -> str:
        return keys.get(self.key_ref)

    def headers(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        out: dict[str, str] = {}
        key = self.key()
        if key:
            if self.auth == "xi-api-key":
                out["xi-api-key"] = key
            elif self.auth != "none":
                out["Authorization"] = f"Bearer {key}"
        if extra:
            out.update(extra)
        return out


_SERVICE_DEFAULTS = {
    "search": ("https://api.deepseek.com/v1/tools/search", "deepseek", "bearer"),
    "search_model": ("https://api.deepseek.com/v1/chat/completions", "deepseek", "bearer"),
    "web_fetch": ("https://api.keenable.ai/v1/fetch", "keenable", "bearer"),
    "asr": ("https://api.deepseek.com/v1/tools/asr", "deepseek", "bearer"),
    "tts_dashscope": ("https://token-plan.cn-beijing.maas.aliyuncs.com/api/v1/services/audio/tts/SpeechSynthesizer", "env:DASHSCOPE_API_KEY", "bearer"),
    "tts_deepseek": ("https://api.deepseek.com/v1/tools/tts", "deepseek", "bearer"),
    "tts_zhipu": ("https://open.bigmodel.cn/api/paas/v4/audio/speech", "zhipu", "bearer"),
    "tts_minimax": ("https://tokenhub.tencentmaas.com/v1/wand/minimax-tts/sync_tts", "tokenhub", "bearer"),
    "tts_breeze": ("https://api.breeze.blue/v1/text-to-speech", "breeze", "xi-api-key"),
}


def service_route(name: str, routes: dict | None = None) -> ServiceRoute:
    if routes is None:
        from app_core import config
        routes = config.load().get("provider_routes") or {}
    default_api, default_key, auth = _SERVICE_DEFAULTS[name]
    options = routes.get(name) or {}
    api = str(options.get("api") or default_api).strip()
    ref = str(options.get("key_ref") or "").strip()
    model = str(options.get("model") or "").strip()
    return ServiceRoute(api, _credential_ref(api, default_api, ref, default_key), auth, model)


def validate_services(routes: dict) -> None:
    for name in routes:
        try:
            if name == "speech_rewrite":
                model_route(routes[name] or {})
            elif name in _SERVICE_DEFAULTS:
                service_route(name, routes)
            else:
                raise ValueError("未知服务名称")
        except (AttributeError, ValueError) as exc:
            raise ValueError(f"provider_routes.{name}: {exc}") from exc
