# sync-from-cloud.ps1 —— 把云端的每日备份拉到本地。
#
# 为什么是「拉」不是「推」：家里没有公网 IP，云端推不过来；本地也不保证 24 小时开机。
# 所以改成「开机/手动时补拉」：云端留 7 天，本地留 30 天。
#
# 配置（不入库）：备份/sync-config.json
#   { "host": "root@server", "key": "C:/path/key.pem",
#     "local_dir": "C:/Users/you/Backups/companion-bot", "keep_days": 30 }
# 模板见 ops/sync-config.example.json
# local_dir 必须在共享工作区（Documents/ai）和本仓库之外。备份包含 keys.json。
#
# 用法：powershell -File ops/sync-from-cloud.ps1
#   只重跑 inbox 回拉（不碰 SSH/配置）：-InboxOnly -Tarball <本地 cloud-*.tgz 路径>
# 计划和登录补拉统一由本机 DSH-Memory-Backup 调度器调用。

param(
    [switch]$SkipRetention,
    [switch]$InboxOnly,
    [string]$Tarball = ""
)

$ErrorActionPreference = "Continue"

$Root       = Split-Path $PSScriptRoot -Parent
$ConfigFile = Join-Path $Root "备份\sync-config.json"
$LogFile    = Join-Path $Root "备份\sync.log"
$MaxPull    = 5

function Write-Log($msg) {
    $line = "[{0}] {1}" -f (Get-Date -Format "yyyy-MM-dd HH:mm:ss"), $msg
    Add-Content -Path $LogFile -Value $line -Encoding UTF8
}

$script:PythonExe = $null

function Get-PythonExe {
    # Windows 内置 bsdtar 使用系统窄字符代码页，英文环境下无法读取中文路径或归档成员名；
    # 优先借用 python tarfile（走 Windows 宽字符 API），缺失时再退回 tar.exe。
    if ($null -ne $script:PythonExe) { return $script:PythonExe }
    foreach ($cmd in @(Get-Command python -All -CommandType Application -ErrorAction SilentlyContinue)) {
        $src = [string]$cmd.Source
        if (-not $src -or $src -like '*\WindowsApps\*') { continue }
        & $src -c "import tarfile" 2>$null | Out-Null
        if ($LASTEXITCODE -eq 0) {
            $script:PythonExe = $src
            return $src
        }
    }
    $script:PythonExe = ""
    return ""
}

function Test-BackupArchive([string]$ArchivePath) {
    $py = Get-PythonExe
    if ($py) {
        $code = "import sys,tarfile`nwith tarfile.open(sys.argv[1],'r:gz') as tf:`n for m in tf.getmembers():`n  if m.isfile():`n   f=tf.extractfile(m)`n   if f:`n    while f.read(65536): pass"
        $code | & $py - $ArchivePath 2>$null | Out-Null
        return ($LASTEXITCODE -eq 0)
    }
    & tar -tzf $ArchivePath > $null 2>&1
    return ($LASTEXITCODE -eq 0)
}

function Get-BackupDigest([string]$FilePath) {
    $reader = [System.IO.File]::OpenRead($FilePath)
    try {
        $digest = [System.Security.Cryptography.SHA256]::Create()
        try {
            return [System.BitConverter]::ToString($digest.ComputeHash($reader)).Replace('-', '').ToLowerInvariant()
        } finally { $digest.Dispose() }
    } finally { $reader.Dispose() }
}

function Test-PlainBackupPath([string]$Candidate) {
    $part = [System.IO.Path]::GetFullPath($Candidate)
    while ($part) {
        if (Test-Path -LiteralPath $part) {
            $node = Get-Item -Force -LiteralPath $part -ErrorAction Stop
            if ($node.Attributes -band [System.IO.FileAttributes]::ReparsePoint) { return $false }
        }
        $parent = Split-Path $part -Parent
        if ($parent -eq $part) { break }
        $part = $parent
    }
    return $true
}

