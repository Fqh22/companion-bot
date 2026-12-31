#!/usr/bin/env bash
# 每日快照；发布前可用 --no-rotate 先验证完整备份，不清理旧包。
set -euo pipefail
umask 077
ROOT="${QQBOT_BACKUP_ROOT:-/opt}"
BK="$ROOT/backup"
NB="$ROOT/nonebot"
QD="$ROOT/qqbot-data"
PY="$NB/venv/bin/python"
HERE="$(cd "$(dirname "$0")" && pwd)"
LOG="$NB/ops/backup.log"
KEEP_DAYS=7
TS=$(date +%Y%m%d-%H%M%S)
OUT="$BK/cloud-$TS.tgz"
case "${1:-}" in ""|--no-rotate) ;; *) echo "用法：cloud-backup.sh [--no-rotate]" >&2; exit 2 ;; esac

log() { printf '[%s] %s\n' "$(date '+%F %T')" "$*" >> "$LOG"; }
die() { log "FAILED: $*"; echo "backup failed: $*" >&2; exit 1; }
[ -x "$PY" ] && [ -d "$NB/ops" ] && [ -d "$QD" ] || exit 1
mkdir -p "$BK"
exec 9>"$BK/.cloud-backup.lock"
flock -n 9 || die "another backup is running"
[ ! -e "$OUT" ] || die "name conflict"
STAGE=$(mktemp -d "$BK/.stage-$TS-XXXXXXXX")
PART="$STAGE.tgz"
cleanup() { rm -rf -- "$STAGE"; rm -f -- "$PART"; }
trap cleanup EXIT
mkdir -p "$STAGE/sqlite" "$STAGE/qqbot-data" "$STAGE/nonebot-data" "$STAGE/code" "$STAGE/ops"
log "=== backup start ($TS) ==="

# 新安装没有旧版记忆库。曾经备份过的库一旦丢失，不能将其误判为新装。
dbs=(nonebot/data/chat.db)
if [ -f "$QD/livingmemory.db" ]; then
    dbs+=(qqbot-data/livingmemory.db)
elif ! "$PY" - "$BK" <<'PY'
import json, sys, tarfile
from pathlib import Path
prev = max(Path(sys.argv[1]).glob("cloud-*.tgz"), key=lambda p: p.stat().st_mtime, default=None)
if prev:
    with tarfile.open(prev, "r:gz") as tf:
        member = next(m for m in tf if Path(m.name).as_posix() == "manifest.json")
        manifest = json.load(tf.extractfile(member))
        if manifest.get("legacy_memory") is not False:
            sys.exit(1)
PY
then
    die "旧版记忆库丢失或无法确定上次备份状态"
fi

for rel in "${dbs[@]}"; do
    db="$ROOT/$rel"
    [ -f "$db" ] || die "缺少必需库: $rel"
    dst="$STAGE/sqlite/$rel"
    mkdir -p "$(dirname "$dst")"
    "$PY" - "$db" "$dst" <<'PY' || die "sqlite export"
import sqlite3, sys
from contextlib import closing
from pathlib import Path
src, dst = sys.argv[1:]
with closing(sqlite3.connect(Path(src).resolve().as_uri() + "?mode=ro", uri=True)) as s, \
     closing(sqlite3.connect(dst)) as d:
    s.backup(d)
    d.execute("PRAGMA journal_mode=DELETE").fetchone()
    if d.execute("PRAGMA quick_check(1)").fetchone()[0] != "ok":
        raise RuntimeError("snapshot integrity check failed")
PY
done

# 不带媒体缓存、临时状态或可重建的索引。收件箱的 assets 目录独立保留。
tar -C "$QD" -cf - --exclude='livingmemory.db' --exclude='livingmemory.db-*' \
    --exclude='meme_packs' . | tar -C "$STAGE/qqbot-data" -xf - || die "tar qqbot-data"
tar -C "$NB/data" -cf - --exclude='chat.db' --exclude='chat.db-*' \
    --exclude='index.sqlite' --exclude='index.sqlite-*' --exclude='./files' \
    --exclude='inflight.json' --exclude='inbound.json' . \
    | tar -C "$STAGE/nonebot-data" -xf - || die "tar nonebot-data"

# 发布目录不放仓库根 README。存在的可选项也必须完整读出。
code=(bot.py config.yaml config.example.yaml requirements.txt app_core plugins adapters companion_core extensions personas)
for item in .env .env.example .deployed_sha .release_id README.md; do
    if [ -e "$NB/$item" ] || [ -L "$NB/$item" ]; then code+=("$item"); fi
done
tar -C "$NB" -h -cf - --exclude='__pycache__' "${code[@]}" \
    | tar -C "$STAGE/code" -xf - || die "tar code"
if [ "$ROOT" = /opt ] && [ -f /etc/systemd/system/nonebot.service ]; then
    cp /etc/systemd/system/nonebot.service "$STAGE/nonebot.service"
fi
(
    cd "$NB/ops"
    shopt -s nullglob
    tar -cf - --exclude='__pycache__' --exclude='*.log' --exclude='*.state' \
        *.sh *.py *.service *.timer *.txt tests
) | tar -C "$STAGE/ops" -xf - || die "tar ops"

"$PY" - "$STAGE" <<'PY' || die "manifest"
import hashlib, json, sqlite3, sys, time
from contextlib import closing
from pathlib import Path

stage = Path(sys.argv[1])
required = {"sqlite/nonebot/data/chat.db": ("messages",)}
legacy = "sqlite/qqbot-data/livingmemory.db"
if (stage / legacy).is_file():
    required[legacy] = ("documents", "memory_atoms")
dbs, files = {}, {}
for rel, tables in required.items():
    with closing(sqlite3.connect((stage / rel).as_uri() + "?mode=ro&immutable=1", uri=True)) as c:
        dbs[rel] = {"tables": {t: c.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in tables}}
for p in sorted(stage.rglob("*")):
    if p.is_symlink():
        raise ValueError("backup must not contain links")
    if p.is_file():
        with p.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        files[p.relative_to(stage).as_posix()] = {"sha256": digest, "bytes": p.stat().st_size}
(stage / "manifest.json").write_text(json.dumps({
    "format": 2 if legacy in required else 3, "layout": 3, "legacy_memory": legacy in required,
    "created_at": time.time(), "files": files, "dbs": dbs,
}, ensure_ascii=False), encoding="utf-8")
PY

# 临时包先做还原演练，成功后才发布正式文件名。失败保留上一份完整快照。
tar -C "$STAGE" --hard-dereference -czf "$PART" . || die "tar pack"
"$PY" -B "$HERE/restore-drill.py" --check-only "$PART" >/dev/null || die "restore drill"
mv "$PART" "$OUT"
if [ "${1:-}" != --no-rotate ]; then
    find "$BK" -maxdepth 1 -type f -name 'cloud-*.tgz' -mtime +"$KEEP_DAYS" -delete
fi
log "ok: $(basename "$OUT") ($(du -h "$OUT" | cut -f1))"
echo "$OUT"
