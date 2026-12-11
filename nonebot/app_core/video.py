"""[infra] 视频感知：ffmpeg 关键帧极速跳帧自适应分镜（3×2 / 3×3 / 4×3）+ 音轨分段并发 ASR 转写。

把短视频与长视频（最长转写 10 分钟）转化为现有多模态模型原生可读的「高清关键帧分镜图 + 带时间点字幕」，
零新增外部依赖或付费 API，依赖本机 ffmpeg / ffprobe 与现有 asr 模块。
"""
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
import logging
import subprocess
import tempfile
import uuid
from pathlib import Path

from app_core import asr, paths as _paths

log = logging.getLogger("qqbot.video")

STORYBOARD_DIR = _paths.DATA / "files" / "images"
MAX_AUDIO_SECONDS = 50.0           # 单段 ASR 切片长度（秒）
MAX_TOTAL_AUDIO_SECONDS = 600.0    # 长视频最大转写总时长（10 分钟）
MAX_TRANSCRIPT_CHARS = 3500        # 注入上下文的字幕字符上限
_ASR_CONCURRENCY = 4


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


def grid_for_duration(duration: float) -> tuple[int, int, int]:
    """按视频时长自适应选择分镜网格 (cols, rows, tile_w)。"""
    d = max(0.0, float(duration or 0.0))
    if d > 240:
        return 4, 3, 420   # 4 分钟以上：12 帧
    if d > 90:
        return 3, 3, 460   # 1.5~4 分钟：9 帧
    return 3, 2, 520       # 90 秒以内：6 帧


def _sample_timestamps(duration: float, count: int) -> list[float]:
    """在有效区间内均匀生成 count 个跳帧时间点（避开片头片尾黑场）。"""
    n = max(1, int(count))
    d = max(0.0, float(duration or 0.0))
    if d <= 0.6 or n == 1:
        return [min(0.2, d / 2.0)]
    margin = min(0.5, d * 0.04)
    start = margin
    end = max(start + 0.1, d - margin)
    if n == 1:
        return [start]
    step = (end - start) / (n - 1)
    return [round(start + i * step, 2) for i in range(n)]


def _extract_single_frame(src: Path, ts: float, out_jpg: Path, tile_w: int) -> bool:
    """用输入侧 -ss 极速定位关键帧并抽 1 帧，长视频不需全片解码。"""
    cmd = [
        "ffmpeg", "-y", "-ss", f"{ts:.2f}", "-i", str(src),
        "-frames:v", "1",
        "-vf", f"scale={tile_w}:-2:flags=lanczos",
        "-q:v", "3", str(out_jpg),
    ]
    try:
        r = subprocess.run(cmd, capture_output=True, timeout=15, check=False)
        return r.returncode == 0 and out_jpg.is_file() and out_jpg.stat().st_size > 0
    except Exception:  # noqa: BLE001
        return False


def make_storyboard(path: Path, out_path: Path | None = None, *,
                    cols: int | None = None, rows: int | None = None,
                    tile_w: int | None = None,
                    duration: float = 0.0) -> Path | None:
    """用关键帧极速跳帧抽取 cols×rows 张关键帧并拼成一张分镜网格图（JPEG）。"""
    p = Path(path)
    if not p.is_file():
        return None
    STORYBOARD_DIR.mkdir(parents=True, exist_ok=True)
    target = Path(out_path) if out_path else (STORYBOARD_DIR / f"vid-{uuid.uuid4().hex[:12]}.jpg")
    dur = duration or float(probe(p).get("duration") or 0.0)
    auto_c, auto_r, auto_w = grid_for_duration(dur)
    c = cols or auto_c
    r = rows or auto_r
    tw = tile_w or auto_w

    if dur <= 0.6:
        if _extract_single_frame(p, 0.0, target, tw):
            return target
        target.unlink(missing_ok=True)
        return None

    times = _sample_timestamps(dur, c * r)
    with tempfile.TemporaryDirectory(prefix="vid-frames-") as td:
        tmp = Path(td)
        frame_paths = [tmp / f"f_{i:02d}.jpg" for i in range(len(times))]

        def _job(item: tuple[int, float]) -> Path | None:
            idx, ts = item
            out = frame_paths[idx]
            return out if _extract_single_frame(p, ts, out, tw) else None

        with ThreadPoolExecutor(max_workers=4) as pool:
            ready = [fp for fp in pool.map(_job, enumerate(times)) if fp is not None]

        if not ready:
            return None
        if len(ready) == 1:
            target.write_bytes(ready[0].read_bytes())
            return target

        # 重新按序编号，避免个别帧失败导致 tile 序列断号
        seq_paths = []
        for idx, fp in enumerate(ready):
            dst = tmp / f"seq_{idx:02d}.jpg"
            if fp != dst:
                fp.replace(dst)
            seq_paths.append(dst)

        actual_rows = (len(seq_paths) + c - 1) // c
        cmd = [
            "ffmpeg", "-y", "-i", str(tmp / "seq_%02d.jpg"),
            "-frames:v", "1",
            "-vf", f"tile={c}x{actual_rows}:padding=4:margin=4:color=black",
            "-q:v", "3", str(target),
        ]
        try:
            res = subprocess.run(cmd, capture_output=True, timeout=20, check=False)
            if res.returncode == 0 and target.is_file() and target.stat().st_size > 0:
                return target
        except Exception as e:  # noqa: BLE001
            log.debug("ffmpeg 拼分镜图失败：%s", e)

    target.unlink(missing_ok=True)
    return None


