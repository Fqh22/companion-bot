"""只使用临时安装目录，检查无网络预检、聊天健康、暂存区扫描。"""
from __future__ import annotations

import json
import os
import runpy
import shutil
import sqlite3
import subprocess
import sys
from contextlib import closing

from harness import OPS, check, report, temp_root


def main():
    root = temp_root("operational-")
    nb = root / "nonebot"
    data = nb / "data"
    data.mkdir(parents=True)
    cfg = nb / "config.yaml"
    private = "test-never-print-this-value"
    (data / "persona.json").write_text(json.dumps({"system_prompt": private}), encoding="utf-8")
    valid = ("admin: {user_id: '42'}\n"
             "llm: {protocol: openai_compatible, key_ref: 'env:OFFLINE_LOCAL', "
             "api: 'https://mock.invalid/v1/chat/completions', model: offline}\n"
             "extensions: {enabled: []}\n")
    cfg.write_text(valid, encoding="utf-8")

    def inspect(*args, credential=True):
        env = dict(os.environ, OFFLINE_LOCAL=private if credential else "")
        result = subprocess.run([sys.executable, "-B", str(OPS / "check-runtime.py"), "--root", str(root), *args],
                                capture_output=True, env=env, timeout=20, text=True, encoding="utf-8")
        assert private not in result.stdout + result.stderr
        return result

    ok = inspect()
    check("本地未开始聊天也能预检，且不创建数据库",
          ok.returncode == 0 and "WARN" not in ok.stdout and not (data / "chat.db").exists(), ok.stdout)
    check("云端接管拒绝丢失的聊天库", inspect("--cloud").returncode != 0)
    check("主模型凭证缺失能在发布前发现", "主模型凭证未配置" in inspect(credential=False).stdout)
    cfg.write_text(valid.replace("enabled: []", "enabled: [md_memory]"), encoding="utf-8")
    check("启用记忆整理时才提示独立总结凭证", "总结模型" in inspect().stdout)
    cfg.write_text(valid.replace("enabled: []", "enabled: [media]") + "tts: {provider: breeze}\n", encoding="utf-8")
    breeze_missing = inspect()
    check("breeze 缺 breeze_voice 返回 WARN 且退出码为 0",
          breeze_missing.returncode == 0 and "WARN" in breeze_missing.stdout and "breeze_voice" in breeze_missing.stdout,
          breeze_missing.stdout)
    cfg.write_text(valid.replace("enabled: []", "enabled: [media]") + "tts: {provider: breeze, breeze_voice: v_test}\n", encoding="utf-8")
    breeze_ok = inspect()
    check("breeze 填上 breeze_voice 后告警消失",
          breeze_ok.returncode == 0 and "breeze_voice" not in breeze_ok.stdout, breeze_ok.stdout)
    cfg.write_text(valid.replace("enabled: []", "enabled: [media]") + "tts: {provider: minimax}\n", encoding="utf-8")
    mm_missing = inspect()
    check("minimax 缺 minimax_voice 返回 WARN 且退出码为 0",
          mm_missing.returncode == 0 and "WARN" in mm_missing.stdout and "minimax_voice" in mm_missing.stdout,
          mm_missing.stdout)
    cfg.write_text(valid.replace("enabled: []", "enabled: [media]") + "tts: {provider: minimax, minimax_voice: v_mm}\n", encoding="utf-8")
    mm_ok = inspect()
    check("minimax 填上 minimax_voice 后告警消失",
          mm_ok.returncode == 0 and "minimax_voice" not in mm_ok.stdout, mm_ok.stdout)
    cfg.write_text("admin: [" + private, encoding="utf-8")
    check("配置损坏不打印原文", inspect().returncode != 0)
    cfg.write_text(valid.replace("enabled: []", "enabled: [missing_plugin]"), encoding="utf-8")
    check("缺失扩展入口会阻止接管", inspect().returncode != 0)
    cfg.write_text(valid, encoding="utf-8")
    health = runpy.run_path(str(OPS / "chat-health.py"))
    waiting = health["waiting"]
    now = 2_000_000.0
    with closing(sqlite3.connect(data / "chat.db")) as db:
        db.executescript("""
            create table messages(id integer primary key, session text, role text, content text, ts real);
            create table staged_inbound(received_at real);
            insert into messages values (1,'private:a','user','a',1998800);
            insert into messages values (2,'private:b','assistant','b',1999970);
        """)
        check("访客新回复不掩盖本人积压，旧信不挂住发布",
              waiting(data, now, deploy=False) == 1200 and waiting(data, now, deploy=True) is None)
        db.execute("insert into messages values (3,'private:a','assistant','answer',1999990)")
        db.execute("insert into messages values (4,'private:c','user','[文件未读取]',1999995)")
        db.commit()
        check("已回复和明确拒收的文件不算未答", waiting(data, now, deploy=False) is None)
        db.execute("insert into staged_inbound values (1999997)")
        db.commit()
        check("连发合并期间阻止切换", waiting(data, now, deploy=True) == 3)
    check("云端有可读写的会话库可接管", inspect("--cloud").returncode == 0)
    accepted = health["accepted"]
    check("OneBot 以业务回执为准", accepted(json.loads('{ "status": "ok", "retcode": 0 }'))
          and not accepted({"status": "failed", "retcode": 0}) and not accepted({"retcode": 100})
          and not accepted({"retcode": False}) and not accepted([]))
    if shutil.which("git"):
        repo = root / "repo"
        repo.mkdir()
        path = repo / "中文示例.md"
        path.write_text("Bearer " + "z" * 30, encoding="utf-8")
        # 避免继承调用方 Git 钩子的索引或工作树路径。
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        subprocess.run(["git", "init", "-q"], env=env, cwd=repo, check=True)
        subprocess.run(["git", "add", "--", path.name], env=env, cwd=repo, check=True)
        path.write_text("已改掉", encoding="utf-8")
        scan = subprocess.run([sys.executable, str(OPS / "scan-secrets.py"), "--staged"],
                              env=env, cwd=repo, capture_output=True, text=True, encoding="utf-8", timeout=15)
        check("扫描中文路径的已暂存版本，告警不回显命中片段",
              scan.returncode == 1 and path.name in scan.stdout and "zzz" not in scan.stdout, scan.stdout)
    return report()


if __name__ == "__main__":
    raise SystemExit(main())
