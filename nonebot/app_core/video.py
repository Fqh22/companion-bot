"""[infra] 短视频感知：ffmpeg 均匀抽帧拼 3×2 分镜图 + 音轨抽样走现有 ASR 转写。

把视频转化为现有多模态模型（deepseek-chat）原生可读的「高清关键帧分镜图 + 时长/音轨转写」，
零新增外部依赖或付费 API，依赖本机 ffmpeg / ffprobe 与现有 asr 模块。
"""
from __future__ import annotations

import asyncio
import json
import logging
import subprocess
import tempfile
import uuid
from pathlib import Path

from app_core import asr, paths as _paths

log = logging.getLogger("qqbot.video")

STORYBOARD_DIR = _paths.DATA / "files" / "images"
MAX_AUDIO_SECONDS = 28.0


def probe(path: Path) -> dict:
    """用 ffprobe 读取视频时长（秒）、宽高与是否存在音轨。失败返回空 dict。"""
    p = Path(path)
    if not p.is_file():
        return {}
    try:
        r = subprocess.run(
            ["ffprobe", "-v", "error", "-print_format", "json",
             "-show_format", "-show_streams", str(p)],
            capture_output=True, text=True, timeout=15, check=False,
        )
        if r.returncode != 0 or not (r.stdout or "").strip():
            return {}
        data = json.loads(r.stdout)
    except Exception as e:  # noqa: BLE001
        log.debug("ffprobe 失败：%s", e)
        return {}

    fmt = data.get("format") or {}
    streams = data.get("streams") or []
    duration = 0.0
    try:
        duration = float(fmt.get("duration") or 0.0)
    except Exception:  # noqa: BLE001
        duration = 0.0
    width = height = 0
    has_audio = False
    for s in streams:
        ctype = s.get("codec_type")
        if ctype == "video" and not width:
            width = int(s.get("width") or 0)
            height = int(s.get("height") or 0)
            if not duration:
                try:
                    duration = float(s.get("duration") or 0.0)
                except Exception:  # noqa: BLE001
                    pass
        elif ctype == "audio":
            has_audio = True
    return {"duration": max(0.0, duration), "width": width, "height": height, "has_audio": has_audio}


def make_storyboard(path: Path, out_path: Path | None = None, *,
                    cols: int = 3, rows: int = 2, tile_w: int = 520,
                    duration: float = 0.0) -> Path | None:
    """用 ffmpeg 均匀抽取 cols×rows 张关键帧并拼成一张横向分镜网格图（JPEG）。"""
    p = Path(path)
    if not p.is_file():
        return None
    STORYBOARD_DIR.mkdir(parents=True, exist_ok=True)
    target = Path(out_path) if out_path else (STORYBOARD_DIR / f"vid-{uuid.uuid4().hex[:12]}.jpg")
    total_frames = max(1, cols * rows)
    dur = duration or float(probe(p).get("duration") or 0.0)
    if dur > 0.6:
        # 略过头尾各 0.2s 减少黑场，均匀采样 total_frames 帧
        eff = max(0.5, dur - 0.4)
        fps = total_frames / eff
        vf = f"fps={fps:.4f},scale={tile_w}:-2:flags=lanczos,tile={cols}x{rows}:padding=4:margin=4:color=black"
        cmd = ["ffmpeg", "-y", "-ss", "0.2", "-i", str(p),
               "-frames:v", "1", "-vf", vf, "-q:v", "3", str(target)]
    else:
        vf = f"scale={tile_w}:-2:flags=lanczos"
        cmd = ["ffmpeg", "-y", "-i", str(p), "-frames:v", "1", "-vf", vf, "-q:v", "3", str(target)]
    try:
        r = subprocess.run(cmd, capture_output=True, timeout=30, check=False)
        if r.returncode == 0 and target.is_file() and target.stat().st_size > 0:
            return target
    except Exception as e:  # noqa: BLE001
        log.debug("ffmpeg 抽帧拼图失败：%s", e)
    target.unlink(missing_ok=True)
    return None


def extract_audio_clip(path: Path, out_wav: Path, max_sec: float = MAX_AUDIO_SECONDS) -> Path | None:
    """抽取前 max_sec 秒 16kHz 单声道 WAV 供 ASR 转写。"""
    p = Path(path)
    if not p.is_file():
        return None
    try:
        r = subprocess.run(
            ["ffmpeg", "-y", "-i", str(p), "-vn", "-t", f"{max_sec:.1f}",
             "-ac", "1", "-ar", "16000", "-f", "wav", str(out_wav)],
            capture_output=True, timeout=25, check=False,
        )
        if r.returncode == 0 and out_wav.is_file() and out_wav.stat().st_size > 100:
            return out_wav
    except Exception as e:  # noqa: BLE001
        log.debug("ffmpeg 抽音轨失败：%s", e)
    out_wav.unlink(missing_ok=True)
    return None


def format_duration(sec: float) -> str:
    s = int(round(max(0.0, sec)))
    if s >= 60:
        return f"{s // 60}分{s % 60:02d}秒"
    return f"{s}秒"


async def inspect(path: Path) -> dict:
    """异步解析短视频：返回 {image, summary, duration, transcript}。"""
    p = Path(path)
    meta = await asyncio.to_thread(probe, p)
    dur = float(meta.get("duration") or 0.0)
    w, h = int(meta.get("width") or 0), int(meta.get("height") or 0)
    has_audio = bool(meta.get("has_audio"))

    board = await asyncio.to_thread(make_storyboard, p, None, duration=dur)
    transcript = ""
    if has_audio:
        tmp_wav = None
        try:
            with tempfile.NamedTemporaryFile(prefix="vid-asr-", suffix=".wav", delete=False) as tf:
                tmp_wav = Path(tf.name)
            wav = await asyncio.to_thread(extract_audio_clip, p, tmp_wav)
            if wav:
                res = await asr.transcribe(wav)
                transcript = str((res or {}).get("text") or "").strip()
        except Exception as e:  # noqa: BLE001
            log.debug("视频音轨转写失败：%s", e)
        finally:
            if tmp_wav:
                tmp_wav.unlink(missing_ok=True)

    parts = [f"[发了视频（{format_duration(dur)}" + (f"，{w}x{h}" if w and h else "") + "）]"]
    if board:
        parts.append("已按时间顺序（从左到右、从上到下）抽取 3×2 关键帧分镜图附在下方")
    if has_audio:
        if transcript:
            suffix = "（仅转写前 28 秒）" if dur > MAX_AUDIO_SECONDS + 1 else ""
            parts.append(f"音轨人声转写{suffix}：{transcript[:500]}")
        else:
            parts.append("带音轨（未检出明显人声，可能为纯音乐或环境声）")
    else:
        parts.append("无音轨")
    return {
        "image": board,
        "summary": "｜".join(parts),
        "duration": dur,
        "transcript": transcript,
    }
