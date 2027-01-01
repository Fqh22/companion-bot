"""[infra] 运行时配置：读 /opt/nonebot/config.yaml，带默认值。"""
from __future__ import annotations

import copy
import json
import logging
import math
from pathlib import Path

from app_core import paths as _paths

import yaml

log = logging.getLogger("qqbot.config")

CONFIG_PATH = _paths.NB / "config.yaml"

DEFAULTS = {
    "admin": {
        # 管理员 QQ。仓库里是占位 "0"，部署时在云端 config.yaml 填真实号。
        # 留空或 "0" 的后果：没有可信主人身份，所有会话按普通用户处理
        # （无私有记忆、无写工具、不发主动消息）。
        "user_id": "0",
        # 多入口管理员：QQ 继续用 user_id；console/其他平台登记到这里。
        # 例如 [{"platform": "console", "user_id": "local"}]
        "identities": [],
    },
    "feishu": {
        # 飞书自建应用（长连接）通道。只做私聊，只认 owner_open_id。
        # App ID / Secret 不在这里，放 /opt/qqbot-data/keys.json 的 feishu 字段。
        "enabled": False,
        "owner_open_id": "",
        # 飞书文本消息可以很长；给个保守上限，超长由 Capability 截断。
        "max_text_chars": 4000,
    },
    "llm": {
        "protocol": "",
        "key_ref": "",
        "api": "https://api.deepseek.com/v1/chat/completions",
        # 2026-11-12 A/B：chat 在判断/澄清/承认不知道上明显更稳；编数据两者一样。
        # deepseek-chat 的单价与 flash 同级（见 PRICES），代价是首字慢约 0.5–1 秒。
        "model": "deepseek-chat",
        # 可选视觉模型：当主聊天模型为纯文本（如 glm-4.7）时，带图/视频分镜轮自动切至此模型（如 glm-4.6v）。
        "vision_model": "",
        "history_hint": True,
        "capability_like": "",
        "temperature": 1.0,
        "max_tokens": 8192,
        # 单次回复最多几轮工具调用。每多一轮就多一次完整 LLM 调用（约 +1.5s）。
        "max_tool_rounds": 6,
        # 宽松总上限（秒）：只防「永远不结束」，不是体验目标。
        # 体验由首字预算 + 无进展超时共同决定（见 runner.py 的 watchdog）。
        "reply_deadline_seconds": 90,
        # 首字预算（秒）：取证阶段最多花这么久；用户感知的是首字，不是整轮。
        "first_token_budget_seconds": 10,
        # 无进展超时（秒）：发出第一句后，这么久没有新句子就收尾，不让用户干等。
        "reply_stall_seconds": 30,
        # 思考模式：开着回复更有内容但更慢更贵，且 temperature 会失效。
        # 2026-10-31 实测后选择开启（首字 +0.8s，每次多约 100 输出 token）。
        "thinking": True,
        # 官方原生联网搜索（百炼 OpenAI 兼容接口透传 enable_search=True，免挂函数工具）
        "native_search": False,
        # 可选思考预算（百炼 thinking_budget，仅 thinking=True 且 >0 时透传；0=不限）
        "thinking_budget": 0,
        # 可选推理强度（OpenAI 兼容思考模型如 kimi-k3.2-flash 透传 reasoning_effort，如 low/high/max；留空不传）
        "reasoning_effort": "",
        # 取数并发（S2）：默认全 false = 与改造前完全一致。打开后 search 并发跑，
        # 受首字预算与总闸约束。读的是 llm.prepare_parallel（chat_turn.py），
        # 不是 chat 段——此前 yaml 写在 llm 下、代码读 chat 下，两边都以为对方有。
        "prepare_parallel": {"search": False},
    },
    "provider_routes": {
        "search": {"api": "", "key_ref": "", "model": ""},
        "search_model": {"api": "", "key_ref": ""},
        "web_fetch": {"api": "", "key_ref": ""},
        "asr": {"api": "", "key_ref": "", "model": ""},
        "tts_dashscope": {"api": "", "key_ref": "", "model": ""},
        "tts_deepseek": {"api": "", "key_ref": ""},
        "tts_zhipu": {"api": "", "key_ref": ""},
        "tts_minimax": {"api": "", "key_ref": "", "model": ""},
        "tts_breeze": {"api": "", "key_ref": ""},
        "speech_rewrite": {"api": "", "key_ref": "", "protocol": "", "model": ""},
    },
    # 微内核运行模式：仅保留 minimal（基础对话与原始历史，扩展按 enabled 显式启用）
    "kernel": {"mode": "minimal", "context_chars": 4000},
    "chat": {
        "voice_reply_mode": "voice",
        "text_settle_seconds": 2.4,
        "media_settle_seconds": 1.5,
        "media_only_settle_seconds": 4.5,
        "quote_reply": False,
    },
    "summary": {
        "capability_like": "",
        "api": "",
        "protocol": "",
        "key_ref": "",
        "model": "deepseek-chat",
        "max_tokens": 1600,
        "retry_model": "deepseek-chat",
        "thinking": False,
    },
    # 微内核扩展：enabled 填入 nonebot/extensions/<name> 的目录名或文件名即启用。
    "extensions": {"enabled": [], "config": {}, "providers": {}, "timeout_seconds": 3.0},
    "tools": {
        # 单个工具调用的超时；总预算是一轮回复里所有工具调用的上限
        "timeout_seconds": 30,
        "total_timeout_seconds": 120,
        # C 的授权门：开启后写类工具（core_mem_update / md_mem_save / web_open 等）
        # 先落待授权请求，主人 /approve <id> 批准后才执行。默认关，旧行为不变。
        "require_approval": False,
        # 开启 require_approval 时，仅此列表中的内置写工具可跳过 /approve（仍完整写入 audit.jsonl）。
        "approval_exempt": [],
    },
    "context": {
        "history_max_chars": 40000,
        "history_low_water_chars": 22000,
        "history_evidence": "on",
        "history_max_items": 200,
        "history_item_max_chars": 1500,
        "history_fold_after": 10,
        "history_min_id": 0,
        "context_layout": "clean",
        "recall_query_items": 2,
        "summary_idle_minutes": 30,
    },
    "pricing": {
        # 按 DeepSeek 官网高峰价估算（闲时 5 折）。
        # cache_in 为缓存命中输入单价。
        "hy4-flash": {"in": 0.5, "out": 2.0, "cache_in": 0.02},
        "deepseek-flash": {"in": 2.0, "out": 8.0, "cache_in": 0.04},
        "deepseek-chat": {"in": 2.0, "out": 8.0, "cache_in": 0.04},
        "deepseek-reasoner": {"in": 2.0, "out": 8.0, "cache_in": 0.04},
        "deepseek-v4-pro": {"in": 9.0, "out": 27.0, "cache_in": 0.30},
        "cache_in": 0.04,
    },
}

