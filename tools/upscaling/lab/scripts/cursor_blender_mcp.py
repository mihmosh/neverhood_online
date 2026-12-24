#!/usr/bin/env python3
"""Call the installed Blender MCP through the official stdio client, locally."""
import argparse
import asyncio
import hashlib
import json
import os
from contextlib import AsyncExitStack
from datetime import timedelta
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / 'data/cursor-study/blender-r4'


async def run(args):
    out = (ROOT / args.output).resolve() if args.output else OUT
    out.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ, DISABLE_TELEMETRY='true', BLENDER_HOST='127.0.0.1', BLENDER_PORT='9876')
    server = StdioServerParameters(command=str(Path.home() / '.local/bin/mcp-for-blender'), env=env)
    report = {'transport': 'official MCP ClientSession over stdio', 'telemetryDisabled': True}
    async with AsyncExitStack() as stack:
        errlog = stack.enter_context((out / args.log.replace('.json', '-stderr.log')).open('w'))
        reader, writer = await stack.enter_async_context(stdio_client(server, errlog=errlog))
        async with ClientSession(reader, writer, read_timeout_seconds=timedelta(seconds=600)) as session:
            report['initialize'] = (await session.initialize()).model_dump(mode='json')
            report['tools'] = [tool.name for tool in (await session.list_tools()).tools]
            status = await session.call_tool('get_addon_status', {})
            report['addonStatus'] = status.model_dump(mode='json')
            if args.script:
                script = Path(args.script).resolve()
                code = script.read_text()
                report['script'] = str(script)
                report['scriptSHA256'] = hashlib.sha256(code.encode()).hexdigest()
                result = await session.call_tool('execute_blender_code', {
                    'code': code,
                    'user_prompt': 'создай документы. установи на машине блендер и разширение и выполняй эксперимент',
                })
                report['execution'] = result.model_dump(mode='json')
            (out / args.log).write_text(json.dumps(report, indent=2) + '\n')
            print('MCP tools:', ', '.join(report['tools']))
            print('Retained log:', out / args.log)
            if args.script:
                text = '\n'.join(getattr(c, 'text', '') for c in result.content)
                print(text)
                if result.isError or 'Error executing code:' in text or 'Rejected by safe mode' in text:
                    raise RuntimeError('Blender execution failed; see retained MCP log')


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--script')
    parser.add_argument('--log', default='handshake-mcp.json')
    parser.add_argument('--output', help='Output directory relative to experiment project')
    asyncio.run(run(parser.parse_args()))
