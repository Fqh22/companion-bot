"""Opt-in MCP bridge (stdio / SSE / Streamable HTTP). Only configured tools can be registered."""
from extensions.mcp_connector import client


def setup(ctx):
    def handler(name):
        async def call(core, args):
            # Write admission is handled by the extension tool executor.
            from app_core.extensions import approved_call
            return await client.call(name, args, approved=approved_call.get())
        return call

    for name, spec, meta in client.tool_specs():
        fields = spec["function"]
        ctx.add_tool(name, fields["description"], fields["parameters"], handler(name),
                     read_only=meta["read_only"], require_approval=client.requires_approval(name))
    ctx.add_hook("shutdown", lambda view: client.close_all())