# Only data files from the bundled distribution. Do not execute disabled extension code.
def _compatibility_defaults():
    root = Path(__file__).resolve().parents[1] / "extensions"
    for name in ("media",):
        path = root / name / "defaults.json"
        if path.is_file():
            values = json.loads(path.read_text(encoding="utf-8"))
            if DEFAULTS.keys() & values.keys():
                raise ValueError(f"duplicate compatibility section in {name}")
            DEFAULTS.update(values)


_compatibility_defaults()


_cache: dict | None = None
# 上一次读 config.yaml 的错误（空 = 正常）。YAML 写错时**不能静默回落到默认值**：
# 那会把 admin.user_id、模型、所有阈值一起换掉，表现只是「它变笨了 / 不找我了」。
_load_error = ""
# 读到的是哪个版本的文件。进程内是缓存，改文件不重启不会生效——
# 这件事以前完全不可见，表现是「我明明改了阈值，怎么没变」。
_loaded_version: tuple[int, int] | None = None


def load_error() -> str:
    """上一次解析 config.yaml 的错误，给启动自检（/ping）用。"""
    return _load_error


def owner_session() -> str:
    """主人私聊的 session key；没有任何可信身份时返回空串。

    为什么集中在这里：日记 / 原文归档 / 周报指标 / 主动消息都要判断
    「这条消息是不是他的」。这个判断只能有一个来源——各模块自己 parse
    admin.user_id，迟早有一处漏掉，表现是陌生人的话混进他的日记。

    解析顺序：admin.user_id（QQ / 共用会话）→ feishu.owner_open_id
    （只配飞书时用平台会话）。两条都没配才返回空。
    """
    cfg = load()
    admin = str((cfg.get("admin") or {}).get("user_id") or "").strip()
    if admin and admin != "0":
        return f"private:{admin}"
    fe = cfg.get("feishu") or {}
    owner = str(fe.get("owner_open_id") or "").strip()
    if fe.get("enabled") and owner:
        return f"feishu:{owner}"
    return ""


