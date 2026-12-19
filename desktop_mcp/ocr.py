"""Optional OCR on screenshots via tesseract."""

from __future__ import annotations

import asyncio
import logging
import shutil

log = logging.getLogger("desktop-mcp.ocr")


async def ocr_png(png: bytes, lang: str | None = None) -> str:
    tool = shutil.which("tesseract")
    if not tool:
        raise RuntimeError("tesseract not installed; OCR unavailable")
    args = [tool, "stdin", "stdout", "-l", lang] if lang else [tool, "stdin", "stdout"]
    proc = await asyncio.create_subprocess_exec(
        *args, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL)
    out, _ = await proc.communicate(png)
    if proc.returncode != 0:
        raise RuntimeError(f"tesseract failed (exit {proc.returncode})")
    return out.decode(errors="replace").strip()
