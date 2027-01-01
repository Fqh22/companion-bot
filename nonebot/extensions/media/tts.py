"""[infra] 语音合成：provider 可切换（百炼 dashscope / Breeze / TokenHub MiniMax / 智谱 cogtts / DeepSeek），失败自动回退。

链路：text --(provider)--> PCM 24k mono
      --(pilk.encode)--> silk（#!SILK_V，QQ 能直接发）
飞书通道再 silk→opus 发语音气泡。
"""
from __future__ import annotations

import base64
import os
import subprocess
import tempfile
import time
from pathlib import Path

from app_core.infra import audio, http_client
from app_core.infra.public_http import download_media
from app_core import config
from app_core import paths as _paths
from app_core.infra.provider_routes import model_route, service_route
from app_core.kernel import keys

audio_duration_ms = audio.duration_ms
silk_to_opus = audio.silk_to_opus

# ---- provider ------------------------------------------------------------
DASHSCOPE_MODEL = "qwen-audio-3.0-tts-plus"
DASHSCOPE_VOICE = "longanlingxin"
ZHIPU_MODEL = "cogtts"
ZHIPU_VOICES = ("tongtong", "female", "xiaochen", "chuichui", "male",
                "jam", "kazi", "douji", "luodo")
DEEPSEEK_VOICES = ("stella", "tide")
# BreezBlue / Breeze TTS 2：支持音色设计、用自然语言"导演"语气；
# 直接请求 pcm_24000，省掉解码，和其它 provider 的 PCM 链路一致。
BREEZE_MODEL = "breeze-tts-2"
# 腾讯 TokenHub MiniMax Speech 2.8：支持复刻/设计专属 voice_id。
MINIMAX_MODEL = "minimax-speech-2.8-turbo"
MINIMAX_VOICE = ""
MINIMAX_SPEED = 1.0
MINIMAX_EMOTION = ""
PCM_RATE = 24000          # 各家统一 24k mono 16bit，pilk.encode 不用改
MAX_CHARS = 300           # 一条语音别太长（约 30 秒）

# ---- 口语化改写 ----------------------------------------------------------
REWRITE_MODEL = "deepseek-flash"
REWRITE_SYSTEM = (
    "把这句话改写成适合念出来的口语：保留意思和情绪，不要书面词，"
    "可以加语气词；只输出改写后的一句话，不要解释。")

_TTS_CFG = (config.load().get("tts") or {})
PROVIDER = str(_TTS_CFG.get("provider") or "dashscope").strip().lower()
VOICE = str(_TTS_CFG.get("voice") or "").strip()
SPEED = float(_TTS_CFG.get("speed") or 1.0)
FALLBACK = bool(_TTS_CFG.get("fallback", True))
REWRITE = bool(_TTS_CFG.get("script_rewrite", False))
BREEZE_VOICE = str(_TTS_CFG.get("breeze_voice") or "").strip()
BREEZE_INSTRUCTIONS = str(_TTS_CFG.get("breeze_instructions") or "").strip()
# Breeze 的生成控制：guidance 越高越"照着指令演"（1–10，默认 1）；speed 0.5–2。
BREEZE_GUIDANCE = float(_TTS_CFG.get("breeze_guidance") or 1.0)
BREEZE_SPEED = float(_TTS_CFG.get("breeze_speed") or 1.0)
# 结尾补多长静音/淡出（反馈「结尾收得太快」可加长）
TAIL_SILENCE_MS = int(_TTS_CFG.get("tail_silence_ms") or 300)
TAIL_FADE_MS = int(_TTS_CFG.get("tail_fade_ms") or 30)
PROVIDERS = ("dashscope", "breeze", "minimax", "zhipu", "deepseek")
if PROVIDER not in PROVIDERS:
    PROVIDER = "dashscope"


def _tts_cfg() -> dict:
    return config.load().get("tts") or {}


def voice_for(provider: str) -> str:
    """各 provider 用各自的音色配置；兜底那家用默认音色。"""
    cfg = _tts_cfg()
    if provider == "dashscope":
        return str(cfg.get("dashscope_voice") or DASHSCOPE_VOICE).strip() or DASHSCOPE_VOICE
    if provider == "breeze":
        return str(cfg.get("breeze_voice", BREEZE_VOICE) or "").strip()
    if provider == "minimax":
        return str(cfg.get("minimax_voice", MINIMAX_VOICE) or "").strip()
    v = str(cfg.get("voice", VOICE) or "").strip()
    if provider == "zhipu":
        return v if v in ZHIPU_VOICES else "tongtong"
    return v if v in DEEPSEEK_VOICES else "stella"


