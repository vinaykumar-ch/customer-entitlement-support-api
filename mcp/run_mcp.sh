#!/usr/bin/env bash
# Launches the Support Copilot MCP server over stdio for Claude Code / Claude Desktop.
#
# Stands in for what an MCP host does in production: obtain the signed-in USER's delegated token
# (OAuth + RFC 8693 token exchange: sub=user, act=support-copilot) and hand it to the server.
# PERSONA selects the demo user: support_agent (default), finance_analyst, cs_readonly.
set -euo pipefail
cd "$(dirname "$0")/.."
PERSONA="${PERSONA:-support_agent}"
export PLATFORM_USER_TOKEN="$(python3 scripts/mint_token.py --persona "$PERSONA" --agent support-copilot)"
exec docker compose run --rm -i -T -e PLATFORM_USER_TOKEN mcp
