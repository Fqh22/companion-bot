#!/bin/bash
# cloud-healthcheck.sh —— 每 5 分钟检查云端机器人（NoneBot2 版），异常 QQ 私聊告警
set -uo pipefail

PY=/opt/nonebot/venv/bin/python
HEALTH="$(cd "$(dirname "$0")" && pwd)/chat-health.py"
CHECK_ONLY=0
[ "${1:-}" = "--check-only" ] && CHECK_ONLY=1
STATE=/opt/nonebot/ops/health.state
LOG=/opt/nonebot/ops/health.log
# 告警只有 QQ 一条通道——而 QQ 本身就可能挂。发不出去先落盘，等恢复后补发。
ALERTS=/opt/nonebot/ops/alerts.jsonl
SNOW_API=http://127.0.0.1:3000
REPEAT_ALERT_SEC=21600

# 私有配置（管理员 QQ 等）放 ops.env，不入库。缺失时告警只写日志、不发送。
OPS_ENV=/opt/nonebot/ops/ops.env
[ -f "$OPS_ENV" ] && . "$OPS_ENV"
ADMIN="${ADMIN_QQ:-0}"

# OneBot 配置文件名带 QQ 号，改成通配，避免把号写死
if [ -z "${ONEBOT_CFG:-}" ]; then
    ONEBOT_CFG=$(ls /var/lib/docker/volumes/qq-gateway-data/_data/config/onebot_*.json 2>/dev/null | head -1)
fi

log() { printf '[%s] %s\n' "$(date '+%F %T')" "$*" >> "$LOG"; }

log_alert() {
    printf '%s' "$1" | "$PY" -c 'import json,sys,time
print(json.dumps({"ts": int(time.time()), "msg": sys.stdin.read()}, ensure_ascii=False))' >> "$ALERTS" 2>/dev/null || true
}

flush_alerts() {
    [ -s "$ALERTS" ] || return 0
    local tmp="$ALERTS.tmp.$$"
    : > "$tmp"
    while IFS= read -r line; do
        [ -n "$line" ] || continue
        local m
        m=$(printf '%s' "$line" | "$PY" -c 'import json,sys
try:
    print(json.load(sys.stdin)["msg"])
except Exception:
    pass' 2>/dev/null)
        [ -n "$m" ] || continue
        send "$m" || printf '%s\n' "$line" >> "$tmp"
    done < "$ALERTS"
    mv "$tmp" "$ALERTS"
    log "flushed pending alerts"
}
[ "$CHECK_ONLY" = 0 ] && [ -f "$LOG" ] && [ "$(stat -c%s "$LOG")" -gt 1048576 ] && mv "$LOG" "$LOG.1"

TOKEN=$("$PY" - "$ONEBOT_CFG" 2>/dev/null <<'PY'
import json, sys
try:
    c = json.load(open(sys.argv[1], encoding="utf-8"))
    print(c["networks"]["httpServers"][0]["accessToken"])
except Exception:
    pass
PY
)

send() {
    local msg="$1"
    [ "${ADMIN:-0}" = "0" ] && { log "send skipped: admin not configured (ops.env)"; return 1; }
    [ -z "$TOKEN" ] && { log "send skipped: no onebot token"; return 1; }
    local js
    js=$("$PY" -c 'import json,sys;print(json.dumps({"user_id":int(sys.argv[1]),"message":sys.argv[2]},ensure_ascii=False))' "$ADMIN" "$msg") || return 1
    curl -fsS -m 10 -X POST "$SNOW_API/send_private_msg" \
        -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' -d "$js" 2>/dev/null | "$PY" "$HEALTH" onebot >/dev/null
}

send_feishu_fallback() {
    local msg="$1"
    # dedup-key 必须按「通知种类」分开：告警和恢复共用一个 key 时，恢复通知会被
    # 刚发过的告警的 3600s 冷却吞掉——恰恰是 QQ 挂了、只能走飞书的那段时间最需要它。
    local key="${2:-cloud-health}"
    local title="${3:-云端健康告警}"
    [ -f /opt/nonebot/ops/feishu-alert.py ] || return 1
    printf '%s' "$msg" | "$PY" /opt/nonebot/ops/feishu-alert.py \
        --title "$title" --dedup-key "$key" --cooldown 3600 >/dev/null 2>&1
}

if [ "${1:-}" = "--test-alert" ]; then
    if send "$(printf '🔧 告警通道测试\n%s' "$(date '+%m-%d %H:%M')")"; then
        echo "test-alert sent"; exit 0
    else
        echo "test-alert FAILED"; exit 1
    fi
fi

probs=()

systemctl is-active --quiet nonebot || probs+=("NoneBot 服务未运行")

resp=$(curl -fsS -m 8 -H "Authorization: Bearer $TOKEN" "$SNOW_API/get_login_info" 2>/dev/null || true)
if ! printf '%s' "$resp" | "$PY" "$HEALTH" onebot >/dev/null; then
    probs+=("QQ 未登录或 OneBot 无响应")
fi

use=$(df --output=pcent / 2>/dev/null | tail -1 | tr -dc '0-9')
[ "${use:-0}" -ge 90 ] && probs+=("磁盘使用 ${use}%")

avail=$(free -m | awk 'NR==2{print $7}')
[ "${avail:-0}" -le 80 ] && probs+=("可用内存仅 ${avail}MB")


# 按会话检查，其他人的新回复不能掩盖本会话积压。
if ! unanswered=$("$PY" "$HEALTH" age /opt/nonebot/data 2>/dev/null); then
    probs+=("聊天状态不可读取")
elif [ "$unanswered" -ge 900 ]; then
    probs+=("有消息 ${unanswered}s 没回")
fi

# 恢复演练：备份能不能用，只有真恢复才知道。超过 8 天没跑、或上次失败，都要说。
rs=$("$PY" - /opt/nonebot/ops/restore.state 2>/dev/null <<'PY'
import json, os, sys, time
p = sys.argv[1]
if not os.path.exists(p):
    print("missing"); raise SystemExit
try:
    d = json.load(open(p))
except Exception:
    print("bad"); raise SystemExit
if not d.get("ok"):
    print("failed")
elif time.time() - float(d.get("ts") or 0) > 8 * 86400:
    print("stale")
else:
    print("ok")
PY
)
case "$rs" in
    failed)  probs+=("上次恢复演练失败") ;;
    stale)   probs+=("恢复演练超过 8 天没跑") ;;
    missing) probs+=("从未做过恢复演练") ;;
    bad)     probs+=("恢复演练状态文件损坏") ;;