async def spoken_script(text: str) -> str:
    """书面回复 → 适合朗读的口语；任何失败都退回原文。"""
    t = (text or "").strip()
    if not t or not bool(_tts_cfg().get("script_rewrite", REWRITE)):
        return t
    try:
        rewrite = ((config.load().get("provider_routes") or {}).get("speech_rewrite") or {})
        route = model_route(rewrite)
        key = keys.get(route.key_ref)
        if not key:
            return t
        model = rewrite.get("model") or REWRITE_MODEL
        messages = [{"role": "system", "content": REWRITE_SYSTEM}, {"role": "user", "content": t}]
        t0 = time.perf_counter()
        r = await http_client.request(
            "POST", route.api,
            headers={"Authorization": "Bearer " + key},
            json={"model": model,
                  **route.request_fields(messages, thinking=False),
                  "temperature": 1.0, "max_tokens": 200},
            timeout=20.0, retries=1,
        )
        data = r.json()
        await http_client.record_usage(
            _paths.CHAT_DB, model, data.get("usage"),
            int((time.perf_counter() - t0) * 1000), "tts_rewrite")
        out = (data["choices"][0]["message"]["content"] or "").strip()
        return out or t
    except Exception:  # noqa: BLE001
        return t


async def _pcm_zhipu(text: str, retries: int = 2,
                      mood: dict | None = None) -> bytes | None:
    route = service_route("tts_zhipu")
    if not route.key():
        return None
    speed = float(_tts_cfg().get("speed", SPEED) or 1.0)
    payload = {"model": ZHIPU_MODEL, "input": text, "voice": voice_for("zhipu")}
    if speed != 1.0:
        payload["speed"] = max(0.5, min(2.0, speed))
    return await _post_pcm(route, payload, retries)


def _wav_to_pcm(raw: bytes) -> bytes:
    """从 WAV（含流式 RIFF 头）中提取裸 PCM bytes。"""
    if not raw:
        return b""
    if raw[:4] != b"RIFF" or raw[8:12] != b"WAVE":
        return raw
    pos = 12
    while pos + 8 <= len(raw):
        cid = raw[pos:pos + 4]
        csize = int.from_bytes(raw[pos + 4:pos + 8], "little")
        data_start = pos + 8
        if cid == b"data":
            if 0 < csize <= len(raw) - data_start:
                return raw[data_start:data_start + csize]
            return raw[data_start:]
        if csize <= 0 or data_start + csize > len(raw):
            break
        pos = data_start + csize + (csize & 1)
    idx = raw.find(b"data", 12)
    if idx != -1 and idx + 8 <= len(raw):
        return raw[idx + 8:]
    return raw[44:] if len(raw) > 44 else b""


async def _pcm_dashscope(text: str, retries: int = 2,
                         mood: dict | None = None) -> bytes | None:
    route = service_route("tts_dashscope")
    if not route.key():
        return None
    cfg = _tts_cfg()
    model = str(route.model or cfg.get("dashscope_model") or DASHSCOPE_MODEL).strip() or DASHSCOPE_MODEL
    voice = str(cfg.get("dashscope_voice") or DASHSCOPE_VOICE).strip() or DASHSCOPE_VOICE
    payload = {
        "model": model,
        "input": {
            "text": text,
            "voice": voice,
            "format": "wav",
            "sample_rate": PCM_RATE,
        },
    }
    try:
        r = await http_client.request(
            "POST", route.api,
            headers=route.headers({"Content-Type": "application/json"}),
            json=payload, timeout=40.0,
            retries=max(0, retries - 1), backoff=1.5,
        )
        audio_info = ((r.json() or {}).get("output") or {}).get("audio") or {}
        url = str(audio_info.get("url") or "").strip()
        raw = b""
        if url:
            raw, _ = await download_media(url, limit=16 * 1024 * 1024, timeout=40.0)
        elif audio_info.get("data"):
            raw = base64.b64decode(audio_info["data"])
        pcm = _wav_to_pcm(raw)
        return pcm if len(pcm) >= 1600 else None
    except Exception:  # noqa: BLE001
        return None


def _breeze_instructions(mood: dict | None = None) -> str:
    return str(_tts_cfg().get("breeze_instructions", BREEZE_INSTRUCTIONS) or "").strip()


