"""[infra] 音频编解码与时长探测：统一 silk / wav / pcm / opus 转换。"""
from __future__ import annotations

import array
import os
import subprocess
import tempfile
from pathlib import Path

PCM_RATE = 24000


def duration_sec(path: Path) -> float:
    """音频时长（秒）；拿不到返回 0。"""
    try:
        r = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "default=nw=1:nk=1", str(path)],
            capture_output=True, text=True, timeout=30)
        return float((r.stdout or "0").strip() or 0)
    except Exception:  # noqa: BLE001
        return 0.0


def duration_ms(path: Path) -> int:
    sec = duration_sec(path)
    return max(300, int(sec * 1000)) if sec else 1000


def silk_to_wav(src: Path, dst: Path) -> bool:
    """QQ silk 转 16k 单声道 wav。"""
    try:
        import wave

        import pilk

        pcm = dst.with_suffix(".pcm")
        pilk.decode(str(src), str(pcm), pcm_rate=16000)
        data = pcm.read_bytes()
        pcm.unlink(missing_ok=True)
        if len(data) < 1600:
            return False
        with wave.open(str(dst), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(16000)
            w.writeframes(data)
        return dst.exists() and dst.stat().st_size > 1024
    except Exception:  # noqa: BLE001
        return False


def to_wav(src: Path) -> Path | None:
    """任意音频 -> 16k 单声道 wav；失败返回 None。"""
    fd, name = tempfile.mkstemp(prefix="asr-", suffix=".wav")
    os.close(fd)
    dst = Path(name)
    try:
        r = subprocess.run(
            ["ffmpeg", "-y", "-v", "error", "-i", str(src),
             "-ar", "16000", "-ac", "1", str(dst)],
            capture_output=True, timeout=120)
        if r.returncode == 0 and dst.exists() and dst.stat().st_size > 1024:
            return dst
        if silk_to_wav(src, dst):
            return dst
    except Exception:  # noqa: BLE001
        pass
    try:
        dst.unlink(missing_ok=True)
    except Exception:  # noqa: BLE001
        pass
    return None


def pad_pcm(pcm: bytes, ms: int = 300, fade_ms: int = 30,
            rate: int = PCM_RATE) -> bytes:
    """给 PCM 结尾补一段静音 + 淡出，避免语音收尾戛然而止。"""
    if not pcm:
        return pcm
    try:
        samples = array.array("h")
        samples.frombytes(pcm[: len(pcm) // 2 * 2])
        fade_n = max(1, int(rate * fade_ms / 1000))
        keep = max(0, len(samples) - fade_n)
        for i in range(min(fade_n, len(samples))):
            idx = len(samples) - 1 - i
            samples[idx] = int(samples[idx] * (i / fade_n))
        pad = array.array("h", [0] * int(rate * ms / 1000))
        return samples[:keep].tobytes() + samples[keep:].tobytes() + pad.tobytes()
    except Exception:  # noqa: BLE001
        return pcm + b"\x00\x00" * int(rate * ms / 1000)


def pcm_to_silk(pcm: bytes, *, rate: int = PCM_RATE,
                silence_ms: int = 300, fade_ms: int = 30) -> Path | None:
    try:
        import pilk

        out_fd, out_name = tempfile.mkstemp(prefix="tts-", suffix=".silk")
        raw_fd, raw_name = tempfile.mkstemp(prefix="tts-", suffix=".pcm")
        os.close(out_fd)
        out, raw = Path(out_name), Path(raw_name)
        with os.fdopen(raw_fd, "wb") as fh:
            fh.write(pad_pcm(pcm, silence_ms, fade_ms, rate=rate))
        pilk.encode(str(raw), str(out), pcm_rate=rate, tencent=True)
        raw.unlink(missing_ok=True)
        return out if out.exists() and out.stat().st_size > 0 else None
    except Exception:  # noqa: BLE001
        return None


def pcm_to_opus(pcm: bytes, *, rate: int = PCM_RATE) -> Path | None:
    try:
        fd, pcm_name = tempfile.mkstemp(prefix="tts-", suffix=".pcm")
        os.close(fd)
        src = Path(pcm_name)
        src.write_bytes(pcm)
        fd2, out_name = tempfile.mkstemp(prefix="tts-", suffix=".opus")
        os.close(fd2)
        out = Path(out_name)
        subprocess.run(
            ["ffmpeg", "-y", "-v", "error", "-f", "s16le",
             "-ar", str(rate), "-ac", "1", "-i", str(src),
             "-c:a", "libopus", "-b:a", "64k", "-ar", "48000", str(out)],
            check=True, timeout=90)
        src.unlink(missing_ok=True)
        return out if out.exists() and out.stat().st_size > 0 else None
    except Exception:  # noqa: BLE001
        return None


def silk_to_opus(silk: Path) -> tuple[Path, int] | None:
    """QQ silk -> 飞书 opus；返回 (路径, 时长毫秒)。"""
    try:
        import pilk

        fd, pcm_name = tempfile.mkstemp(prefix="feishu-", suffix=".pcm")
        os.close(fd)
        pcm_path = Path(pcm_name)
        pilk.decode(str(silk), str(pcm_path), pcm_rate=PCM_RATE)
        fd2, opus_name = tempfile.mkstemp(prefix="feishu-", suffix=".opus")
        os.close(fd2)
        opus_path = Path(opus_name)
        r = subprocess.run(
            ["ffmpeg", "-y", "-v", "error", "-f", "s16le", "-ar", str(PCM_RATE),
             "-ac", "1", "-i", str(pcm_path), "-c:a", "libopus", "-b:a", "24k",
             str(opus_path)], capture_output=True, timeout=60)
        pcm_bytes = pcm_path.stat().st_size if pcm_path.exists() else 0
        pcm_path.unlink(missing_ok=True)
        if r.returncode != 0 or not opus_path.exists() or opus_path.stat().st_size <= 0:
            opus_path.unlink(missing_ok=True)
            return None
        return opus_path, max(200, int(pcm_bytes / 2 / PCM_RATE * 1000))
    except Exception:  # noqa: BLE001
        return None
