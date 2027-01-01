"""用临时用户目录和内存中的 SSH/SCP 替身验证 PowerShell 日常拉取路径。"""
from __future__ import annotations

import hashlib
import io
import json
import os
import subprocess
import sys
import tarfile

from harness import OPS, check, report, temp_root


def main():
    if sys.platform != "win32":
        raise SystemExit("此项需要 Windows PowerShell 和 tar.exe")
    base = temp_root("sync-fixture-").resolve()
    shared = base / "Documents" / "ai"
    repo = shared / "bot"
    dst = shared / "_drafts" / "inbox"
    archives = base / "私有备份_ệ"
    ops = repo / "ops"
    ops.mkdir(parents=True)
    settings = repo / "备份"
    settings.mkdir()
    config = settings / "sync-config.json"
    config.write_text(json.dumps({"host": "test.invalid", "key": "fixture", "local_dir": str(archives)},
                                 ensure_ascii=False), encoding="utf-8")
    name = "cloud-20260101-000000.tgz"
    archive = base / name
    with tarfile.open(archive, "w:gz") as tf:
        for rel, data in (("./nonebot-data/inbox/中文便签.md", b"note"),
                          ("./nonebot-data/inbox/unicode_ệ.md", b"uni"),
                          ("./nonebot-data/inbox/assets/file", b"image"),
                          ("./qqbot-data/keys.json", b"must-stay-in-archive")):
            item = tarfile.TarInfo(rel)
            item.size = len(data)
            tf.addfile(item, io.BytesIO(data))
    content = (OPS / "sync-from-cloud.ps1").read_text("utf-8-sig")
    fake = r'''
function Get-FixtureBackupResponse {
    $global:LASTEXITCODE = 0
    $command = $args[-1]
    $remote = "/opt/backup/cloud-20260101-000000.tgz"
    if ($command -like 'ls *') { return $remote }
    if ($command -like 'sha256sum *') {
        $hash = $env:FIXTURE_HASH
        if ($env:FIXTURE_BAD) { $hash = '0' * 64 }
        return "$hash  $remote"
    }
    if ($command -like 'echo *') { [IO.File]::WriteAllText($env:FIXTURE_STAMP, "ok"); return }
    throw 'unexpected command'
}
function Copy-FixtureBackup {
    $global:LASTEXITCODE = 0
    [IO.File]::Copy($env:FIXTURE_ARCHIVE, $args[-1])
}
'''
    content = content.replace("& ssh ", "& Get-FixtureBackupResponse ").replace("& scp ", "& Copy-FixtureBackup ")
    assert "& ssh " not in content and "& scp " not in content
    script = ops / "sync-fixture.ps1"
    script.write_text(content.replace("$ErrorActionPreference =", fake + "\n$ErrorActionPreference =", 1),
                      encoding="utf-8-sig")
    stamp = base / "stamp"
    env = dict(os.environ, USERPROFILE=str(base), TEMP=str(base), TMP=str(base), FIXTURE_ARCHIVE=str(archive),
               FIXTURE_STAMP=str(stamp), FIXTURE_HASH=hashlib.sha256(archive.read_bytes()).hexdigest())

    def run(*options, bad=False):
        return subprocess.run(["powershell.exe", "-NonInteractive", "-NoProfile", "-File", str(script), *options],
                              env=dict(env, FIXTURE_BAD="1" if bad else ""), capture_output=True, cwd=base, timeout=45)

    result = run()
    note = dst / "中文便签.md"
    log_path = settings / "sync.log"
    log = log_path.read_text("utf-8-sig") if log_path.exists() else result.stderr.decode("gbk", "replace")
    check("正常计划拉取能识别 ./ 前缀、中文与非 ACP 路径、附件，且不回拉无关文件", result.returncode == 0 and
          stamp.exists() and note.exists() and (dst / "unicode_ệ.md").read_bytes() == b"uni"
          and (dst / "assets/file").read_bytes() == b"image"
          and not list(shared.rglob("keys.json")), " | ".join(log.splitlines()[-6:]))
    if not note.exists():
        return report()
    note.write_text("本地已改", encoding="utf-8")
    stamp.unlink(missing_ok=True)
    result = run("-InboxOnly", "-Tarball", str(archive))
    check("单独导入不覆盖已修改便签，不调用远端", result.returncode == 0
          and note.read_text("utf-8") == "本地已改" and not stamp.exists())
    result = run(bad=True)
    check("云端摘要不符时不更新成功时间、不破坏已有备份", result.returncode == 1 and not stamp.exists()
          and (archives / name).read_bytes() == archive.read_bytes())
    (archives / name).write_bytes(b"partial")
    result = run()
    check("同名半包能重新下载并校验后替换", result.returncode == 0 and stamp.exists()
          and (archives / name).read_bytes() == archive.read_bytes(),
          " | ".join(log_path.read_text("utf-8-sig").splitlines()[-6:]))
    return report()


if __name__ == "__main__":
    raise SystemExit(main())
