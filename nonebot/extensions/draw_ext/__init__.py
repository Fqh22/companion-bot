"""外置扩展：draw_ext（按需生图工具 draw_image，复用百炼多模态生图端点）。

默认模型 qwen-image-3.0-pro，仅同源百炼接口自动复用主聊天 key_ref。
启用方式：在 config.yaml 的 extensions.enabled 中加入 "draw_ext"。
"""
from __future__ import annotations

import os
import re
import time
import uuid
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from app_core.host.tool_policy import ToolResult
from app_core.infra.public_http import download_media
from app_core.infra.provider_routes import https_origin

_SIZE_RE = re.compile(r"^\d{3,4}\*\d{3,4}$")
_MAX_IMAGE_BYTES = 15 * 1024 * 1024
_DEFAULT_API = "https://dashscope.aliyuncs.com/api/v1/services/aigc/multimodal-generation/generation"
_GEN_PATH = "/api/v1/services/aigc/multimodal-generation/generation"


def _is_aliyuncs_host(host: str) -> bool:
    h = (host or "").strip().lower()
    return h == "aliyuncs.com" or h.endswith(".aliyuncs.com")


def _resolve_settings(ctx_cfg: dict, full_cfg: dict) -> dict:
    llm_cfg = full_cfg.get("llm") or {}
    model = str(ctx_cfg.get("model") or "qwen-image-3.0-pro").strip()
    size = str(ctx_cfg.get("size") or "1024*1024").strip()
    if not _SIZE_RE.fullmatch(size):
        size = "1024*1024"
    keep_files = max(1, int(ctx_cfg.get("keep_files", 40) or 40))
    llm_api = str(llm_cfg.get("api") or "").strip()
    try:
        chat_origin = https_origin(llm_api)
    except ValueError:
        chat_origin = None
    same_bailian = chat_origin is not None and _is_aliyuncs_host(chat_origin[0])
    api = str(ctx_cfg.get("api") or "").strip()
    if not api:
        api = f"https://{urlsplit(llm_api).netloc}{_GEN_PATH}" if same_bailian else _DEFAULT_API
    origin = https_origin(api)
    key_ref = str(ctx_cfg.get("key_ref") or "").strip()
    if not key_ref and same_bailian and origin == chat_origin:
        key_ref = str(llm_cfg.get("key_ref") or "").strip()
    return {
        "model": model,
        "size": size,
        "keep_files": keep_files,
        "key_ref": key_ref,
        "api": api,
    }


def _prune_old(out_dir: Path, keep_files: int) -> None:
    files = sorted(
        (p for p in out_dir.iterdir()
         if re.fullmatch(r"draw-\d+-[0-9a-f]{6}\.(?:png|jpg|webp)", p.name) and p.is_file()),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    for stale in files[keep_files:]:
        try:
            stale.unlink(missing_ok=True)
        except OSError:
            pass


def _ext_from_content_type(ct: str) -> str:
    low = (ct or "").lower()
    if "jpeg" in low or "jpg" in low:
        return ".jpg"
    if "webp" in low:
        return ".webp"
    return ".png"


def setup(ctx) -> None:
    out_dir = ctx.data_dir / "out"

    async def _draw_tool(core, args: dict, images: list[str]) -> str:
        from app_core import config as _config
        from app_core.kernel import keys

        prompt = str((args or {}).get("prompt") or "").strip()[:800]
        if not prompt:
            return ToolResult("请先说清想画什么画面。", status="failed")
        full_cfg = getattr(core, "cfg", None) or _config.load()
        try:
            settings = _resolve_settings(ctx.config, full_cfg)
        except (ValueError, TypeError):
            return ToolResult("生图配置无效，请检查 HTTPS 地址和保留数量，未执行。", status="failed")
        api = settings["api"]
        req_size = str((args or {}).get("size") or "").strip()
        size = req_size if _SIZE_RE.fullmatch(req_size) else settings["size"]
        key = keys.get(settings["key_ref"]) if settings["key_ref"] else ""
        if not key:
            return ToolResult("未配置生图 API 密钥，暂时画不了。", status="failed")

        t0 = time.perf_counter()
        submitted = False
        try:
            async with httpx.AsyncClient(timeout=55.0) as client:
                resp = await client.post(
                    api,
                    headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
                    json={
                        "model": settings["model"],
                        "input": {"messages": [{"role": "user", "content": [{"text": prompt}]}]},
                        "parameters": {"size": size},
                    },
                )
                resp.raise_for_status()
                submitted = True
                data = resp.json() or {}
                choices = (data.get("output") or {}).get("choices") or []
                content = ((choices[0].get("message") or {}).get("content") or []) if choices else []
                img_url = next((c.get("image") for c in content if isinstance(c, dict) and c.get("image")), "")
                if not img_url or urlsplit(str(img_url)).scheme.lower() != "https":
                    return ToolResult("生图接口未返回有效图片地址，请先核实生成记录。", status="unknown")
                img_bytes, mime = await download_media(str(img_url), limit=_MAX_IMAGE_BYTES)
                if not img_bytes or mime.lower().startswith(("text/", "application/json")):
                    return ToolResult("图片未能下载，请先核实生成记录。", status="unknown")
                ext = _ext_from_content_type(mime)
        except httpx.TransportError as exc:
            # 生成服务可能已经计费，不把未知结果当成失败鼓励用户重试。
            raise TimeoutError("生成或下载结果不明") from exc
        except httpx.HTTPStatusError as exc:
            ctx.logger.warning("[draw_ext] HTTP %s", exc.response.status_code)
            code = exc.response.status_code
            if submitted or code >= 500 or code == 408:
                return ToolResult(f"生图或下载结果不明（HTTP {code}），请先核实生成记录。", status="unknown")
            return ToolResult(f"画图接口报错（HTTP {code}）。", status="failed")
        except Exception as exc:  # noqa: BLE001
            ctx.logger.warning("[draw_ext] 生成失败：%s", type(exc).__name__)
            return ToolResult("生图结果不明，请先核实生成记录。", status="unknown")

        out_dir.mkdir(parents=True, exist_ok=True)
        out_path = out_dir / f"draw-{int(time.time())}-{uuid.uuid4().hex[:6]}{ext}"
        tmp_path = out_path.with_name(out_path.name + ".tmp")
        try:
            tmp_path.write_bytes(img_bytes)
            os.replace(tmp_path, out_path)
        finally:
            tmp_path.unlink(missing_ok=True)
        try:
            _prune_old(out_dir, settings["keep_files"])
        except OSError as exc:
            ctx.logger.warning("[draw_ext] 清理旧图失败：%s", type(exc).__name__)
        images.append(str(out_path))
        ms = int((time.perf_counter() - t0) * 1000)
        ctx.logger.info("[draw_ext] 已生成 %s (%d KB, %dms)", settings["model"], len(img_bytes) // 1024, ms)
        return "已画好并排入本轮发送，无需再发图片链接或重复调用。"

    ctx.add_tool(
        "draw_image",
        "画一张图并随本轮发给他。只在对方明确要求画图、插画、漫画、海报或配图时调用，每轮最多一张。",
        {
            "type": "object",
            "properties": {
                "prompt": {"type": "string", "description": "详细的画面描述（主体、风格、构图、氛围、文字内容等）"},
                "size": {"type": "string", "description": "可选尺寸，如 1024*1024 / 1280*720 / 720*1280"},
            },
            "required": ["prompt"],
        },
        _draw_tool,
        read_only=False,
        public=False,
        irreversible=True,
        timeout=65.0,
        per_turn_cap=1,
    )
