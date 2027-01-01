"""只读检查运行配置。不会创建数据库、启动插件、调用模型或发消息。"""
from __future__ import annotations

import argparse
import importlib.util
import json
import logging
import os
import re
import shutil
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

BASE = Path(__file__).resolve().parents[1]
CODE = BASE / "nonebot" if (BASE / "nonebot" / "app_core").is_dir() else BASE
DEFAULT_ROOT = BASE if CODE != BASE else Path("/opt")


def inspect_runtime(*, cloud=False):
    from app_core import config, paths
    from app_core.infra.llm import default_gateway
    from app_core.infra.provider_routes import service_route
    from app_core.kernel import keys

    errors, warnings = [], []
    if not config.CONFIG_PATH.is_file():
        return ["缺 config.yaml，请检查 QQBOT_ROOT 或先执行终端 --init"], warnings
    try:
        cfg = config.parse_config(config.CONFIG_PATH.read_text("utf-8-sig"))
    except config.ConfigError as exc:
        return [str(exc)], warnings
    if cfg["kernel"]["mode"] != "minimal":
        errors.append("内核模式应为 minimal")
    enabled = cfg["extensions"]["enabled"]
    try:
        gateway = default_gateway(cfg, paths.CHAT_DB)
        if issue := gateway.credential_issue():
            errors.append(issue)
        uses_summary = any(name in enabled for name in ("md_memory", "heartbeat_ext")) or (
            "core_memory" in enabled and cfg["extensions"]["config"].get("core_memory", {}).get("auto_correction", True))
        if uses_summary and gateway.summary_route and not keys.get(gateway.summary_route.key_ref):
            warnings.append("总结模型未配置可用凭证，记忆整理或主动提醒可能失败")
    except (ValueError, TypeError, AttributeError):
        errors.append("主模型、总结模型或服务路由配置异常，请核对协议、HTTPS 地址和凭证引用")
    if not str(cfg["llm"]["model"]).strip():
        errors.append("缺主模型名称")
    admin, feishu = cfg["admin"], cfg["feishu"]
    has_qq = str(admin["user_id"] or "").strip() not in ("", "0")
    other = any(str(x.get("platform") or "").strip() and str(x.get("user_id") or "").strip()
                for x in admin["identities"])
    if not (has_qq or other or (feishu["enabled"] and feishu["owner_open_id"])):
        warnings.append("未配置主人身份，只能按访客对话")
    if feishu["enabled"]:
        fe = keys.section("feishu")
        if not feishu["owner_open_id"] or not (fe.get("app_id") and fe.get("app_secret")):
            errors.append("飞书已启用，需配置主人身份和应用凭证")
        if not importlib.util.find_spec("lark_oapi"):
            errors.append("未安装飞书依赖 lark-oapi")
    try:
        persona = json.loads((paths.DATA / "persona.json").read_text("utf-8-sig"))
        if not isinstance(persona, dict) or not isinstance(persona.get("system_prompt"), str) or not persona["system_prompt"].strip():
            raise ValueError
    except (ValueError, OSError):
        errors.append("data/persona.json 不可读或 system_prompt 为空")
    for name in enabled:
        if (not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_]+", name)
                or not ((CODE / "extensions" / name / "__init__.py").is_file()
                        or (CODE / "extensions" / f"{name}.py").is_file())):
            errors.append("已启用的扩展缺少入口或名称无效")
        elif not isinstance(cfg["extensions"]["config"].get(name, {}), dict):
            errors.append("扩展参数应为键值表")
    if "media" in enabled:
        routes = cfg.get("provider_routes") or {}
        tts_provider = str(cfg["tts"]["provider"]).strip().lower()
        for key in ("asr", "tts_" + tts_provider):
            try:
                if not keys.get(service_route(key, routes).key_ref):
                    warnings.append("一项语音服务缺少凭证，语音可能回退到文字")
            except (KeyError, ValueError):
                errors.append("语音服务路由不可用")
        if tts_provider == "breeze" and not str(cfg["tts"].get("breeze_voice") or "").strip():
            warnings.append("语音提供方为 breeze 但未配置 breeze_voice，语音可能回退到文字")
        elif tts_provider == "minimax" and not str(cfg["tts"].get("minimax_voice") or "").strip():
            warnings.append("语音提供方为 minimax 但未配置 minimax_voice，语音可能回退到文字")
        if any(not shutil.which(binary) for binary in ("ffmpeg", "ffprobe")):
            warnings.append("未找到 FFmpeg 或 ffprobe，部分语音无法转换")
        if has_qq and importlib.util.find_spec("pilk") is None:
            warnings.append("未安装 pilk，QQ 的 SILK 语音可能无法转换")
    if not os.access(paths.DATA, os.W_OK):
        errors.append("数据目录不可写")
    if paths.CHAT_DB.exists():
        if not os.access(paths.CHAT_DB, os.W_OK):
            errors.append("聊天数据库不可写")
        try:
            with closing(sqlite3.connect(paths.CHAT_DB.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)) as db:
                if db.execute("PRAGMA quick_check(1)").fetchone()[0] != "ok":
                    errors.append("聊天数据库完整性检查失败")
                db.execute("SELECT id, session, role, content, ts FROM messages LIMIT 0")
        except sqlite3.Error:
            errors.append("聊天数据库或消息表无法读取")
    elif cloud:
        errors.append("现有部署缺少聊天库，拒绝以空会话接管")
    if cloud and has_qq and not (paths.NB / ".env").is_file():
        warnings.append("未找到 .env，请核对 OneBot 的服务环境变量")
    return errors, warnings


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(os.environ.get("QQBOT_ROOT") or DEFAULT_ROOT))
    parser.add_argument("--cloud", action="store_true", help="检查现有云端接管条件，要求聊天库已存在")
    args = parser.parse_args()
    os.environ["QQBOT_ROOT"] = str(args.root.resolve())
    sys.path.insert(0, str(CODE))
    logging.disable(logging.CRITICAL)
    try:
        errors, warnings = inspect_runtime(cloud=args.cloud)
    except Exception as exc:
        errors, warnings = [f"加载运行配置失败（{type(exc).__name__}）"], []
    for message in warnings:
        print("WARN", message)
    for message in errors:
        print("FAIL", message)
    print(f"运行配置检查{'未通过' if errors else '通过'}，{len(errors)} 项错误，{len(warnings)} 项提醒。未联网。")
    return int(bool(errors))


if __name__ == "__main__":
    sys.exit(main())
