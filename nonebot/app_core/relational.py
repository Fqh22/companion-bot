"""[domain] 把对话间隔、未完话题和气氛写成一行背景。"""
from __future__ import annotations


def gap_label(hours: float) -> str:
    """多久没说话 → 人话。只粗略分档，不精确到分钟（模型也用不上）。"""
    if hours < 1:
        return "一会儿"
    if hours < 3:
        return "一两个小时"
    if hours < 12:
        return f"{int(hours)} 小时"
    if hours < 24:
        return "大半天"
    return f"{int(hours / 24)} 天"


def describe(mood: dict | None, gap_hours: float, open_threads: int = 0,
             thread_hint: str = "") -> str:
    """返回这一轮的「相处状态」。空串 = 没什么可说的。

    判断顺序就是重要程度：他留的话头 > 气氛 > 是不是还在聊 > 隔了多久。
    """
    m = mood or {}
    v = float(m.get("valence", 0.0))
    base = float(m.get("valence_base", 0.0))
    low = (v - base) < -0.25

    # 1) 还在聊：优先级最高。他正说着话，这时候去讲「我心情如何」就是插嘴
    if gap_hours < 1:
        return "[现在的相处] 刚才还在聊。"

    # 2) 留下待续背景，当前消息决定要不要接这个话题。
    if open_threads:
        topic = f"「{thread_hint}」" if thread_hint else "上次的话题"
        return f"[现在的相处] 上次聊天在{gap_label(gap_hours)}前，{topic}还有后续。"

    # 3) 气氛：说「这几轮沉」而不是「我心情差」
    if low:
        return "[现在的相处] 前几轮气氛可能偏沉。"

    # 4) 隔了很久
    if gap_hours >= 12:
        return f"[现在的相处] 上次聊天在{gap_label(gap_hours)}前。"

    return ""


# 外人版人格里写着「每日 24:00 到次日 8:00 不回复」。这条只对别人生效，
# 主人半夜找它不该被晾着。
QUIET_START, QUIET_END = 0, 8


def is_quiet_hour(hour: int) -> bool:
    """该不该对「别人」保持安静。"""
    return QUIET_START <= hour < QUIET_END
