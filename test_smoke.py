#!/usr/bin/env python3
"""Manual smoke test: exercises the backend without injecting input.

Run:  DESKTOPMCP_CONSENT_MODE=auto .venv/bin/desktop-mcp-runner test_smoke.py [path.png]
"""
import asyncio
import json
import sys
from pathlib import Path

from desktop_mcp.backend import get_backend


async def main():
    b = get_backend()
    print("backend:", b.name)

    mons = await b.monitors()
    print("monitors:", json.dumps([m.to_dict() for m in mons]))

    wins = await b.windows()
    print(f"windows ({len(wins)}):")
    for w in wins[:12]:
        print("  ", w.to_dict())

    aw = await b.active_window()
    print("active:", aw.label if aw else None)

    try:
        print("cursor:", await b.cursor_position())
    except Exception as e:
        print("cursor: ERROR", e)

    try:
        ds = await b.desktops()
        print("desktops:", json.dumps(ds))
    except Exception as e:
        print("desktops: ERROR", e)

    cap = await b.capture("workspace", include_cursor=True)
    out = Path(sys.argv[1] if len(sys.argv) > 1 else "/tmp/desktop-mcp-smoke.png")
    out.write_bytes(cap.png)
    print("workspace capture:", cap.meta, "->", out)

    if aw:
        wcap = await b.capture("window", window=aw.id)
        out2 = out.with_name("desktop-mcp-smoke-win.png")
        out2.write_bytes(wcap.png)
        print("window capture:", wcap.meta, "->", out2)

    area = await b.capture("area", region=(0, 0, 400, 300))
    print("area capture:", area.meta)

    inj = await b.get_injector()
    print("injector:", "ready (no input sent)" if inj else "unavailable")
    if inj:
        inj.close()

    try:
        from desktop_mcp.a11y import A11y
        a = A11y()
        apps = await a.list_apps()
        print(f"a11y apps: {len(apps)} e.g. {[x['name'] for x in apps[:6]]}")
    except Exception as e:
        print("a11y: ERROR", e)

    print("SMOKE DONE")


asyncio.run(main())
