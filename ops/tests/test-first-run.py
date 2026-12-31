"""用干净的源码入口、独立数据目录与假 HTTP 流模拟第一次使用和重启。"""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
from contextlib import closing

from harness import bootstrap, check, report, temp_root

CODE = bootstrap()
ROOT = temp_root("first-run-")
NB = ROOT / "nonebot"
CLI = NB / "adapters/console.py"
for file in ("adapters/console.py", "config.example.yaml", "personas/persona.example.json", "personas/stranger.json"):
    (NB / file).parent.mkdir(exist_ok=True, parents=True)
    shutil.copyfile(CODE / file, NB / file)

# 复用真实 LLM / Runner / SQLite，只替换 HTTP 传输。未指定运行根时先阻止误入生产路径。
SCRIPT = r"""
import httpx, json, os, sys, runpy
from pathlib import Path
cli = sys.argv.pop(1)
sys.argv[0] = cli
expected_root = Path(os.environ["EXPECTED_ROOT"]).resolve()
def guard(event, args):
    if event == "import" and args[0] == "app_core.paths":
        assert Path(os.environ["QQBOT_ROOT"]).resolve() == expected_root
    if event == "socket.connect" and args[1][0] not in {"127.0.0.1", "::1"}:
        raise AssertionError("offline")
sys.addaudithook(guard)
def handle(req):
    assert req.url.host == "chat.invalid"
    payload = json.loads(req.content)
    assert payload["stream"] is True and "thinking" not in payload
    msgs = payload["messages"]
    text = msgs[-1]["content"]
    if "临时中断" in text:
        return httpx.Response(401, text="should-never-be-logged")
    if "接上文" in text:
        assert any(m["role"] == "assistant" and "第一条答复" in m["content"] for m in msgs)
        content = "重启后接得上"
    else:
        content = "第一条答复"
    chunk = {"choices": [{"delta":{"content":content},"finish_reason":"stop"}]}
    return httpx.Response(200,text="data: "+json.dumps(chunk)+"\n\ndata: [DONE]\n\n")
real_client = httpx.AsyncClient
httpx.AsyncClient = lambda **kw: real_client(transport=httpx.MockTransport(handle), **kw)
runpy.run_path(cli, run_name="__main__")
"""


def run(*args, lines="", root=None, model_ready=False):
    env = dict(os.environ, PYTHONPATH=str(CODE), PYTHONIOENCODING="utf-8",
               EXPECTED_ROOT=str(root or ROOT))
    env.pop("QQBOT_ROOT", None)
    env.pop("QQBOT_EXTENSIONS_DIR", None)
    if root:
        env["QQBOT_ROOT"] = str(root)
    if model_ready:
        env["LOCAL_TEST_CREDENTIAL"] = "offline"
    else:
        env.pop("LOCAL_TEST_CREDENTIAL", None)
    return subprocess.run([sys.executable, "-B", "-c", SCRIPT, str(CLI), *args],
                          env=env, cwd=ROOT.parent, text=True, encoding="utf-8",
                          input=lines, capture_output=True, timeout=30)


def main():
    init = run("--init")
    persona = NB / "data/persona.json"
    cfg = NB / "config.yaml"
    check("全新目录初始化", init.returncode == 0 and persona.exists() and cfg.exists(), init.stderr)
    persona.write_text(json.dumps({"system_prompt": "自定义人格"}), encoding="utf-8")
    config = (
        "admin: {user_id: 'local'}\n"
        "llm: {protocol: openai_compatible, key_ref: 'env:LOCAL_TEST_CREDENTIAL', "
        "api: 'https://chat.invalid/chat', model: offline}\n"
        "extensions: {enabled: []}\n"
    )
    cfg.write_text(config, encoding="utf-8")
    again = run("--init")
    check("重复初始化保留主人配置和人格", again.returncode == 0 and cfg.read_text("utf-8") == config
          and json.loads(persona.read_text("utf-8"))["system_prompt"] == "自定义人格")
    first = run(lines="/ping\n/help\n没配好\n/quit\n")
    check("不依赖当前工作目录，零扩展有状态和帮助且缺密钥不退出",
          first.returncode == 0 and "session=private:local" in first.stdout
          and "pong" in first.stdout and "/forget" in first.stdout
          and "主模型凭证未配置" in first.stdout and "Traceback" not in first.stderr, first)
    chat = run(lines="临时中断\n你好\n/quit\n", model_ready=True)
    check("请求失败后终端可继续聊，服务端响应不进日志",
          chat.returncode == 0 and "第一条答复" in chat.stdout and "should-never-be-logged" not in chat.stderr
          and "Traceback" not in chat.stderr, chat)
    resumed = run(lines="接上文\n/quit\n", model_ready=True)
    check("第二个进程接续上一次对话", "重启后接得上" in resumed.stdout, resumed)
    with closing(sqlite3.connect(NB / "data/chat.db")) as db:
        rows = db.execute("SELECT content FROM messages ORDER BY id").fetchall()
    check("缺凭证和命令不进入历史，成功回复只记录一次",
          [r[0] for r in rows] == ["临时中断", "你好", "第一条答复", "接上文", "重启后接得上"], rows)
    other = ROOT / "alternate"
    run("--init", root=other)
    check("显式 QQBOT_ROOT 优先", (other / "nonebot/data/persona.json").is_file())
    cfg.write_text("admin: [\n  should-never-be-logged: [", encoding="utf-8")
    invalid = run(lines="你好\n")
    check("损坏配置不访问模型、不回显原文", invalid.returncode != 0 and "解析失败" in invalid.stderr
          and "should-never-be-logged" not in invalid.stderr and "Traceback" not in invalid.stderr, invalid)
    from app_core import config as settings
    for snippet in ("- broken", "llm: []", "tools: {require_approval: 'false'}",
                    "llm: {reply_deadline_seconds: .nan}", "extensions: {enabled: oops}"):
        try:
            settings.parse_config(snippet)
        except settings.ConfigError:
            check("配置错误被识别 " + snippet, True)
        else:
            check("配置错误未被识别 " + snippet, False)
    return report()


if __name__ == "__main__":
    raise SystemExit(main())