function Import-InboxFromBackup([string]$Tgz) {
    # 从已落地的备份包解出 nonebot-data/inbox/ → <ai>/_drafts/inbox/，只增不覆盖。
    # 云端 inbox_ext 把飞书便签落在 /opt/nonebot/data/inbox/，cloud-backup.sh 每天打进包，
    # 所以不再开一次 SSH。失败只记日志：回拉是附带的，不能拖垮备份和时间戳。
    # 注意不用 Test-BackupDirAllowed——那是禁入守卫（备份含 keys.json）；inbox 是便签，
    # 目的地本来就该在共享工作区里，所以这里是正向检查。
    $destFull = [System.IO.Path]::GetFullPath((Join-Path (Split-Path $Root -Parent) "_drafts\inbox"))
    $shared   = [System.IO.Path]::GetFullPath((Join-Path $env:USERPROFILE "Documents\ai")).TrimEnd('\') + '\'
    if (-not $destFull.StartsWith($shared, [StringComparison]::OrdinalIgnoreCase)) {
        Write-Log "inbox 回拉跳过：目的地不在共享工作区内（$destFull）"; return 0
    }
    if (-not $Tgz -or -not (Test-Path -LiteralPath $Tgz -PathType Leaf)) {
        Write-Log "inbox 回拉失败：备份包不存在"; return 1
    }
    $temporary = [System.IO.Path]::GetFullPath([System.IO.Path]::GetTempPath()).TrimEnd('\')
    $stage = Join-Path $temporary ("inbox-pull-" + [guid]::NewGuid().ToString("N"))
    New-Item -ItemType Directory -Force -Path $stage | Out-Null
    $added = 0
    $py = Get-PythonExe
    try {
        if ($py) {
            $extractCode = @'
import os, re, shutil, sys, tarfile
tgz, stage = sys.argv[1], os.path.abspath(sys.argv[2])
inbox_root = os.path.abspath(os.path.join(stage, "nonebot-data", "inbox"))
matched = 0
with tarfile.open(tgz, "r:gz") as tf:
    for m in tf.getmembers():
        hit = re.match(r"^(?:\./)?nonebot-data/inbox(?:/(.*))?$", m.name)
        if not hit:
            continue
        matched += 1
        rel = hit.group(1) or ""
        parts = [p for p in rel.split("/") if p]
        if "\\" in m.name or ":" in m.name or ".." in parts or m.issym() or m.islnk():
            sys.exit(2)
        if not m.isfile() or not parts:
            continue
        dst = os.path.abspath(os.path.join(inbox_root, *parts))
        if not dst.startswith(inbox_root + os.sep):
            sys.exit(2)
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        src_f = tf.extractfile(m)
        if src_f is None:
            continue
        with src_f, open(dst, "wb") as out_f:
            shutil.copyfileobj(src_f, out_f)
if matched == 0:
    sys.exit(3)
'@
            $extractCode | & $py - $Tgz $stage 2>$null | Out-Null
            if ($LASTEXITCODE -eq 3) {
                Write-Log "inbox 回拉：备份包内无 nonebot-data/inbox/（尚未部署 inbox_ext 或为空）"; return 0
            }
            if ($LASTEXITCODE -eq 2) {
                Write-Log "inbox 回拉失败：归档中存在非法路径"; return 1
            }
            if ($LASTEXITCODE -ne 0) { throw "tar 解包失败" }
            $src = Join-Path $stage 'nonebot-data\inbox'
            if (-not (Test-Path -LiteralPath $src -PathType Container)) {
                Write-Log "inbox 回拉完成：新增 0 个文件 → $destFull"; return 0
            }
        } else {
            # Linux 上 tar -C ... . 生成的真实归档带 ./ 前缀。
            $members = @(& tar -tzf $Tgz 2>$null | Where-Object { $_ -match '^(\./)?nonebot-data/inbox/' })
            if ($LASTEXITCODE -ne 0) { Write-Log "inbox 回拉失败：无法列出备份包内容（$Tgz）"; return 1 }
            if ($members.Count -eq 0) {
                Write-Log "inbox 回拉：备份包内无 nonebot-data/inbox/（尚未部署 inbox_ext 或为空）"; return 0
            }
            if ($members | Where-Object { $_ -match '(^|/)\.\.(/|$)|[\\:]' }) {
                Write-Log "inbox 回拉失败：归档中存在非法路径"; return 1
            }
            $prefix = if ($members[0].StartsWith('./')) { './nonebot-data/inbox' } else { 'nonebot-data/inbox' }
            & tar -xzf $Tgz -C $stage $prefix 2>$null
            if ($LASTEXITCODE -ne 0) { throw "tar 解包失败" }
            $src = Join-Path $stage 'nonebot-data\inbox'
        }
        if (-not (Test-Path -LiteralPath $src -PathType Container) -or
            -not (Test-PlainBackupPath $src) -or -not (Test-PlainBackupPath $destFull)) {
            throw "收件箱目录无效或存在链接"
        }
        foreach ($f in Get-ChildItem -LiteralPath $src -Recurse -File -ErrorAction Stop) {
            $rel = $f.FullName.Substring($src.Length).TrimStart('\')
            $dst = [System.IO.Path]::GetFullPath((Join-Path $destFull $rel))
            if (-not $dst.StartsWith(($destFull + '\'), [StringComparison]::OrdinalIgnoreCase) -or
                -not (Test-PlainBackupPath $f.FullName) -or -not (Test-PlainBackupPath $dst)) {
                throw "路径超出收件箱或含链接"
            }
            # 只增不覆盖：本地改过的便签不能被云端版本冲掉
            if (Test-Path -LiteralPath $dst) { continue }
            New-Item -ItemType Directory -Force -Path (Split-Path $dst) | Out-Null
            [System.IO.File]::Copy($f.FullName, $dst, $false)
            $added++
        }
        Write-Log ("inbox 回拉完成：新增 {0} 个文件 → {1}" -f $added, $destFull)
        return 0
    } catch {
        Write-Log "inbox 回拉失败（不影响备份）：$($_.Exception.Message)"; return 1
    } finally {
        $resolved = [System.IO.Path]::GetFullPath($stage)
        if ((Split-Path $resolved -Parent) -eq $temporary -and
            (Split-Path $resolved -Leaf) -match '^inbox-pull-[a-f0-9]{32}$' -and
            (Test-PlainBackupPath $resolved)) {
            Remove-Item -LiteralPath $resolved -Recurse -Force -ErrorAction SilentlyContinue
        }
    }
}

New-Item -ItemType Directory -Force -Path (Split-Path $LogFile) | Out-Null
Write-Log "=== pull start ==="

if ($InboxOnly) {
    # 单独重跑/验证 inbox 回拉，不走配置检查和 SSH
    exit (Import-InboxFromBackup $Tarball)
}

if (-not (Test-Path $ConfigFile)) {
    Write-Log "缺少配置：$ConfigFile（模板见 ops/sync-config.example.json）"
    exit 2
}
# 必须显式 -Encoding UTF8：PS 5.1 的 Get-Content 默认按 ANSI/GBK 解码，
# 无 BOM 的 UTF-8 配置会把「备份/云端」读成「澶囦唤/浜戠」——备份就被写进
# 一个乱码目录里，而正常目录看起来「停在 11-11」（2026-11-15 实测：
# 11-12~11-14 三份都写错了位置，恢复时差点漏掉最近三天）。
$cfg = Get-Content $ConfigFile -Raw -Encoding UTF8 | ConvertFrom-Json
$Key      = [string]$cfg.key
$SshHost  = [string]$cfg.host
$LocalDir = [string]$cfg.local_dir
$KeepDays = if ($cfg.keep_days) { [int]$cfg.keep_days } else { 30 }
if (-not $Key -or $SshHost -notmatch '^(?:[A-Za-z0-9_.-]+@)?[A-Za-z0-9][A-Za-z0-9.-]*$' -or
    -not $LocalDir -or -not [System.IO.Path]::IsPathRooted($LocalDir) -or $KeepDays -lt 1) {
    Write-Log "配置缺字段（host / key / local_dir）"
    exit 2
}

function Test-BackupDirAllowed([string]$Path) {
    # 备份包含 keys.json。拉进共享工作区或仓库会把凭证副本放进共享目录。
    $full = [System.IO.Path]::GetFullPath($Path)
    $shared = [System.IO.Path]::GetFullPath((Join-Path $env:USERPROFILE "Documents\ai"))
    $bans = @($Root, $shared)
    foreach ($ban in $bans) {
        if (-not $ban) { continue }
        $base = $ban.TrimEnd('\')
        $prefix = $base + '\'
        if ($full.Equals($base, [StringComparison]::OrdinalIgnoreCase) -or
            $full.StartsWith($prefix, [StringComparison]::OrdinalIgnoreCase)) {
            return $false
        }
    }
    return (Test-PlainBackupPath $full)
}

if (-not (Test-BackupDirAllowed $LocalDir)) {
    Write-Log "拒绝拉取：local_dir 在共享工作区或仓库内（$LocalDir）。备份含 keys.json，必须放到工作区外的受限目录。"
    exit 2
}

New-Item -ItemType Directory -Force -Path $LocalDir | Out-Null

$remote = & ssh -i $Key -o BatchMode=yes -o StrictHostKeyChecking=yes -o ConnectTimeout=10 $SshHost `
    "ls -1t /opt/backup/cloud-*.tgz 2>/dev/null | head -$MaxPull"
if ($LASTEXITCODE -ne 0) {
    Write-Log "ssh 失败（exit $LASTEXITCODE），跳过"
    exit 1
}

$remote = @($remote | ForEach-Object { "$_".Trim() } | Where-Object { $_ })
if (-not $remote.Count -or ($remote | Where-Object { $_ -notmatch '^/opt/backup/cloud-\d{8}-\d{6}\.tgz$' })) {
    Write-Log "备份清单为空或包含意外路径，本次停止"; exit 1
}
$hashLines = @(& ssh -i $Key -o BatchMode=yes -o StrictHostKeyChecking=yes -o ConnectTimeout=10 $SshHost `
    ("sha256sum -- " + ($remote -join " ")) 2>$null)
if ($LASTEXITCODE -ne 0) { Write-Log "无法取得云端备份校验值"; exit 1 }
$hashes = @{}
foreach ($line in $hashLines) {
    if ($line -match '^([a-f0-9]{64})\s+(/opt/backup/cloud-\d{8}-\d{6}\.tgz)$') { $hashes[$Matches[2]] = $Matches[1] }
}
if ($hashes.Count -ne $remote.Count) { Write-Log "备份清单校验值不全"; exit 1 }
$pulled = 0
foreach ($f in @($remote)) {
    $f = "$f".Trim()
    if (-not $f) { continue }
    $name = Split-Path $f -Leaf
    $dst = Join-Path $LocalDir $name
    if (Test-Path $dst) {
        if ((Test-BackupArchive $dst) -and (Get-BackupDigest $dst) -eq $hashes[$f]) { continue }
        # 上次 scp 中断留下的半包不能因为同名就永远跳过。
        Write-Log "已有文件校验失败，重新拉取：$name"
        # 新包完整落地前保留原件。
    }

    $part = Join-Path $LocalDir (".partial-" + $name)
    if (Test-Path $part) { Remove-Item -LiteralPath $part -Force -ErrorAction SilentlyContinue }
    & scp -i $Key -o BatchMode=yes -o StrictHostKeyChecking=yes -o ConnectTimeout=10 "${SshHost}:${f}" $part 2>$null
    if ($LASTEXITCODE -ne 0) {
        Write-Log "scp 失败：$name"
        Remove-Item -LiteralPath $part -Force -ErrorAction SilentlyContinue
        continue
    }
    if (-not (Test-BackupArchive $part) -or (Get-BackupDigest $part) -ne $hashes[$f]) {
        Write-Log "校验失败，删除半个文件：$name"
        Remove-Item -LiteralPath $part -Force -ErrorAction SilentlyContinue
        continue
    }
    if (-not (Test-PlainBackupPath $part) -or -not (Test-PlainBackupPath $dst)) { exit 1 }
    if (Test-Path -LiteralPath $dst) {
        [System.IO.File]::Replace($part, $dst, ($dst + ".damaged-" + [guid]::NewGuid().ToString("N")))
    } else {
        Move-Item -LiteralPath $part -Destination $dst -ErrorAction Stop
    }
    $size = [math]::Round((Get-Item $dst).Length / 1MB, 1)
    Write-Log "已拉取 $name（${size}MB）"
    $pulled++
}

# 在云端写「本地最近一次拉取成功」的时间戳：云端 healthcheck 用它判断异地副本
# 是否连续多天没人拉（本地不是常开，不能只看 offsite.state）。
# 最新一份没完整落地就不要更新：否则半包会被当成异地副本正常。
$newest = $null
foreach ($f in @($remote)) {
    $f = "$f".Trim()
    if ($f) { $newest = $f; break }
}
$stampOk = $false
if ($newest) {
    $newestLocal = Join-Path $LocalDir (Split-Path $newest -Leaf)
    if (Test-Path $newestLocal) {
        if ((Test-BackupArchive $newestLocal) -and (Get-BackupDigest $newestLocal) -eq $hashes[$newest]) { $stampOk = $true }
    }
}
if ($stampOk) {
    if (-not $SkipRetention) {
        Get-ChildItem -LiteralPath $LocalDir -Filter "cloud-*.tgz" -File |
            Where-Object { $_.Name -match '^cloud-\d{8}-\d{6}\.tgz$' -and $_.FullName -ne $newestLocal -and $_.LastWriteTime -lt (Get-Date).AddDays(-$KeepDays) } |
            ForEach-Object { Write-Log "清理过期 $($_.Name)"; Remove-Item -LiteralPath $_.FullName -Force }
    }
    $epoch = [DateTimeOffset]::UtcNow.ToUnixTimeSeconds()
    & ssh -i $Key -o BatchMode=yes -o StrictHostKeyChecking=yes -o ConnectTimeout=10 $SshHost `
        "echo $epoch > /opt/nonebot/ops/.local-pull-ts" 2>$null
    if ($LASTEXITCODE -ne 0) { Write-Log "写本地拉取时间戳失败（不影响本次备份）" }
    # 备份和时间戳都落地之后，再顺手把 inbox 解出来。放在最后：它的失败不影响上面任何一步。
    [void](Import-InboxFromBackup $newestLocal)
} else {
    Write-Log "最新备份未完整落地，不更新拉取时间戳"
}

$total = (Get-ChildItem $LocalDir -Filter "cloud-*.tgz" | Measure-Object).Count
Write-Log "=== pull done：新增 $pulled，本地共 $total 份 ==="
if (-not $stampOk) { exit 1 }
exit 0
