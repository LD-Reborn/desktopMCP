"""COSMIC (System76 cosmic-comp) backend — partial, honest about gaps.

Measured on COSMIC 1.12 (Fedora 45 VM): cosmic-comp implements
zwlr_screencopy (grim works!) but exposes no CLI/IPC window API comparable
to swaymsg/hyprctl yet. Monitors come from `cosmic output` (if present) or
wlr-randr. Window management raises a clear not-supported error; uinput and
AT-SPI cover input + app interaction meanwhile.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import subprocess

from .backend import Backend, CapResult, Monitor, NotSupportedError, WinInfo
from .grimcap import grim_capture
from .uinput import Injector, uinput_available

log = logging.getLogger("desktop-mcp.cosmic")


class CosmicError(RuntimeError):
    pass


_NOT_SUPPORTED = (
    "cosmic-comp 1.12 exposes no public window API (no swaymsg/hyprctl "
    "equivalent found in the Fedora packages). Capture, monitors, uinput "
    "input and AT-SPI work; window enumeration/management would need a "
    "cosmic-ipc protocol implementation.")


class CosmicBackend(Backend):
    name = "cosmic"

    def __init__(self) -> None:
        self._injector: Injector | None = None
        self._injector_lock = asyncio.Lock()

    # ---------------- monitors ----------------

    async def _run(self, args: list[str], timeout: int = 10) -> str:
        proc = await asyncio.to_thread(subprocess.run, args,
                                       capture_output=True, timeout=timeout)
        if proc.returncode != 0:
            raise CosmicError(f"{args[0]} failed: {proc.stderr.decode()[:200]}")
        return proc.stdout.decode()

    async def monitors(self) -> list[Monitor]:
        if shutil.which("cosmic"):
            try:
                out = await self._run(["cosmic", "output", "list", "--json"])
                data = json.loads(out)
                mons = []
                for o in data:
                    pos = o.get("location") or o.get("pos") or {"x": 0, "y": 0}
                    size = o.get("mode") or {}
                    mons.append(Monitor(
                        name=o.get("name", "?"),
                        model=o.get("make") or o.get("model"),
                        x=int(pos.get("x", 0)), y=int(pos.get("y", 0)),
                        width=int(size.get("width") or o.get("width") or 0),
                        height=int(size.get("height") or o.get("height") or 0),
                        scale=float(o.get("scale") or 1.0),
                        primary=bool(o.get("primary")),
                        enabled=True))
                if mons and all(m.width for m in mons):
                    if not any(m.primary for m in mons):
                        mons[0].primary = True
                    return mons
            except (CosmicError, json.JSONDecodeError, KeyError, TypeError, ValueError):
                pass
        if shutil.which("cosmic-randr"):
            try:
                out = await self._run(["cosmic-randr", "list"])
                return self._parse_cosmic_randr(out)
            except CosmicError:
                pass
        if shutil.which("wlr-randr"):
            out = await self._run(["wlr-randr"])
            return self._parse_wlr_randr(out)
        # last resort: one monitor spanning the grim workspace capture
        cap = await grim_capture("workspace")
        return [Monitor(name="screen0", model=None, x=0, y=0,
                        width=cap.meta["width"], height=cap.meta["height"],
                        primary=True)]

    @staticmethod
    def _parse_cosmic_randr(out: str) -> list[Monitor]:
        """`cosmic-randr list` (COSMIC 1.x): one block per output, e.g.

        Virtual-1 (enabled)
          Make: Red Hat, Inc.
          Model: QEMU Monitor
          Position: 0,0
          Scale: 100%
          Mode: 1280x800 @ 50.00Hz (preferred)
        """
        out = re.sub(r"\x1b\[[0-9;]*m", "", out)  # cosmic-randr colorizes
        mons: list[Monitor] = []
        cur: dict | None = None
        def flush():
            if cur and cur.get("w"):
                mons.append(Monitor(
                    name=cur["name"], model=cur.get("model"),
                    x=cur.get("x", 0), y=cur.get("y", 0),
                    width=cur["w"], height=cur["h"],
                    scale=cur.get("scale", 1.0),
                    primary=(len(mons) == 0),
                    enabled=cur.get("enabled", True)))
        for line in out.splitlines():
            m = re.match(r"^(\S+)(\s+\((.*)\))?\s*$", line)
            if m and not line.startswith((" ", "\t")):
                flush()
                cur = {"name": m.group(1),
                       "enabled": "disabled" not in (m.group(3) or "")}
                continue
            if cur is None:
                continue
            s = line.strip()
            mm = re.match(r"Make:\s*(.+)$", s)
            if mm:
                cur["make"] = mm.group(1).strip()
            mm = re.match(r"Model:\s*(.+)$", s)
            if mm:
                cur["model"] = mm.group(1).strip()
            mm = re.match(r"Position:\s*(-?\d+),(-?\d+)", s)
            if mm:
                cur["x"], cur["y"] = int(mm.group(1)), int(mm.group(2))
            mm = re.match(r"Scale:\s*(\d+(?:\.\d+)?)%?", s)
            if mm:
                sc = float(mm.group(1))
                cur["scale"] = sc / 100 if sc > 4 else sc
            mm = re.match(r"(\d+)x(\d+)\s*@", s)
            if mm:  # mode list entries: "1280x800 @ 74.994 Hz (current)"
                if "(current)" in s or (not cur.get("w")
                                        and "(preferred)" in s):
                    cur["w"], cur["h"] = int(mm.group(1)), int(mm.group(2))
        flush()
        if not mons:
            raise CosmicError("cosmic-randr output unparsed")
        return mons

    @staticmethod
    def _parse_wlr_randr(out: str) -> list[Monitor]:
        mons: list[Monitor] = []
        cur: dict | None = None
        for line in out.splitlines():
            m = re.match(r"^(\S+)(?:\s+-\s+(\d+x\d+)(@[\d.]+)?)?", line)
            if m and not line.startswith((" ", "\t")):
                if cur:
                    mons.append(cur)
                cur = {"name": m.group(1), "w": 0, "h": 0, "x": 0, "y": 0,
                       "scale": 1.0}
                if m.group(2):
                    cur["w"], cur["h"] = (int(v) for v in m.group(2).split("x"))
                continue
            if cur is None:
                continue
            mm = re.search(r"pos:\s*(\d+),(\d+)", line)
            if mm:
                cur["x"], cur["y"] = int(mm.group(1)), int(mm.group(2))
            mm = re.search(r"scale:\s*([\d.]+)", line)
            if mm:
                cur["scale"] = float(mm.group(1))
            mm = re.search(r"^(\d+)x(\d+)(@[\d.]+)?\s+", line.strip())
            if mm and not cur["w"]:
                cur["w"], cur["h"] = int(mm.group(1)), int(mm.group(2))
        if cur:
            mons.append(cur)
        result = [Monitor(name=c["name"], model=None, x=c["x"], y=c["y"],
                          width=c["w"], height=c["h"], scale=c["scale"],
                          primary=(i == 0), enabled=True)
                  for i, c in enumerate(mons) if c["w"]]
        if not result:
            raise CosmicError("wlr-randr output unparsed")
        return result

    async def active_output(self) -> str | None:
        return None

    # ---------------- unsupported window ops ----------------

    async def windows(self) -> list[WinInfo]:
        raise NotSupportedError(_NOT_SUPPORTED)

    async def active_window(self) -> WinInfo | None:
        raise NotSupportedError(_NOT_SUPPORTED)

    async def window_info(self, window: str) -> WinInfo:
        raise NotSupportedError(_NOT_SUPPORTED)

    async def activate(self, window: str) -> None:
        raise NotSupportedError(_NOT_SUPPORTED)

    async def close(self, window: str) -> None:
        raise NotSupportedError(_NOT_SUPPORTED)

    async def minimize(self, window: str, minimize: bool = True) -> WinInfo:
        raise NotSupportedError(_NOT_SUPPORTED)

    async def set_maximize(self, window: str, mode: str) -> WinInfo:
        raise NotSupportedError(_NOT_SUPPORTED)

    async def set_fullscreen(self, window: str, on: bool) -> WinInfo:
        raise NotSupportedError(_NOT_SUPPORTED)

    async def move_resize(self, window: str, x, y, width, height) -> WinInfo:
        raise NotSupportedError(_NOT_SUPPORTED)

    async def desktops(self) -> list[dict]:
        raise NotSupportedError(_NOT_SUPPORTED)

    async def switch_desktop(self, desktop: str) -> None:
        raise NotSupportedError(_NOT_SUPPORTED)

    # ---------------- input ----------------

    async def get_injector(self) -> Injector:
        async with self._injector_lock:
            if self._injector is None:
                if not uinput_available():
                    raise CosmicError(
                        "/dev/uinput is not writable by this user, so input "
                        "injection is unavailable. See README for setup.")
                inj = Injector()
                try:
                    inj.set_bounds(self.desktop_bounds(await self.monitors()))
                except CosmicError:
                    pass
                self._injector = inj
            return self._injector

    async def cursor_position(self) -> tuple[int, int] | None:
        pos = await asyncio.to_thread(self._cursor_via_xwayland)
        if pos:
            return pos
        inj = await self.get_injector()
        return inj.last_pos if inj else None

    @staticmethod
    def _cursor_via_xwayland() -> tuple[int, int] | None:
        display = os.environ.get("DISPLAY")
        if not display:
            return None
        try:
            from Xlib import display as xdisplay
            d = xdisplay.Display(display)
            qp = d.screen().root.query_pointer()
            return qp.root_x, qp.root_y
        except Exception:
            return None

    # ---------------- capture ----------------

    async def capture(self, mode: str, monitor: str | None = None, window: str | None = None,
                      region: tuple[int, int, int, int] | None = None,
                      include_cursor: bool = False) -> CapResult:
        if mode in ("window", "activewindow"):
            raise NotSupportedError(_NOT_SUPPORTED)
        if mode == "screen" and not monitor:
            mons = await self.monitors()
            monitor = next((m.name for m in mons if m.primary), mons[0].name)
        return await grim_capture(mode, rect=region, output=monitor,
                                  include_cursor=include_cursor)
