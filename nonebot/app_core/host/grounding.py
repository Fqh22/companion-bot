"""[domain] 近轮原话的来源提取与图片数量标记。"""
from __future__ import annotations

import re

CAPTION_MARK = "｜图注："
_IMAGE_COUNT = re.compile(r"（附了 \d+ 张图）")
_IMAGE_MARK = re.compile(r"\[发了图片\]|" + _IMAGE_COUNT.pattern)
_REPORTED = re.compile(
    r"^(?:[>＞“「『\"]|(?:他|她|他们|别人|对方|(?:我的?)?(?:朋友|同事))(?:对我|跟我)?(?:说|问|写|[：:])|"
    r"(?:图里|截图(?:里|上)?|视频(?:里|中)?|原文|引文|转发)(?:说|写|显示|[：:])|引用|\[发来文件[：:]|"
    r"(?:刚才|之前|昨天)(?:你|他|她)说|例子[：:]|假如|如果|假设)"
)
_SENTENCES = re.compile(r"(?<=[。！？!?；;])")
_QUOTES = {"“": "”", "「": "」", "『": "』", '"': '"'}
_OWN_RESUME = re.compile(r"^(?:我这边|我自己|至于我|说回我)(?:[：:，,]|\s|$)")


def user_words(text: str) -> str:
    """兼容旧消息内联图注，提取用户自己输入的部分。"""
    return _IMAGE_MARK.sub("", (text or "").partition(CAPTION_MARK)[0]).strip().removeprefix("[语音]").strip()


def source_segments(text: str) -> list[tuple[str, bool]]:
    """按行和句保留原文。带引号的转述可跨行，无主语的引文续行从严处理。"""
    segments = []
    closing = ""
    block = False
    for line in user_words(text).splitlines():
        if not line.strip():
            block = False
            continue
        quoted_line = False
        for sentence in _SENTENCES.split(line):
            part = sentence.strip()
            if not part:
                continue
            if _OWN_RESUME.match(part) and not closing:
                block = False
                quoted_line = False
            # “你看，对方说：…” 仍是转述，逗号前的寒暄不赋予所有权。
            reported = bool(closing or block or quoted_line or _REPORTED.match(part) or
                            any(_REPORTED.match(piece.strip()) for piece in re.split(r"[，,]", part)[1:]))
            if closing:
                if closing in part:
                    closing = ""
            elif reported:
                quoted_line = True
                for mark, end in _QUOTES.items():
                    _, found, rest = part.partition(mark)
                    if found and end not in rest:
                        closing = end
                        break
                if part.endswith(("：", ":")):
                    block = True
            segments.append((part, reported))
    return segments


def direct_words(text: str) -> str:
    """状态变更和长期记忆只读取可辨认的用户原话。"""
    parts = source_segments(text)
    if not any(reported for _, reported in parts):
        return user_words(text)
    return "\n".join(part for part, reported in parts if not reported)


def add_image_count(text: str, count: int) -> str:
    if count and not _IMAGE_COUNT.search(text):
        return text + f"（附了 {count} 张图）"
    return text
