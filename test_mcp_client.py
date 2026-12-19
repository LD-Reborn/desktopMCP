#!/usr/bin/env python3
"""End-to-end MCP client test: spawn the server over stdio, call tools."""
import asyncio
import base64
import io
import json
import os
import sys

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

HERE = os.path.dirname(os.path.abspath(__file__))


def text_of(res) -> str:
    out = []
    for c in res.content:
        if c.type == "text":
            out.append(c.text)
        elif c.type == "image":
            out.append(f"<image {len(c.data)} b64chars mime={c.mimeType}>")
    return "\n".join(out)


async def main():
    env = dict(os.environ)
    env["DESKTOPMCP_CONSENT_MODE"] = "auto"
    env["DESKTOPMCP_DEFAULT_MINUTES"] = "10"
    params = StdioServerParameters(
        command=os.path.join(HERE, ".venv/bin/desktop-mcp-runner"),
        args=[os.path.join(HERE, "server.py")],
        env=env,
    )
    async with stdio_client(params) as (r, w):
        async with ClientSession(r, w) as s:
            await s.initialize()
            tools = await s.list_tools()
            names = sorted(t.name for t in tools.tools)
            print(f"tools ({len(names)}):", ", ".join(names))

            for call, args in [
                ("desktop_info", {}),
                ("list_monitors", {}),
                ("consent_status", {}),
                ("mouse_position", {}),
                ("list_windows", {}),
                ("a11y_list_apps", {}),
                ("desktops_list", {}),
            ]:
                res = await s.call_tool(call, args)
                t = text_of(res)
                print(f"\n== {call}: {t[:300]}{'…' if len(t) > 300 else ''}")

            res = await s.call_tool("screenshot", {"scope": "area", "region": [0, 0, 600, 400],
                                                   "reason": "integration test"})
            img = next(c for c in res.content if c.type == "image")
            png = base64.b64decode(img.data)
            from PIL import Image
            im = Image.open(io.BytesIO(png))
            print(f"\nscreenshot area: {im.size} PNG {len(png)}B, "
                  f"meta={res.content[1].text[:80]!r}")

            # NOTE: deliberately NO input-injecting tools here: they would
            # disturb the user's live desktop. Injection was tested earlier
            # against the consent dialog itself.
            res = await s.call_tool("a11y_find", {"app_name": "Kate", "role": "frame",
                                                  "reason": "integration test"})
            print("a11y_find kate frames:", text_of(res)[:200])

    print("\nMCP E2E DONE")


asyncio.run(main())
