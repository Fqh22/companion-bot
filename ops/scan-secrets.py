"""提交前扫一遍有没有把密钥/真地址带进仓库。

用法：
    python ops/scan-secrets.py            # 扫当前 git 跟踪的文件
    python ops/scan-secrets.py --staged   # 只扫暂存区（适合挂 pre-commit）
    python ops/scan-secrets.py 路径...

退出码 1 表示发现问题。输出会遮住密钥中间部分，避免二次泄露。
"""
from __future__ import annotations

import re
import ipaddress
from pathlib import Path
import subprocess
import sys

# 每条规则：名字、正则、说明
RULES = [
    ("api-key", re.compile(r"sk-[A-Za-z0-9_-]{16,}"),
     "像 DeepSeek/OpenAI 的 API key"),
    ("private-key", re.compile(r"BEGIN [A-Z ]*PRIVATE KEY"),
     "私钥内容"),
    ("bearer", re.compile(r"Bearer\s+[A-Za-z0-9._-]{20,}"),
     "把 token 直接写在代码里"),
    ("public-ip", re.compile(r"\b(?:[1-9]\d{0,2}\.){3}[1-9]\d{0,2}\b"),
     "公网 IP（文档里请用 <SERVER_IP>）"),
    ("home-path", re.compile(r"[A-Za-z]:\\+Users\\+", re.I),
     "本地绝对路径（会带出用户名，文档里请用相对路径）"),
]

SKIP_SUFFIX = (".png", ".jpg", ".jpeg", ".gif", ".webp", ".pdf", ".ico", ".woff", ".woff2")


def is_reserved(ip: str) -> bool:
    try:
        addr = ipaddress.ip_address(ip)
        return addr.is_loopback or addr.is_link_local or addr.is_unspecified or any(
            addr in ipaddress.ip_network(net) for net in ("10.0.0.0/8", "192.168.0.0/16", "172.16.0.0/12"))
    except ValueError:
        return False


def files_from_git(staged: bool) -> list[str]:
    cmd = ["git", "diff", "--cached", "--name-only", "--diff-filter=ACMR", "-z"] if staged \
        else ["git", "ls-files", "-z"]
    raw = subprocess.check_output(cmd).decode("utf-8")
    return [x for x in raw.split("\0") if x and not x.lower().endswith(SKIP_SUFFIX)]


def check_file(path, data):
    bad = 0
    for no, line in enumerate(data.decode("utf-8", errors="ignore").splitlines(), 1):
        for name, rx, why in RULES:
            if any(name != "public-ip" or not is_reserved(m.group()) for m in rx.finditer(line)):
                bad += 1
                print(f"{path}:{no}  [{name}] {why}")
    return bad


def check(paths, ref=""):
    if not ref:
        return sum(check_file(p, Path(p).read_bytes()) for p in paths)
    # 扫描暂存区或发布提交本身，不能用工作区里另一份内容代替。
    cmd = ["git", "ls-files", "--stage", "-z"] if ref == ":" else ["git", "ls-tree", "-rz", ref]
    records = subprocess.check_output(cmd).decode("utf-8").split("\0")
    blobs = {}
    for record in filter(None, records):
        info, path = record.split("\t", 1)
        mode, key, stage = info.split()
        if ref != ":":
            if key != "blob":
                continue
            key = stage
        if not path.lower().endswith(SKIP_SUFFIX):
            blobs[path] = key
    if ref != ":":
        paths.extend(blobs)
    keys = [blobs[path] for path in paths]
    data = subprocess.check_output(["git", "cat-file", "--batch"], input="".join(k + "\n" for k in keys).encode())
    pos = bad = 0
    for path in paths:
        end = data.index(b"\n", pos)
        size = int(data[pos:end].split()[2])
        pos = end + 1
        bad += check_file(path, data[pos:pos + size])
        pos += size + 1
    return bad


def main() -> int:
    args = sys.argv[1:]
    staged = "--staged" in args
    ref = next((arg.partition("=")[2] for arg in args if arg.startswith("--ref=")), "")
    if ref and not re.fullmatch(r"[0-9a-f]{7,40}", ref):
        return 2
    try:
        paths = [] if ref else ([a for a in args if not a.startswith("--")] or files_from_git(staged))
        bad = check(paths, ":" if staged else ref)
    except (OSError, subprocess.CalledProcessError, KeyError, IndexError, ValueError):
        print("无法完整读取扫描输入。")
        return 2
    if bad:
        print(f"\n发现 {bad} 处可疑内容，先处理再提交。")
        return 1
    if not paths:
        # 没有 .git（zip 下载、某些 CI）时 files_from_git 返回空。
        # 扫 0 个文件却报"没问题"是最危险的假绿——宁可失败。
        print("没有可扫描的文件（不在 git 仓库？）；跳过扫描不等于安全。")
        return 2
    print(f"检查了 {len(paths)} 个文件，没发现问题。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