esac

# 异地备份：只报「配了但失败」和「状态异常」。
# unconfigured/missing 不告警——还没给桶的时候不该每 5 分钟响一次。
os_=$("$PY" - /opt/nonebot/ops/offsite.state 2>/dev/null <<'PY'
import json, os, sys
p = sys.argv[1]
if not os.path.exists(p):
    print("missing"); raise SystemExit
try:
    print(json.load(open(p)).get("status") or "bad")
except Exception:
    print("bad")
PY
)
case "$os_" in
    failed) probs+=("异地备份失败") ;;
    bad)    probs+=("异地备份状态异常") ;;
esac

# 备份新鲜度：每天 03:17 跑，超过 26 小时说明昨天的备份没出来。
# 2026-11-15 就是因脚本丢可执行位、cron 报 Permission denied，备份静默缺了一天。
bk=$("$PY" - /opt/backup 2>/dev/null <<'PY'
import glob, os, sys, time
files = glob.glob(os.path.join(sys.argv[1], "cloud-*.tgz"))
if not files:
    print("never")
else:
    age = time.time() - max(os.path.getmtime(f) for f in files)
    print("stale:%.0fh" % (age / 3600) if age > 26 * 3600 else "ok")
PY
)
case "$bk" in
    never)   probs+=("从未有过云端备份") ;;
    stale:*) probs+=("云端备份过期（${bk#stale:}）") ;;
esac

# 可执行位：cron 与 systemd 直接执行 ops/*.sh，丢 x 位就整条链路静默停摆。
noexec=$(find -L /opt/nonebot/ops -maxdepth 1 -name '*.sh' ! -perm -u+x -printf '%f ' 2>/dev/null)
[ -n "${noexec:-}" ] && probs+=("运维脚本丢失可执行位：$noexec")

# 本地拉取：家里机器不是常开，靠登录时拉。sync-from-cloud.ps1 拉成功后会在
# 云端写 .local-pull-ts；超过 8 天没更新，说明「异地那份」断了，只剩同机备份。
lp=$("$PY" - /opt/nonebot/ops/.local-pull-ts 2>/dev/null <<'PY'
import os, sys, time
p = sys.argv[1]
if not os.path.exists(p):
    print("missing"); raise SystemExit
try:
    ts = float(open(p, encoding="utf-8").read().strip())
except Exception:
    print("bad"); raise SystemExit
age = time.time() - ts
print("stale:%.0fd" % (age / 86400) if age > 8 * 86400 else "ok")
PY
)
case "$lp" in
    bad)     probs+=("本地拉取时间戳损坏") ;;
    stale:*) probs+=("本地备份超过 8 天没拉取（${lp#stale:}）") ;;
    # missing 不告警：还没跑过本地拉取时不该每 5 分钟响一次
esac

if [ "$CHECK_ONLY" = 1 ]; then
    if [ "${#probs[@]}" -gt 0 ]; then printf '%s\n' "${probs[@]}"; exit 1; fi
    echo "ok"
    exit 0
fi

now=$(date +%s)
fail_count=0; last_alert=0
if [ -f "$STATE" ]; then
    read -r fail_count last_alert < "$STATE" 2>/dev/null || true
    [[ "$fail_count" =~ ^[0-9]+$ ]] || fail_count=0
    [[ "$last_alert" =~ ^[0-9]+$ ]] || last_alert=0
fi

if [ "${#probs[@]}" -eq 0 ]; then
    if [ "$fail_count" -ge 2 ]; then
        rec="$(printf '✅ 云端机器人已恢复\n%s' "$(date '+%m-%d %H:%M')")"
        if send "$rec"; then
            log "recovered, alert sent"
        elif send_feishu_fallback "$rec" "cloud-health-recovered" "云端机器人已恢复"; then
            log "recovered, feishu fallback sent"
        else
            log "recovered, alert send failed"; log_alert "$rec"
        fi
    fi
    flush_alerts
    echo "0 0" > "$STATE"
    log "ok"
    exit 0
fi

fail_count=$((fail_count + 1))
log "fail($fail_count): $(IFS='; '; echo "${probs[*]}")"

if [ "$fail_count" -ge 2 ] && [ $((now - last_alert)) -ge "$REPEAT_ALERT_SEC" ]; then
    body=$(printf '%s\n' "${probs[@]}" | sed 's/^/- /')
    msg=$(printf '⚠️ 云端机器人异常（连续 %s 次）\n%s\n%s' "$fail_count" "$body" "$(date '+%m-%d %H:%M')")
    if send "$msg"; then
        last_alert=$now; log "alert sent"
    elif send_feishu_fallback "$msg"; then
        last_alert=$now; log "feishu fallback sent"
    else
        log "alert send failed"; log_alert "$msg"
    fi
fi

echo "$fail_count $last_alert" > "$STATE"
exit 0
