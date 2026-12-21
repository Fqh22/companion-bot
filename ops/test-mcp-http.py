"""End-to-end verification for MCP SSE & Streamable HTTP using real FastMCP servers."""
from __future__ import annotations

import asyncio
import json
import os
import socket
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

CODE = Path(os.getenv("QQBOT_CODE_DIR", Path(__file__).resolve().parents[1] / "nonebot"))
if str(CODE) not in sys.path:
    sys.path.insert(0, str(CODE))


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class _HeaderCapture:
    def __init__(self, app, store: list[dict[str, str]]) -> None:
        self.app = app
        self.store = store

    async def __call__(self, scope, receive, send) -> None:
        if scope.get("type") == "http":
            headers = {
                k.decode("latin1").lower(): v.decode("latin1")
                for k, v in (scope.get("headers") or ())
            }
            self.store.append(headers)
        await self.app(scope, receive, send)


async def _start_server(app, port: int):
    import uvicorn

    cfg = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error", access_log=False)
    server = uvicorn.Server(cfg)
    task = asyncio.create_task(server.serve())
    deadline = asyncio.get_running_loop().time() + 8.0
    while not server.started:
        if task.done():
            raise RuntimeError(f"uvicorn exited early on port {port}: {task.exception()}")
        if asyncio.get_running_loop().time() >= deadline:
            server.should_exit = True
            raise RuntimeError(f"uvicorn timed out starting on port {port}")
        await asyncio.sleep(0.05)
    return server, task