async def _breeze_request(text: str, output_format: str, retries: int = 2,
                         mood: dict | None = None) -> bytes | None:
    route = service_route("tts_breeze")
    voice = voice_for("breeze")
    if not route.key() or not voice:
        return None
    cfg = _tts_cfg()
    guidance = float(cfg.get("breeze_guidance", BREEZE_GUIDANCE) or 1.0)
    speed = float(cfg.get("breeze_speed", BREEZE_SPEED) or 1.0)
    payload = {"text": text, "model_id": BREEZE_MODEL, "language_code": "zh"}
    instructions = _breeze_instructions(mood)
    if instructions:
        payload["instructions"] = instructions
    settings = {}
    if guidance > 1.0:
        settings["guidance_scale"] = max(1.0, min(10.0, guidance))
    if speed != 1.0:
        settings["speed"] = max(0.5, min(2.0, speed))
    if settings:
        payload["voice_settings"] = settings
    try:
        r = await http_client.request(
            "POST", f"{route.api}/{voice}",
            headers=route.headers(),
            params={"output_format": output_format},
            json=payload, timeout=60.0,
            retries=max(0, retries - 1), backoff=1.5,
        )
        body = r.content
        return body if len(body) >= 1600 else None
    except Exception:  # noqa: BLE001
        return None


async def _pcm_breeze(text: str, retries: int = 2,
                      mood: dict | None = None) -> bytes | None:
    return await _breeze_request(text, "pcm_24000", retries, mood)


async def _pcm_deepseek(text: str, retries: int = 2,
                          mood: dict | None = None) -> bytes | None:
    route = service_route("tts_deepseek")
    if not route.key():
        return None
    payload = {"text": text, "voice_id": voice_for("deepseek"),
               "format": "pcm", "filter_markdown": True}
    return await _post_pcm(route, payload, retries)


async def _post_pcm(route, payload: dict, retries: int) -> bytes | None:
    try:
        r = await http_client.request(
            "POST", route.api, headers=route.headers(),
            json=payload, timeout=40.0,
            retries=max(0, retries - 1), backoff=1.5,
        )
        body = r.content
        return body if len(body) >= 1600 else None
    except Exception:  # noqa: BLE001
        return None


def _decode_audio_to_pcm(raw: bytes, fmt: str = "pcm") -> bytes:
    """将 MiniMax 返回的 PCM / WAV / MP3 等音频统一解为 24kHz mono s16le PCM。"""
    if not raw:
        return b""
    norm = (fmt or "").strip().lower()
    if raw[:4] == b"RIFF" and raw[8:12] == b"WAVE":
        return _wav_to_pcm(raw)
    if norm == "pcm":
        return raw
    src_path = ""
    try:
        fd, src_path = tempfile.mkstemp(prefix="mm-tts-", suffix=f".{norm or 'audio'}")
        with os.fdopen(fd, "wb") as fh:
            fh.write(raw)
        r = subprocess.run(
            ["ffmpeg", "-y", "-v", "error", "-i", src_path,
             "-f", "s16le", "-ar", str(PCM_RATE), "-ac", "1", "pipe:1"],
            capture_output=True, timeout=40,
        )
        return r.stdout if r.returncode == 0 else b""
    except (OSError, subprocess.SubprocessError):
        return b""
    finally:
        if src_path:
            try:
                Path(src_path).unlink(missing_ok=True)
            except OSError:
                pass


async def _pcm_minimax(text: str, retries: int = 2,
                       mood: dict | None = None) -> bytes | None:
    route = service_route("tts_minimax")
    voice = voice_for("minimax")
    if not route.key() or not voice:
        return None
    cfg = _tts_cfg()
    model = str(route.model or cfg.get("minimax_model") or MINIMAX_MODEL).strip() or MINIMAX_MODEL
    speed = max(0.5, min(2.0, float(cfg.get("minimax_speed", MINIMAX_SPEED) or 1.0)))
    emotion = str(cfg.get("minimax_emotion", MINIMAX_EMOTION) or "").strip()
    voice_setting: dict = {"voice_id": voice, "speed": speed, "vol": 1.0, "pitch": 0}
    if emotion:
        voice_setting["emotion"] = emotion
    payload = {
        "model": model,
        "text": text,
        "voice_setting": voice_setting,
        "audio_setting": {"sample_rate": PCM_RATE, "format": "pcm", "channel": 1},
        "subtitle_enable": False,
        "output_format": "hex",
    }
    try:
        r = await http_client.request(
            "POST", route.api,
            headers=route.headers({"Content-Type": "application/json"}),
            json=payload, timeout=40.0,
            retries=max(0, retries - 1), backoff=1.5,
        )
        body = r.json() or {}
        base_resp = body.get("base_resp")
        if isinstance(base_resp, dict) and base_resp.get("status_code") not in (0, None):
            return None
        audio_val = str((body.get("data") or {}).get("audio") or "").strip()
        if not audio_val:
            return None
        if audio_val.startswith("http"):
            raw, _ = await download_media(audio_val, limit=16 * 1024 * 1024, timeout=40.0)
        else:
            try:
                raw = bytes.fromhex(audio_val)
            except ValueError:
                raw = base64.b64decode(audio_val)
        fmt = str((body.get("extra_info") or {}).get("audio_format") or "pcm").strip().lower()
        pcm = _decode_audio_to_pcm(raw, fmt)
        return pcm if len(pcm) >= 1600 else None
    except Exception:  # noqa: BLE001
        return None


