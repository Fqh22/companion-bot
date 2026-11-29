"""[infra] 语音转写：DeepSeek /v1/tools/asr（统一走 service_route + http_client）。"""
from __future__ import annotations

from pathlib import Path

from app_core import audio, http_client
from app_core.provider_routes import service_route

MAX_SECONDS = 30.0
MAX_BYTES = 25 * 1024 * 1024

duration = audio.duration_sec
to_wav = audio.to_wav


async def transcribe(wav: Path) -> dict:
    """返回 {text, error}。text 为空时 error 说明原因，调用方据此兜底。"""
    route = service_route("asr")
    if not route.key():
        return {"text": "", "error": "语音转写凭证未配置"}
    sec = duration(wav)
    if sec and sec > MAX_SECONDS + 0.5:
        return {"text": "", "error": f"太长（{sec:.0f}s > {MAX_SECONDS:.0f}s）"}
    try:
        if wav.stat().st_size > MAX_BYTES:
            return {"text": "", "error": "文件太大"}

        def _files():
            fh = wav.open("rb")
            return {"file": (wav.name, fh, "audio/wav")}, [fh]

        r = await http_client.request(
            "POST", route.api, headers=route.headers(),
            files_fn=_files, timeout=30.0, retries=2, backoff=1.5,
        )
        data = r.json()
        return {"text": str((data or {}).get("text") or "").strip(), "error": ""}
    except Exception as e:  # noqa: BLE001
        return {"text": "", "error": f"{type(e).__name__}: {e}"}
