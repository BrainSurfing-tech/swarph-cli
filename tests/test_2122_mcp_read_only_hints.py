"""Card #2122: tools/list tells a host which swarph tools only read.

Every tool is decided here by the calls it makes, not by its name. A new tool turns the
first test red until it stands in one of the three sets.
"""
import asyncio
import os
import sys

import pytest

pytest.importorskip("mcp.server.fastmcp")

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

# No network, nothing written: a parsed argument, local files, or a mode=ro index.
READS_LOCAL = {
    "swarph_add",  # refuses every install since #1261; it only parses the URI
    "swarph_describe", "swarph_codegraph_query", "swarph_timeline_navigate",
    "swarph_skill_list", "swarph_skill_get",
}
# Ask a server, mark nothing read, move no cursor.
READS_REMOTE = {"swarph_search", "swarph_memory_navigate", "swarph_dm_unread", "swarph_dm_thread"}
WRITES = {
    "swarph_dm_send", "swarph_dm_reply", "swarph_card_say", "swarph_ask_commander",
    "swarph_dm_ack", "swarph_dm_mark_read_old",  # the latter with dry_run=False
}

# The 1.2 to 1.6 SDKs: FastMCP.tool takes a name and a description, and there is no ToolAnnotations.
_OLD_SDK_SERVER = """
import mcp.types
from mcp.server.fastmcp import FastMCP
del mcp.types.ToolAnnotations
tool = FastMCP.tool
FastMCP.tool = lambda self, name=None, description=None: tool(self, name=name, description=description)
from swarph_cli.commands.mcp_server import run_mcp_server
raise SystemExit(run_mcp_server([]))
"""


def _served_hints(*python_args):
    """{tool name: its hints or None}, from the tools/list answer of a real stdio server."""
    async def ask():
        server = StdioServerParameters(command=sys.executable, args=list(python_args), env=dict(os.environ))
        async with stdio_client(server) as streams, ClientSession(*streams) as session:
            await session.initialize()
            return (await session.list_tools()).tools
    tools = asyncio.run(asyncio.wait_for(ask(), 60))
    return {t.name: t.annotations and t.annotations.model_dump(exclude_none=True) for t in tools}


def test_the_running_server_marks_exactly_the_tools_that_only_read():
    assert _served_hints("-m", "swarph_cli", "mcp-server") == {
        **dict.fromkeys(READS_LOCAL, {"readOnlyHint": True, "idempotentHint": True, "openWorldHint": False}),
        **dict.fromkeys(READS_REMOTE, {"readOnlyHint": True}),
        **dict.fromkeys(WRITES, None),
    }


def test_an_sdk_without_annotations_still_serves_every_tool():
    assert _served_hints("-c", _OLD_SDK_SERVER) == dict.fromkeys(READS_LOCAL | READS_REMOTE | WRITES)