def extract_audio_clip(path: Path, out_wav: Path,
                       max_sec: float = MAX_AUDIO_SECONDS,
                       start_sec: float = 0.0) -> Path | None:
    """抽取指定起止区间的 16kHz 单声道 WAV 供 ASR 转写。"""
    p = Path(path)
    if not p.is_file():
        return None
    cmd = ["ffmpeg", "-y"]
    if start_sec > 0:
        cmd += ["-ss", f"{start_sec:.2f}"]
    cmd += [
        "-i", str(p), "-vn", "-t", f"{max_sec:.1f}",
        "-ac", "1", "-ar", "16000", "-f", "wav", str(out_wav),
    ]
    try:
        r = subprocess.run(cmd, capture_output=True, timeout=25, check=False)
        if r.returncode == 0 and out_wav.is_file() and out_wav.stat().st_size > 100:
            return out_wav
    except Exception as e:  # noqa: BLE001
        log.debug("ffmpeg 抽音轨失败：%s", e)
    out_wav.unlink(missing_ok=True)
    return None


def _fmt_mmss(sec: float) -> str:
    s = max(0, int(sec))
    return f"{s // 60:02d}:{s % 60:02d}"


async def _transcribe_audio_chunks(path: Path, duration: float) -> tuple[str, bool]:
    """对短/长视频分段并发抽音轨并走 ASR，返回 (字幕文本, 是否因超过上限而截断)。"""
    total = min(duration, MAX_TOTAL_AUDIO_SECONDS) if duration > 0 else MAX_AUDIO_SECONDS
    truncated = duration > MAX_TOTAL_AUDIO_SECONDS + 1.0

    # 短视频单段直接转写，不加时间戳前缀
    if total <= MAX_AUDIO_SECONDS + 2.0:
        tmp_wav = None
        try:
            with tempfile.NamedTemporaryFile(prefix="vid-asr-", suffix=".wav", delete=False) as tf:
                tmp_wav = Path(tf.name)
            wav = await asyncio.to_thread(extract_audio_clip, path, tmp_wav, MAX_AUDIO_SECONDS, 0.0)
            if not wav:
                return "", truncated
            res = await asr.transcribe(wav)
            return str((res or {}).get("text") or "").strip(), truncated
        except Exception as e:  # noqa: BLE001
            log.debug("视频音轨转写失败：%s", e)
            return "", truncated
        finally:
            if tmp_wav:
                tmp_wav.unlink(missing_ok=True)

    # 长视频分段并发转写
    starts: list[float] = []
    cur = 0.0
    while cur < total - 0.5:
        starts.append(cur)
        cur += MAX_AUDIO_SECONDS

    sem = asyncio.Semaphore(_ASR_CONCURRENCY)

    async def _one(start: float) -> tuple[float, str]:
        async with sem:
            tmp_wav = None
            try:
                with tempfile.NamedTemporaryFile(prefix="vid-asr-", suffix=".wav", delete=False) as tf:
                    tmp_wav = Path(tf.name)
                seg_len = min(MAX_AUDIO_SECONDS, total - start)
                wav = await asyncio.to_thread(extract_audio_clip, path, tmp_wav, seg_len, start)
                if not wav:
                    return start, ""
                res = await asr.transcribe(wav)
                return start, str((res or {}).get("text") or "").strip()
            except Exception as e:  # noqa: BLE001
                log.debug("视频分段 %.0fs 转写失败：%s", start, e)
                return start, ""
            finally:
                if tmp_wav:
                    tmp_wav.unlink(missing_ok=True)

    results = await asyncio.gather(*(_one(s) for s in starts))
    lines = [f"[{_fmt_mmss(st)}] {txt}" for st, txt in sorted(results, key=lambda x: x[0]) if txt]
    return "\n".join(lines), truncated


def format_duration(sec: float) -> str:
    s = int(round(max(0.0, sec)))
    if s >= 60:
        return f"{s // 60}分{s % 60:02d}秒"
    return f"{s}秒"


async def inspect(path: Path) -> dict:
    """异步解析短/长视频：返回 {image, summary, duration, transcript}。"""
    p = Path(path)
    meta = await asyncio.to_thread(probe, p)
    dur = float(meta.get("duration") or 0.0)
    w, h = int(meta.get("width") or 0), int(meta.get("height") or 0)
    has_audio = bool(meta.get("has_audio"))
    cols, rows, _ = grid_for_duration(dur)

    board_task = asyncio.to_thread(make_storyboard, p, None, duration=dur)
    asr_task = _transcribe_audio_chunks(p, dur) if has_audio else asyncio.sleep(0, result=("", False))
    board, (transcript, truncated) = await asyncio.gather(board_task, asr_task)

    parts = [f"[发了视频（{format_duration(dur)}" + (f"，{w}x{h}" if w and h else "") + "）]"]
    if board:
        parts.append(f"已按时间顺序（从左到右、从上到下）抽取 {cols}×{rows} 关键帧分镜图附在下方")
    if has_audio:
        if transcript:
            suffix = "（仅转写前 10 分钟）" if truncated else ""
            clipped = transcript[:MAX_TRANSCRIPT_CHARS]
            if len(transcript) > MAX_TRANSCRIPT_CHARS:
                clipped += "…"
            parts.append(f"音轨人声转写{suffix}：{clipped}")
        else:
            parts.append("带音轨（未检出明显人声，可能为纯音乐或环境声）")
    else:
        parts.append("无音轨")
    return {
        "image": board,
        "summary": "；".join(parts),
        "duration": dur,
        "transcript": transcript,
    }
