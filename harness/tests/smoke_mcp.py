"""Actual MCP transport smoke test; run with the installed optional dependency."""
import asyncio
import json
import sys
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

async def main():
    params = StdioServerParameters(command=sys.executable, args=['-m', 'linkedin_harness.server'])
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            result = await session.list_tools()
            assert {t.name for t in result.tools} == {'audit_profile', 'lint_text', 'prepare_draft', 'suggest_activity', 'summarize_metrics'}
            audit = await session.call_tool('audit_profile', {'profile': {}})
            assert not audit.isError
            payload = audit.structuredContent or json.loads(audit.content[0].text)
            assert payload['score'] == 0
            blocked = await session.call_tool('prepare_draft', {'profile': {}, 'fact_ids': ['invented']})
            assert blocked.isError
            print('MCP stdio: 5 tools, audit result and fact rejection verified')

asyncio.run(main())
