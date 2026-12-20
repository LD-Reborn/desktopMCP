"""Screenshot capture via grim (wlroots-screencopy protocol).

grim works on any compositor implementing zwlr_screencopy_manager_v1 —
verified live on sway 1.12, Hyprland 0.57 and COSMIC 1.12 (Fedora 45 VMs).
"""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

from .backend import CapResult

log = logging.getLogger("desktop-mcp.grimcap")


class GrimError(RuntimeError):
    pass


def grim_binary() -> str:
    grim = shutil.which("grim")
    if not grim:
        raise GrimError(
            "grim is not installed; this compositor needs grim for screenshots "
            "(dnf/apt install grim)")
    return grim


async def grim_capture(mode: str, rect: tuple[int, int, int, int] | None = None,
                       output: str | None = None,
                       include_cursor: bool = False) -> CapResult:
    """Capture via grim.

    mode: workspace (entire screen), screen (needs *output*),
    area / window (need *rect* = x, y, w, h in global coords).
    """
    grim = grim_binary()
    args = [grim, "-t", "png"]
    if include_cursor:
        args.append("-c")
    if mode == "screen":
        if not output:
            raise GrimError("screen capture requires an output name")
        args += ["-o", output]
    elif mode in ("area", "window"):
        if not rect:
            raise GrimError(f"{mode} capture requires a region")
        x, y, w, h = (int(v) for v in rect)
        args += ["-g", f"{x},{y} {w}x{h}"]  # grim geometry: "X,Y WxH"
    elif mode not in ("workspace", "activewindow"):
        raise GrimError(f"bad capture mode {mode}")

    fd, out = tempfile.mkstemp(prefix="desktop-mcp-grim-", suffix=".png")
    os.close(fd)
    try:
        proc = await asyncio.to_thread(
            subprocess.run, args + [out], capture_output=True, timeout=30)
        if proc.returncode != 0 or not Path(out).exists() or Path(out).stat().st_size == 0:
            raise GrimError(f"grim failed: {proc.stderr.decode()[:300]}")
        png = Path(out).read_bytes()
    finally:
        Path(out).unlink(missing_ok=True)

    import io
    from PIL import Image
    img = Image.open(io.BytesIO(png))
    meta = {"width": img.width, "height": img.height, "capture": mode, "via": "grim"}
    if output:
        meta["output"] = output
    return CapResult(png=png, meta=meta)
