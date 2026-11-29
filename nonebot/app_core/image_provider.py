"""[infra] 画图：统一走 provider_routes.service_route("image_gen") + http_client。"""
from __future__ import annotations

import os
import tempfile
import time
from pathlib import Path

from app_core import config, http_client
from app_core.provider_routes import service_route

IMAGE_API = "https://open.bigmodel.cn/api/paas/v4/images/generations"
MODEL = "cogview-4"           # 无水印（3-flash 是免费档但图上有水印）
SIZE = "1024x1024"
_model = ""                     # 测试可替换


async def generate(prompt: str, size: str = SIZE, timeout: float = 90.0) -> Path | None:
    """按一句描述画一张图，返回本地临时文件路径；失败返回 None。"""
    p = (prompt or "").strip()[:800]
    if not p:
        return None
    route = service_route("image_gen")
    if not route.key():
        return None
    model = _model or str((config.load().get("image") or {}).get("gen_model") or MODEL)
    try:
        r = await http_client.request(
            "POST", route.api,
            headers=route.headers(),
            json={"model": model, "prompt": p, "size": size},
            timeout=timeout, retries=1,
        )
        url = ((r.json().get("data") or [{}])[0] or {}).get("url") or ""
        if not url:
            return None
        img = await http_client.request("GET", url, timeout=timeout, retries=1)
        if not img.content:
            return None
    except Exception:  # noqa: BLE001
        return None
    # mkstemp 的 fd 必须显式接管：直接丢掉，Windows 上文件会被本进程锁住、
    # Linux 上每画一张泄漏一个 fd（长跑最终 EMFILE，日志和库都打不开）。
    fd, name = tempfile.mkstemp(prefix="draw-", suffix=".png")
    out = Path(name)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(img.content)
    except Exception:  # noqa: BLE001
        return None
    return out


def _cleanup(path: Path, ttl: float = 3600.0) -> None:
    """删掉一小时前的图：临时目录不该无限攒。"""
    try:
        now = time.time()
        for q in Path(path).parent.glob("draw-*.png"):
            try:
                if now - q.stat().st_mtime > ttl:
                    q.unlink(missing_ok=True)
            except OSError:
                continue      # 单个文件删不掉，不该中止整轮清理
    except Exception:  # noqa: BLE001
        pass