_PCM_FUNCS = {"dashscope": _pcm_dashscope, "breeze": _pcm_breeze,
              "minimax": _pcm_minimax, "zhipu": _pcm_zhipu,
              "deepseek": _pcm_deepseek}


def _provider_order() -> list[str]:
    cfg = config.load().get("tts") or {}
    prov = str(cfg.get("provider") or PROVIDER).strip().lower()
    if prov not in PROVIDERS:
        prov = PROVIDER
    order = [prov]
    if bool(cfg.get("fallback", FALLBACK)):
        order += [p for p in PROVIDERS if p != prov]
    return order


def _clip_text(t: str, limit: int = MAX_CHARS) -> str:
    """超长时按句子边界截断——截在词中间会让结尾听上去被切断。"""
    if len(t) <= limit:
        return t
    head = t[:limit]
    for sep in ("。", "！", "？", "…", "\n"):
        i = head.rfind(sep)
        if i >= limit // 2:
            return head[: i + 1]
    return head


def _pad_pcm(pcm: bytes, ms: int | None = None,
             fade_ms: int | None = None) -> bytes:
    """给 PCM 结尾补一段静音 + 淡出：避免语音"说完戛然而止"。"""
    cfg = _tts_cfg()
    sil = int(cfg.get("tail_silence_ms", TAIL_SILENCE_MS) or TAIL_SILENCE_MS)
    fade = int(cfg.get("tail_fade_ms", TAIL_FADE_MS) or TAIL_FADE_MS)
    return audio.pad_pcm(
        pcm,
        sil if ms is None else ms,
        fade if fade_ms is None else fade_ms,
        rate=PCM_RATE,
    )


def _silk_from_pcm(pcm: bytes) -> Path | None:
    cfg = _tts_cfg()
    sil = int(cfg.get("tail_silence_ms", TAIL_SILENCE_MS) or TAIL_SILENCE_MS)
    fade = int(cfg.get("tail_fade_ms", TAIL_FADE_MS) or TAIL_FADE_MS)
    return audio.pcm_to_silk(pcm, rate=PCM_RATE, silence_ms=sil, fade_ms=fade)


def _pcm_to_opus(pcm: bytes) -> Path | None:
    """PCM -> ogg/opus（Feishu 直接可播）。"""
    return audio.pcm_to_opus(pcm, rate=PCM_RATE)


async def synth_opus(text: str, *, retries: int = 2,
                     mood: dict | None = None,
                     rewrite: bool = True) -> Path | None:
    """给飞书这类直接吃 opus 的通道：Breeze 直接要 opus，不经过 silk 二次转码。

    其它 provider 退回 PCM → ffmpeg 转 opus。
    """
    t = (text or "").strip()
    if not t:
        return None
    if rewrite:
        t = await spoken_script(t)
    t = _clip_text(t)
    for prov in _provider_order():
        pcm = await _PCM_FUNCS[prov](t, retries, mood)
        if pcm:
            return _pcm_to_opus(_pad_pcm(pcm))
    return None


async def synth(text: str, *, voice: str | None = None,
                retries: int = 2, mood: dict | None = None,
                rewrite: bool = True) -> Path | None:
    """合成一条 silk，返回路径；失败返回 None。

    voice 参数保留兼容旧调用；实际音色由 config.tts.voice / dashscope_voice 决定。
    """
    t = (text or "").strip()
    if not t:
        return None
    if rewrite:
        t = await spoken_script(t)
    t = _clip_text(t)

    pcm: bytes | None = None
    for prov in _provider_order():
        pcm = await _PCM_FUNCS[prov](t, retries, mood)
        if pcm:
            break
    if not pcm:
        return None
    return _silk_from_pcm(pcm)
