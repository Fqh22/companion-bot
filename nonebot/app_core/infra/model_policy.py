"""[infra] 任务参数和可撤销提示。协议字段由路由提供，不读取凭证。"""


def history_hint(model: str, *, tokenhub: bool) -> str:
    if tokenhub and model == "hy4-flash":
        return ("以用户最后一句为中心。先判断它本身能不能独立接话。能，就当作没看过历史来接，"
                "尤其不要在结尾顺带补一句旧事。只有对方明确问起或缺少指代时才取用必要的背景。")
    return ""


def build_payload(client, messages, tools=None, *, route=None, model=None, thinking=None,
                  max_tokens=None, temperature=None, response_format=None, purpose="chat",
                  stream=False):
    """普通、流式、摘要和离线预览共享。只读配置，不取凭证，不修改历史。"""
    active = route or client.route
    name = model or client.model
    chat = purpose == "chat"
    fields = active.request_fields(
        messages, model=name, stream=stream,
        thinking=client.thinking if thinking is None else bool(thinking),
        native_search=chat and client.native_search and not any(m.get("role") == "tool" for m in messages),
        thinking_budget=client.thinking_budget if chat else 0,
        reasoning_effort=client.reasoning_effort if chat else "")
    payload = {"model": name, "temperature": client.temperature if temperature is None else temperature,
               "max_tokens": max_tokens or client.max_tokens, **fields}
    if stream:
        payload["stream"] = True
    if tools:
        payload["tools"] = tools
    if response_format:
        payload["response_format"] = response_format
    return payload
