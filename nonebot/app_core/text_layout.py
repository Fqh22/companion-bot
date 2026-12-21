"""[domain] Text clipping and channel message segmentation."""
SPLIT_RE = None


def clip(text: str, n: int) -> str:
    """按字数截断，并在真被截断时补省略号。

    注入 prompt 的记忆/笔记/技能都有字数上限（省 token）。截断本身没问题，
    但模型会以为自己看到了全文，可能基于残篇下判断。加个「…」它就知道没说完。
    """
    t = (text or "").strip()
    if len(t) <= n:
        return t
    return t[:n].rstrip() + "…"


def split_reply(text: str, max_len: int = 25, max_parts: int = 6) -> list[str]:
    """把回复切成气泡段：优先尊重模型主动输出的空行分段（表达节奏交还模型）。

    - 模型用空行（\\n\\n）主动拆成 2~N 条短消息时，优先按空行保留自然节奏；
    - 单段未显式分段时，再按标点与 max_len 做软切分；
    - max_parts 兜底气泡数上限，防止刷屏。
    """
    import re
    global SPLIT_RE
    raw = (text or "").strip()
    if not raw:
        return []
    # 优先尊重模型主动空行分段（表达节奏由模型掌控）
    if "\n\n" in raw:
        paras = [p.strip() for p in re.split(r"\n{2,}", raw) if p.strip()]
        if len(paras) > 1:
            if max_parts and len(paras) > max_parts:
                per = -(-len(paras) // max_parts)
                paras = ["\n".join(paras[i:i + per]) for i in range(0, len(paras), per)][:max_parts]
            return paras
    if SPLIT_RE is None:
        SPLIT_RE = re.compile(r"(?<=[。！？!?~…])")
    parts = [p for p in SPLIT_RE.split(raw) if p.strip()]
    if not parts:
        return []
    out, buf = [], ""
    for p in parts:
        buf += p
        if len(buf) >= max_len or p.endswith(("？", "?", "！", "!")):
            out.append(buf.strip())
            buf = ""
    if buf.strip():
        out.append(buf.strip())
    if max_parts and len(out) > max_parts:
        per = -(-len(out) // max_parts)          # 向上取整
        out = ["".join(out[i:i + per]) for i in range(0, len(out), per)][:max_parts]
    return out or [raw]
