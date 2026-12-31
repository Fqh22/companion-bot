"""外置扩展：inbox_ext（飞书零命令随手投递箱，零 LLM 工具、零对话上下文侵入）。

在飞书私聊里丢链接、图片、语音、文件或以「收 / 记 / 灵感 / #inbox 」开头的便签，
自动整理为带 YAML frontmatter 的纯 Markdown 落入 paths.DATA/inbox/，附件归入 assets/，
由本机定时任务单向拉回工作区 _drafts/inbox/。回复既有消息（如简报卡片）保持普通对话。
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import re
import shutil
import uuid
from datetime import datetime
from pathlib import Path

API_VERSION = 1

_PREFIXES = ("收 ", "收：", "记 ", "记：", "灵感 ", "灵感：", "#inbox ")
_URL_RE = re.compile(r"https?://[^\s<>\"'）)\]]+", re.I)
_KIND_LABELS = {
    "file": "文件",
    "image": "图片",
    "voice": "语音",
    "link": "链接",
    "note": "便签",
}


def _safe_filename(name: str, fallback: str = "file") -> str:
    raw = Path(str(name or fallback)).name
    cleaned = re.sub(r"[^\w.\-\u4e00-\u9fff]+", "_", raw).strip("._")
    return (cleaned or fallback)[:80]


def _resolve_inbox_dir(raw_dir: str) -> Path:
    from app_core import paths

    base = paths.DATA.resolve()
    rel = str(raw_dir or "inbox").strip().strip("/\\") or "inbox"
    target = (base / rel).resolve()
    if target != base and base not in target.parents:
        return base / "inbox"
    return target


def _strip_prefix(text: str) -> str:
    stripped = text.lstrip()
    for p in _PREFIXES:
        if stripped.startswith(p):
            return stripped[len(p):].strip()
    return stripped.strip()


def _extract_title(md_path: Path) -> str:
    try:
        text = md_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    for line in text.splitlines():
        s = line.strip()
        if s.startswith("title:"):
            val = s.split(":", 1)[1].strip()
            try:
                parsed = json.loads(val)
                if isinstance(parsed, str) and parsed.strip():
                    return parsed.strip()[:60]
            except json.JSONDecodeError:
                if val.strip():
                    return val.strip()[:60]
        if s.startswith("# "):
            return s[2:].strip()[:60]
    return ""


class InboxHandler:
    """零命令收件箱处理器：通过 capability port `inbox` 暴露给通道插件。"""

    def __init__(self, *, mode: str = "auto", fetch_url: bool = True,
                 inbox_dir: str = "inbox", max_excerpt_chars: int = 2400) -> None:
        self.mode = str(mode or "auto").strip().lower()
        self.fetch_url = bool(fetch_url)
        self._capture_lock = asyncio.Lock()
        self.dir_name = str(inbox_dir or "inbox")
        self.max_excerpt_chars = max(200, int(max_excerpt_chars or 2400))

    @property
    def inbox_dir(self) -> Path:
        return _resolve_inbox_dir(self.dir_name)

    def should_capture(
        self,
        *,
        text: str,
        has_images: bool,
        has_voice: bool,
        has_file: bool,
        is_reply: bool,
    ) -> bool:
        if is_reply:
            return False
        body = str(text or "")
        if self.mode == "all":
            return bool(body.strip() or has_images or has_voice or has_file)
        if has_images or has_voice or has_file:
            return True
        if _URL_RE.search(body):
            return True
        return body.lstrip().startswith(_PREFIXES)

    def _copy_asset(self, src_path: str, stem: str, *, preferred_name: str = "") -> str:
        src = Path(src_path)
        if not src.is_file():
            raise FileNotFoundError("收件箱附件未保存")
        assets_dir = self.inbox_dir / "assets"
        assets_dir.mkdir(parents=True, exist_ok=True)
        safe = _safe_filename(preferred_name or src.name, fallback=src.name or "asset")
        dest = assets_dir / f"{stem}-{safe}"
        n = 1
        while dest.exists():
            dest = assets_dir / f"{stem}-{n}-{safe}"
            n += 1
        shutil.copy2(src, dest)
        return f"./assets/{dest.name}"

    async def _fetch_link(self, url: str) -> tuple[str, str]:
        from app_core.infra import web

        try:
            html, _final, status = await asyncio.wait_for(web.fetch(url), timeout=15.0)
            if status >= 400 or not html:
                return "", ""
            title, body = web.extract_text(html)
            return str(title or "").strip(), str(body or "").strip()[:self.max_excerpt_chars]
        except Exception:  # noqa: BLE001
            return "", ""

    async def capture(self, *, message_id: str = "", **content) -> tuple[Path, str]:
        mid = str(message_id or "").strip()
        suffix = hashlib.sha256(mid.encode()).hexdigest()[:20] if mid else uuid.uuid4().hex[:12]
        async with self._capture_lock:
            if mid:
                existing = next(self.inbox_dir.glob(f"*-{suffix}.md"), None)
                if existing and existing.is_file():
                    return existing, f"已在收件箱：{existing.name}"
            return await self._capture(message_id=mid, suffix=suffix, **content)

    async def _capture(
        self,
        *,
        text: str = "",
        image_paths: list[str] | None = None,
        voice_text: str = "",
        file_path: str = "",
        file_name: str = "",
        file_body: str = "",
        message_id: str,
        suffix: str,
    ) -> tuple[Path, str]:
        raw_text = str(text or "").strip()
        imgs = [p for p in (image_paths or []) if p]
        vtxt = str(voice_text or "").strip()
        if not (raw_text or imgs or vtxt or file_path or file_body):
            raise ValueError("收件箱内容为空")
        url_match = _URL_RE.search(raw_text)
        url = url_match.group(0).rstrip(".,;。，；") if url_match else ""

        if file_path or file_body:
            kind = "file"
        elif imgs:
            kind = "image"
        elif vtxt:
            kind = "voice"
        elif url:
            kind = "link"
        else:
            kind = "note"

        now = datetime.now()
        stem = f"{now.strftime('%Y%m%d-%H%M%S')}-{kind}-{suffix}"
        self.inbox_dir.mkdir(parents=True, exist_ok=True)
        md_path = self.inbox_dir / f"{stem}.md"

        assets: list[str] = []
        if file_path:
            rel = await asyncio.to_thread(self._copy_asset, file_path, stem, preferred_name=file_name)
            if rel:
                assets.append(rel)
        for img in imgs:
            rel = await asyncio.to_thread(self._copy_asset, img, stem)
            if rel:
                assets.append(rel)

        title = ""
        excerpt = ""
        if url and self.fetch_url:
            title, excerpt = await self._fetch_link(url)

        if not title:
            if kind == "file" and file_name:
                title = file_name[:80]
            elif kind == "voice" and vtxt:
                title = vtxt.splitlines()[0][:60]
            elif kind == "note":
                title = _strip_prefix(raw_text).splitlines()[0][:60] if _strip_prefix(raw_text) else "随手便签"
            elif kind == "link" and url:
                title = url[:80]
            elif kind == "image":
                title = "图片收集"

        fm_lines = [
            "---",
            f"created_at: {json.dumps(now.isoformat(timespec='seconds'), ensure_ascii=False)}",
            'source: "feishu"',
            f"kind: {json.dumps(kind, ensure_ascii=False)}",
        ]
        if url:
            fm_lines.append(f"url: {json.dumps(url, ensure_ascii=False)}")
        if title:
            fm_lines.append(f"title: {json.dumps(title, ensure_ascii=False)}")
        if assets:
            fm_lines.append(f"assets: {json.dumps(assets, ensure_ascii=False)}")
        if message_id:
            fm_lines.append(f"message_id: {json.dumps(str(message_id), ensure_ascii=False)}")
        fm_lines.append("---")

        sections: list[str] = ["\n".join(fm_lines)]
        if title:
            sections.append(f"# {title}")
        if kind == "note":
            cleaned = _strip_prefix(raw_text)
            if cleaned:
                sections.append(cleaned)
        elif raw_text:
            sections.append(raw_text)
        if vtxt:
            sections.append("## 语音转写\n\n" + vtxt)
        if excerpt:
            sections.append("## 网页摘录\n\n" + excerpt)
        elif url and kind == "link":
            sections.append(f"> 已记录原始链接：{url}")
        if file_body:
            sections.append("## 文件摘录\n\n" + str(file_body).strip()[:self.max_excerpt_chars])
        if assets:
            links = "\n".join(f"- [{Path(a).name}]({a})" for a in assets)
            sections.append("## 附件\n\n" + links)

        tmp = md_path.with_suffix(".tmp-" + uuid.uuid4().hex)
        try:
            tmp.write_text("\n\n".join(sections).strip() + "\n", encoding="utf-8")
            tmp.replace(md_path)
        finally:
            tmp.unlink(missing_ok=True)
        label = _KIND_LABELS.get(kind, kind)
        detail = f"{label} · {title[:40]}" if title else label
        return md_path, f"已收入箱：{md_path.name}（{detail}）"

    def recent(self, limit: int = 5) -> list[Path]:
        d = self.inbox_dir
        if not d.is_dir():
            return []
        files = [p for p in d.glob("*.md") if p.is_file() and p.name.lower() != "readme.md"]
        files.sort(key=lambda p: (p.stat().st_mtime_ns, p.name), reverse=True)
        return files[:max(1, min(20, int(limit or 5)))]


def setup(ctx) -> None:
    from app_core.host import audit
    try:
        auto_fetch = not audit.write_needs_approval("web_open", {"tools": ctx.tool_config})
    except audit.ApprovalPolicyError:
        auto_fetch = False
    handler = InboxHandler(
        mode=str(ctx.config.get("mode", "auto") or "auto"),
        fetch_url=auto_fetch and bool(ctx.config.get("fetch_url", True)),
        inbox_dir=str(ctx.config.get("dir", "inbox") or "inbox"),
        max_excerpt_chars=int(ctx.config.get("max_excerpt_chars", 2400) or 2400),
    )
    ctx.provide("inbox", handler)

    async def _cmd(cctx) -> str:
        raw = (cctx.args or "").strip()
        limit = int(raw) if raw.isdigit() else 5
        files = handler.recent(limit)
        if not files:
            return "收件箱目前为空。"
        lines = [f"最近 {len(files)} 条收件箱："]
        for p in files:
            t = _extract_title(p)
            lines.append(f"- {p.name}" + (f"｜{t}" if t else ""))
        return "\n".join(lines)

    ctx.add_command("inbox", "查看最近收件箱条目：/inbox [条数]", _cmd)
