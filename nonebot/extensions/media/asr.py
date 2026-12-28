"""[infra] 语音转写：支持 OpenAI 兼容 /audio/transcriptions（如硅基流动 SenseVoiceSmall）、百炼 multimodal-generation 与 DeepSeek /v1/tools/asr。"""
from __future__ import annotations

import base64
from pathlib import Path

from app_core.infra import audio, http_client
from app_core.infra.provider_routes import service_route

MAX_SECONDS = 30.0
MAX_BYTES = 25 * 1024 * 1024

duration = audio.duration_sec
to_wav = audio.to_wav


def _extract_dashscope_text(data: dict) -> str:
    sentence = data.get("sentence") or (data.get("output") or {}).get("sentence") or {}
    text = str(sentence.get("text") or "").strip()
    if text:
        return text
    choices = (data.get("output") or {}).get("choices") or []
    if choices:
        content = ((choices[0] or {}).get("message") or {}).get("content")
        if isinstance(content, list):
            text = "".join(
                str(part.get("text") or "") for part in content if isinstance(part, dict)
            ).strip()
        elif isinstance(content, str):
            text = content.strip()
        if text:
            return text
    return str(data.get("text") or "").strip()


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

        if "/audio/transcriptions" in route.api:
            r = await http_client.request(
                "POST", route.api, headers=route.headers(),
                data=({"model": route.model} if route.model else None),
                files_fn=_files, timeout=30.0, retries=2, backoff=1.5,
            )
            data = r.json()
            return {"text": str((data or {}).get("text") or "").strip(), "error": ""}

        if "multimodal-generation" in route.api or route.model:
            data_uri = "data:audio/wav;base64," + base64.b64encode(wav.read_bytes()).decode("ascii")
            r = await http_client.request(
                "POST", route.api,
                headers=route.headers({"Content-Type": "application/json"}),
                json={
                    "model": route.model or "qwen-audio-3.0-asr-flash",
                    "input": {
                        "messages": [
                            {
                                "role": "user",
                                "content": [
                                    {"type": "input_audio", "input_audio": {"data": data_uri}}
                                ],
                            }
                        ]
                    },
                    "parameters": {"format": "wav", "sample_rate": 16000},
                },
                timeout=30.0, retries=2, backoff=1.5,
            )
            return {"text": _extract_dashscope_text(r.json() or {}), "error": ""}

        r = await http_client.request(
            "POST", route.api, headers=route.headers(),
            files_fn=_files, timeout=30.0, retries=2, backoff=1.5,
        )
        data = r.json()
        return {"text": str((data or {}).get("text") or "").strip(), "error": ""}
    except Exception as e:  # noqa: BLE001
        return {"text": "", "error": f"{type(e).__name__}: {e}"}
