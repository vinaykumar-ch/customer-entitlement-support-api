"""End-to-end smoke test of the MCP server over the REAL stdio transport (no LLM involved).

Spawns `support_copilot_server.py` as a subprocess exactly like Claude Code / Desktop does, performs
the MCP handshake, lists tools and calls them against the RUNNING platform API.

    make run && make mcp-smoke
"""
import asyncio
import json
import os
import sys
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

SERVER = Path(__file__).resolve().parents[1] / "support_copilot_server.py"


def show(label: str, result) -> dict:
    text = result.content[0].text
    data = json.loads(text)
    print(f"\n--- {label} ({len(text)} chars)\n{json.dumps(data, indent=1)[:1500]}")
    return data


async def main() -> int:
    params = StdioServerParameters(command=sys.executable, args=[str(SERVER)], env=dict(os.environ))
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            init = await session.initialize()
            print(f"connected: {init.serverInfo.name}")
            tools = (await session.list_tools()).tools
            print("tools:", ", ".join(sorted(t.name for t in tools)))

            golden = show("search_cases (golden question)", await session.call_tool("search_cases", {
                "priority": ["P1"], "customer_tier": ["Platinum"], "min_age_hours": 48, "renewal_within_days": 90}))
            ids = sorted(c["case_id"] for c in golden.get("results", []))
            show("get_customer_summary ACC-007", await session.call_tool("get_customer_summary", {"account_id": "ACC-007"}))
            preview = show("add_case_comment (phase 1: preview only, nothing written)", await session.call_tool(
                "add_case_comment", {"case_id": "CS-10231", "body": "smoke test - preview only"}))

            ok = ids == ["CS-10231", "CS-10240"] and "confirmation_token" in json.dumps(preview)
            print(f"\nRESULT: {'PASS' if ok else 'FAIL'}  golden={ids}")
            return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