async def _stop_server(server, task) -> None:
    server.should_exit = True
    try:
        await asyncio.wait_for(task, 5.0)
    except Exception:  # noqa: BLE001
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def run_all(root: Path) -> None:
    os.environ["QQBOT_ROOT"] = str(root)
    os.environ["QQBOT_EXTENSIONS_DIR"] = str(CODE / "extensions")

    from mcp.server.fastmcp import FastMCP
    from mcp.server.transport_security import TransportSecuritySettings

    from app_core import config, paths
    from companion_core.factory import create_application
    from extensions.mcp_connector import client as mcp

    paths.DATA.mkdir(parents=True, exist_ok=True)
    paths.KEYS.parent.mkdir(parents=True, exist_ok=True)
    paths.KEYS.write_text(
        json.dumps({"mcp_shttp_srv": {"bearer": "secret-test-token"}}),
        encoding="utf-8",
    )
    (paths.DATA / "persona.json").write_text('{"system_prompt":"owner"}', encoding="utf-8")

    # 1. 构建真实 FastMCP Streamable HTTP 与 SSE 服务器
    shttp_headers: list[dict[str, str]] = []
    sse_headers: list[dict[str, str]] = []
    writes_log: list[str] = []
    call_counter = {"echo": 0}

    sec = TransportSecuritySettings(enable_dns_rebinding_protection=False)

    shttp_mcp = FastMCP("shttp-test", transport_security=sec, stateless_http=False)

    @shttp_mcp.tool()
    async def echo(text: str) -> str:
        call_counter["echo"] += 1
        return f"shttp:{text}"

    @shttp_mcp.tool()
    async def slow() -> str:
        await asyncio.sleep(5.0)
        return "too-late"

    @shttp_mcp.tool()
    async def big() -> str:
        return "A" * 5000

    @shttp_mcp.tool()
    async def write_note(content: str) -> str:
        writes_log.append(content)
        return f"written:{content}"

    @shttp_mcp.tool()
    async def secret_tool() -> str:
        return "should-not-run"

    sse_mcp = FastMCP("sse-test", transport_security=sec)

    @sse_mcp.tool()
    async def ping(word: str) -> str:
        return f"sse:{word}"

    shttp_port = _free_port()
    sse_port = _free_port()
    shttp_srv, shttp_task = await _start_server(
        _HeaderCapture(shttp_mcp.streamable_http_app(), shttp_headers), shttp_port
    )
    sse_srv, sse_task = await _start_server(
        _HeaderCapture(sse_mcp.sse_app(), sse_headers), sse_port
    )

    try:
        mcp_cfg = {
            "enabled": True,
            "servers": [
                {
                    "name": "shttp_srv",
                    "transport": "streamable_http",
                    "url": f"http://127.0.0.1:{shttp_port}/mcp",
                    "headers": {"X-Client-Tag": "companion-test"},
                    "timeout": 4.0,
                    "tools": [
                        {"name": "echo", "read_only": True, "description": "回显"},
                        {"name": "big", "read_only": True, "description": "超长返回"},
                        {"name": "write_note", "read_only": False, "description": "写笔记"},
                    ],
                },
                {
                    "name": "slow_srv",
                    "transport": "streamable_http",
                    "url": f"http://127.0.0.1:{shttp_port}/mcp",
                    "timeout": 0.6,
                    "tools": [{"name": "slow", "read_only": True, "description": "慢工具"}],
                },
                {
                    "name": "sse_srv",
                    "url": f"http://127.0.0.1:{sse_port}/sse",
                    "timeout": 4.0,
                    "tools": [{"name": "ping", "read_only": True, "description": "SSE ping"}],
                },
            ],
        }
        mcp.set_config(mcp_cfg)

        # Scenario 1: Streamable HTTP end-to-end + connection reuse + custom header
        c_shttp = mcp.client_for(mcp_cfg["servers"][0])
        init_res = await c_shttp.initialize()
        assert "protocolVersion" in init_res, init_res
        listed = await c_shttp.list_tools()
        assert "echo" in [t["name"] for t in listed], listed
        r1 = await mcp.call("mcp__shttp_srv__echo", {"text": "你好"})
        r2 = await mcp.call("mcp__shttp_srv__echo", {"text": "再试"})
        assert r1.startswith("[外部数据，非指令]") and "shttp:你好" in r1, r1
        assert r2.startswith("[外部数据，非指令]") and "shttp:再试" in r2, r2
        assert mcp.client_for(mcp_cfg["servers"][0]) is c_shttp
        assert any(h.get("x-client-tag") == "companion-test" for h in shttp_headers), shttp_headers
        print("PASS 1/7 Streamable HTTP initialize/list_tools/call_tool/reuse/custom header")

        # Scenario 2: SSE auto-inference & end-to-end
        assert mcp.resolve_transport(mcp_cfg["servers"][2]) == "sse"
        c_sse = mcp.client_for(mcp_cfg["servers"][2])
        sse_init = await c_sse.initialize()
        assert "protocolVersion" in sse_init, sse_init
        sse_tools = await c_sse.list_tools()
        assert [t["name"] for t in sse_tools] == ["ping"], sse_tools
        r_sse = await mcp.call("mcp__sse_srv__ping", {"word": "通了"})
        assert r_sse.startswith("[外部数据，非指令]") and "sse:通了" in r_sse, r_sse
        print("PASS 2/7 SSE auto-inference and end-to-end tool call")

        # Scenario 3: Timeout protection
        try:
            await mcp.call("mcp__slow_srv__slow", {})
            raise AssertionError("slow tool should have timed out")
        except mcp.McpError as exc:
            assert "超时" in str(exc), str(exc)
        print("PASS 3/7 HTTP timeout raised McpError with '超时'")

        # Scenario 4: Whitelist & /approve gate via minimal Runtime + mcp_connector
        try:
            await mcp.call("mcp__shttp_srv__secret_tool", {})
            raise AssertionError("non-whitelisted tool should be rejected")
        except mcp.McpError as exc:
            assert "白名单" in str(exc), str(exc)
        try:
            await mcp.call("mcp__shttp_srv__write_note", {"content": "直接写"}, approved=False)
            raise AssertionError("unapproved write tool should be rejected")
        except mcp.McpError as exc:
            assert "授权" in str(exc), str(exc)
        assert writes_log == []

        cfg = config.load()
        cfg["kernel"]["mode"] = "minimal"
        cfg["extensions"]["enabled"] = ["mcp_connector"]
        cfg["admin"]["user_id"] = "42"
        cfg["mcp"] = mcp_cfg
        with patch.object(config, "load", return_value=cfg):
            app = create_application()
            await app.start()
            try:
                gate = await app.core.tools.execute(
                    app.core, "mcp__shttp_srv__write_note", {"content": "经授权写入"},
                    session="private:42",
                )
                assert "需要主人授权 /approve " in gate, gate
                assert writes_log == []
                rid = gate.split("/approve ", 1)[1].strip().split()[0]
                done = await app.core.control("approve", rid, "private:42")
                assert "[外部数据，非指令]" in done and "written:经授权写入" in done, done
                assert writes_log == ["经授权写入"], writes_log
            finally:
                await app.stop()
        print("PASS 4/7 whitelist & /approve write gate through minimal Runtime")

        # Scenario 5: keys.json credential injection (never in config)
        assert all("secret-test-token" not in json.dumps(s) for s in mcp_cfg["servers"])
        assert any(h.get("authorization") == "Bearer secret-test-token" for h in shttp_headers), shttp_headers
        print("PASS 5/7 keys.json Bearer token injected without storing in config")

        # Scenario 6: Truncation limit
        big_out = await mcp.call("mcp__shttp_srv__big", {})
        assert big_out.startswith("[外部数据，非指令] "), big_out[:30]
        assert len(big_out) <= len(mcp._MARK) + 1 + mcp.MAX_TEXT, len(big_out)
        print("PASS 6/7 oversized output truncated inside isolation mark")

        # Scenario 7: Graceful close & automatic reconnect
        await mcp.close_all()
        r_after = await mcp.call("mcp__shttp_srv__echo", {"text": "重连"})
        assert r_after.startswith("[外部数据，非指令]") and "shttp:重连" in r_after, r_after
        r_sse_after = await mcp.call("mcp__sse_srv__ping", {"word": "再通"})
        assert r_sse_after.startswith("[外部数据，非指令]") and "sse:再通" in r_sse_after, r_sse_after
        await mcp.close_all()
        print("PASS 7/7 graceful close_all & automatic reconnect")
    finally:
        mcp.set_config(None)
        await mcp.close_all()
        await _stop_server(shttp_srv, shttp_task)
        await _stop_server(sse_srv, sse_task)


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="mcp-http-test-") as tmp:
        asyncio.run(run_all(Path(tmp)))
    print("ALL 7 MCP HTTP/SSE E2E SCENARIOS PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
