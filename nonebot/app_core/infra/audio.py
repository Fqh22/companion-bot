"""[infra] 音频编解码与时长探测：统一 silk / wav / pcm / opus 转换。"""
from __future__ import annotations

import array
from contextlib import suppress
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
    pcm = dst.with_suffix(".pcm")
    try:
        import wave

        import pilk

        pilk.decode(str(src), str(pcm), pcm_rate=16000)
        data = pcm.read_bytes()
        if len(data) < 1600:
            return False
        with wave.open(str(dst), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(16000)
            w.writeframes(data)
        return dst.exists() and dst.stat().st_size > 1024
    except Exception:
        return False
    finally:
        with suppress(OSError):
            pcm.unlink(missing_ok=True)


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
    except (OSError, subprocess.SubprocessError):
        pass
    if silk_to_wav(src, dst):
        return dst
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


def _temporary(suffix: str) -> Path:
    fd, name = tempfile.mkstemp(prefix="tts-", suffix=suffix)
    os.close(fd)
    return Path(name)


def _discard(*paths: Path | None) -> None:
    for path in paths:
        if path:
            with suppress(OSError):
                path.unlink(missing_ok=True)


def pcm_to_silk(pcm: bytes, *, rate: int = PCM_RATE,
                silence_ms: int = 300, fade_ms: int = 30) -> Path | None:
    raw = out = None
    try:
        import pilk

        raw = _temporary(".pcm")
        raw.write_bytes(pad_pcm(pcm, silence_ms, fade_ms, rate=rate))
        out = _temporary(".silk")
        pilk.encode(str(raw), str(out), pcm_rate=rate, tencent=True)
        if out.stat().st_size:
            return out
    except Exception:
        pass
    finally:
        _discard(raw)
    _discard(out)
    return None


def _to_opus(src: Path, rate: int, bitrate: str) -> Path | None:
    out = _temporary(".opus")
    try:
        subprocess.run(
            ["ffmpeg", "-y", "-v", "error", "-f", "s16le", "-ar", str(rate),
             "-ac", "1", "-i", str(src), "-c:a", "libopus", "-b:a", bitrate,
             "-ar", "48000", str(out)], capture_output=True, check=True, timeout=90)
        if out.stat().st_size:
            return out
    except (OSError, subprocess.SubprocessError):
        pass
    _discard(out)
    return None


def pcm_to_opus(pcm: bytes, *, rate: int = PCM_RATE) -> Path | None:
    src = None
    try:
        src = _temporary(".pcm")
        src.write_bytes(pcm)
        return _to_opus(src, rate, "64k")
    except OSError:
        return None
    finally:
        _discard(src)


def silk_to_opus(silk: Path) -> tuple[Path, int] | None:
    """QQ silk 转飞书 opus；返回 (路径, 时长毫秒)。"""
    src = None
    try:
        import pilk

        src = _temporary(".pcm")
        pilk.decode(str(silk), str(src), pcm_rate=PCM_RATE)
        duration = max(200, int(src.stat().st_size / 2 / PCM_RATE * 1000))
        opus = _to_opus(src, PCM_RATE, "24k")
        return (opus, duration) if opus else None
    except Exception:
        return None
    finally:
        _discard(src)