def _file_version() -> tuple[int, int] | None:
    try:
        st = CONFIG_PATH.stat()
        return st.st_mtime_ns, st.st_size
    except FileNotFoundError:
        return None


def stale() -> bool:
    """报告改动、回滚或文件丢失；不热切换正在使用的身份和模型。"""
    if _cache is None:
        load()
    try:
        return _file_version() != _loaded_version
    except OSError:
        return True


class ConfigError(ValueError):
    """只能包含已知字段名和校验要求，不携带配置值。"""


def _validate_shape(data: dict, defaults: dict, prefix: str = "") -> None:
    if not isinstance(data, dict):
        raise ConfigError(f"{prefix or 'config.yaml 根节点'} 应为键值表")
    for name, original in defaults.items():
        if name not in data:
            continue
        field = f"{prefix}.{name}" if prefix else name
        value = data[name]
        if isinstance(original, dict):
            _validate_shape(value, original, field)
        elif isinstance(original, list) and not isinstance(value, list):
            raise ConfigError(f"{field} 应为列表")
        elif isinstance(original, bool):
            if not isinstance(value, bool):
                raise ConfigError(f"{field} 应为 true 或 false（不要加引号）")
        elif type(original) in (int, float):
            try:
                number = float(value)
                if isinstance(value, bool) or not math.isfinite(number) or number < 0:
                    raise ValueError
                if type(original) is int:
                    if not number.is_integer():
                        raise ValueError
                    int(value)
            except (TypeError, ValueError, OverflowError):
                raise ConfigError(f"{field} 的数字格式或范围无效") from None
        elif isinstance(original, str) and isinstance(value, (list, dict)):
            raise ConfigError(f"{field} 应为文本")


def parse_config(text: str) -> dict:
    """加载并检查配置结构；YAML 的原始异常可能包含整行密钥，禁止转发。"""
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        pos = getattr(exc, "problem_mark", None)
        where = f"（第 {pos.line + 1} 行，第 {pos.column + 1} 列）" if pos else ""
        raise ConfigError(f"YAML 格式错误{where}") from None
    if data is None:
        data = {}
    _validate_shape(data, DEFAULTS)
    cfg = _merge(DEFAULTS, data)
    for section, name in (("llm", "reply_deadline_seconds"), ("llm", "max_tokens"),
                          ("tools", "timeout_seconds"), ("tools", "total_timeout_seconds"),
                          ("context", "history_max_chars"), ("context", "history_max_items")):
        if float(cfg[section][name]) <= 0:
            raise ConfigError(f"{section}.{name} 必须大于 0")
    if not all(isinstance(item, dict) for item in cfg["admin"]["identities"]):
        raise ConfigError("admin.identities 的每项应包含 platform 和 user_id")
    return cfg


def _merge(base: dict, over: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in (over or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = v
    return out


def load(force: bool = False) -> dict:
    global _cache, _load_error, _loaded_version
    if _cache is not None and not force:
        return _cache
    _load_error = ""
    _loaded_version = None
    try:
        _loaded_version = _file_version()
        _cache = (parse_config(CONFIG_PATH.read_text(encoding="utf-8-sig"))
                  if _loaded_version else copy.deepcopy(DEFAULTS))
    except Exception as exc:
        _load_error = str(exc) if isinstance(exc, ConfigError) else type(exc).__name__
        log.error("[config] %s 解析失败，使用访客默认值：%s", CONFIG_PATH, _load_error)
        _cache = copy.deepcopy(DEFAULTS)
    return _cache
