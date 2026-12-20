"""Sway backend (sway/i3-compatible compositors: sway, i3, labwc-with-ipc, …).

- Enumeration + window management over sway's native IPC socket
  ($SWAYSOCK / $XDG_RUNTIME_DIR/sway-ipc.<uid>.<pid>.sock), JSON in/out —
  no external CLI required (swaymsg only used as discovery fallback).
- Screenshots: grim (wlr-screencopy) — verified on sway 1.12.
- Input: uinput (compositor-agnostic).
- Semantics mapping (documented divergences from KWin):
  * sway has no "minimize": minimize == move to scratchpad, restore ==
    scratchpad show (which also focuses the window).
  * sway has no maximize/keep-above concept (tiling manages geometry);
    set_maximize("full") maps to fullscreen, other modes raise.
"""

from __future__ import annotations

import asyncio
import glob
import json
import logging
import os
import re
import struct
from typing import Any

from .backend import Backend, CapResult, Monitor, NotSupportedError, WinInfo
from .grimcap import grim_capture
from .uinput import Injector, uinput_available

log = logging.getLogger("desktop-mcp.sway")

MAGIC = b"i3-ipc"
RUN_COMMAND, GET_WORKSPACES, GET_OUTPUTS, GET_TREE = 0, 1, 3, 4
GET_INPUTS = 100


class SwayError(RuntimeError):
    pass


def find_sway_socket() -> str:
    sock = os.environ.get("SWAYSOCK")
    if sock and os.path.exists(sock):
        return sock
    xrd = os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
    cands = sorted(glob.glob(os.path.join(xrd, "sway-ipc.*.sock")))
    if cands:
        return cands[-1]
    raise SwayError("no sway IPC socket found (is sway running? $SWAYSOCK unset)")


class SwayBackend(Backend):
    name = "sway"

    def __init__(self) -> None:
        self._injector: Injector | None = None
        self._injector_lock = asyncio.Lock()

    # ---------------- IPC plumbing ----------------

    async def _ipc(self, msg_type: int, payload: str | bytes = b"") -> Any:
        sock_path = find_sway_socket()
        data = payload.encode() if isinstance(payload, str) else payload

        def roundtrip() -> Any:
            import socket
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            s.settimeout(10)
            try:
                s.connect(sock_path)
                s.sendall(MAGIC + struct.pack("<II", len(data), msg_type) + data)
                hdr = b""
                while len(hdr) < 14:
                    chunk = s.recv(14 - len(hdr))
                    if not chunk:
                        raise SwayError("sway IPC closed mid-header")
                    hdr += chunk
                if hdr[:6] != MAGIC:
                    raise SwayError("bad sway IPC magic")
                length, _mtype = struct.unpack("<II", hdr[6:14])
                body = b""
                while len(body) < length:
                    chunk = s.recv(min(65536, length - len(body)))
                    if not chunk:
                        raise SwayError("sway IPC closed mid-body")
                    body += chunk
                return json.loads(body) if body else None
            finally:
                s.close()

        return await asyncio.to_thread(roundtrip)

    async def _run_cmd(self, command: str) -> list[dict]:
        results = await self._ipc(RUN_COMMAND, command) or []
        errs = [r.get("error") for r in results if not r.get("success")]
        if errs:
            raise SwayError(f"sway command failed: {command!r}: {errs[0]}")
        return results

    # ---------------- tree helpers ----------------

    @staticmethod
    def _walk(node: dict, out_type: str | None = None) -> list[dict]:
        hits = []
        if node.get("type") == out_type:
            hits.append(node)
        for child in (node.get("nodes") or []) + (node.get("floating_nodes") or []):
            hits.extend(SwayBackend._walk(child, out_type))
        return hits

    async def _tree(self) -> dict:
        return await self._ipc(GET_TREE)

    @staticmethod
    def _collect_cons(node: dict, acc: list[dict], scratchpad: bool = False) -> None:
        if node.get("type") == "output" and node.get("name") == "__i3_scratch":
            scratchpad = True
        if node.get("type") in ("con", "floating_con") and (
                node.get("pid") or node.get("app_id") or node.get("window")):
            node["_dmcp_scratchpad"] = scratchpad
            acc.append(node)
        for child in (node.get("nodes") or []) + (node.get("floating_nodes") or []):
            SwayBackend._collect_cons(child, acc, scratchpad)

    @staticmethod
    def _to_wininfo(node: dict) -> WinInfo:
        r = node.get("rect") or {}
        props = node.get("window_properties") or {}
        cls = node.get("app_id") or props.get("class")
        title = node.get("name") or props.get("title")
        return WinInfo(
            id=str(node.get("id")), title=title, wm_class=cls,
            pid=node.get("pid"),
            x=r.get("x"), y=r.get("y"),
            width=r.get("width"), height=r.get("height"),
            minimized=_in_scratchpad(node),
            active=bool(node.get("focused")),
            fullscreen=int(node.get("fullscreen_mode") or 0) == 1,
            win_type=(props.get("window_type") if props else None),
            raw={"layout": node.get("layout"), "border": node.get("border"),
                 "output": node.get("current_output"),
                 "scratchpad": _in_scratchpad(node)},
        )

    # ---------------- enumeration ----------------

    async def monitors(self) -> list[Monitor]:
        tree = await self._tree()
        # "__i3"/"__i3_scratch" are hidden scratch containers, not outputs
        outs = [o for o in self._walk(tree, "output")
                if not (o.get("name") or "").startswith("__i3")]
        monitors = []
        for o in outs:
            r = o.get("rect") or {}
            monitors.append(Monitor(
                name=o.get("name") or "?",
                model=" ".join(x for x in (o.get("make"), o.get("model")) if x) or None,
                x=int(r.get("x", 0)), y=int(r.get("y", 0)),
                width=int(r.get("width", 0)), height=int(r.get("height", 0)),
                scale=float(o.get("scale") or 1.0),
                primary=False, enabled=bool(o.get("active", True))))
        if not monitors:
            raise SwayError("no outputs in sway tree")
        # sway has no primary notion; mark the one holding the focused window
        try:
            active = await self.active_output()
            for m in monitors:
                m.primary = (m.name == active)
            if not any(m.primary for m in monitors):
                monitors[0].primary = True
        except SwayError:
            monitors[0].primary = True
        return monitors

    async def active_output(self) -> str | None:
        tree = await self._tree()

        def find_focused(node: dict, output: str | None) -> str | None:
            if node.get("type") == "output":
                output = node.get("name")
            if node.get("focused") and node.get("type") == "con":
                return output
            for child in (node.get("nodes") or []) + (node.get("floating_nodes") or []):
                hit = find_focused(child, output)
                if hit:
                    return hit
            return None

        return find_focused(tree, None)

    async def windows(self) -> list[WinInfo]:
        tree = await self._tree()
        cons: list[dict] = []
        self._collect_cons(tree, cons)
        return [self._to_wininfo(c) for c in cons]

    async def active_window(self) -> WinInfo | None:
        tree = await self._tree()
        cons: list[dict] = []
        self._collect_cons(tree, cons)
        for c in cons:
            if c.get("focused"):
                return self._to_wininfo(c)
        return None

    # ---------------- window management ----------------

    @staticmethod
    def _sel(window: str) -> str:
        return f"[con_id={int(window)}]" if str(window).lstrip("-").isdigit() \
            else f'[title="{window}"]'

    async def activate(self, window: str) -> None:
        await self._run_cmd(f"{self._sel(window)} focus")

    async def close(self, window: str) -> None:
        await self._run_cmd(f"{self._sel(window)} kill")

    async def minimize(self, window: str, minimize: bool = True) -> WinInfo:
        sel = self._sel(window)
        if minimize:
            await self._run_cmd(f"{sel} move container to scratchpad")
        else:
            await self._run_cmd(f"{sel} scratchpad show")
        return await self.window_info(window)

    async def set_maximize(self, window: str, mode: str) -> WinInfo:
        if mode == "full":
            return await self.set_fullscreen(window, True)
        raise NotSupportedError(
            "sway is a tiling compositor: maximize is managed by the layout; "
            "only mode='full' (fullscreen) is supported — use move_resize for tiling geometry")

    async def set_fullscreen(self, window: str, on: bool) -> WinInfo:
        await self._run_cmd(f"{self._sel(window)} fullscreen {'enable' if on else 'disable'}")
        return await self.window_info(window)

    async def move_resize(self, window: str, x: int | None, y: int | None,
                          width: int | None, height: int | None) -> WinInfo:
        sel = self._sel(window)

        async def apply():
            if x is not None and y is not None:
                await self._run_cmd(f"{sel} move position {int(x)} {int(y)}")
            if width is not None and height is not None:
                await self._run_cmd(f"{sel} resize set {int(width)} {int(height)}")

        try:
            await apply()
        except SwayError as e:
            if "floating" not in str(e):
                raise
            # tiled containers must float before absolute geometry applies
            await self._run_cmd(f"{sel} floating enable")
            await apply()
        return await self.window_info(window)

    async def set_desktop(self, window: str, desktop: str) -> None:
        if str(desktop).isdigit():
            target = f"number {desktop}"
        else:
            target = f'"{desktop}"'
        await self._run_cmd(f"{self._sel(window)} move container to workspace {target}")

    # ---------------- virtual desktops ----------------

    async def desktops(self) -> list[dict]:
        ws = await self._ipc(GET_WORKSPACES) or []
        out = []
        for i, w in enumerate(ws):
            name = w.get("name") or str(i + 1)
            m = re.search(r"\d+", name)
            out.append({"num": int(m.group()) if m else i + 1, "id": str(i),
                        "name": name, "current": bool(w.get("focused"))})
        return out

    async def switch_desktop(self, desktop: str) -> None:
        ds = await self.desktops()
        hit = next((d for d in ds if d["id"] == str(desktop)
                    or str(d["num"]) == str(desktop) or d["name"] == str(desktop)), None)
        if not hit:
            raise SwayError(f"unknown desktop {desktop!r}")
        await self._run_cmd(f'workspace "{hit["name"]}"')

    # ---------------- input ----------------

    async def get_injector(self) -> Injector:
        async with self._injector_lock:
            if self._injector is None:
                if not uinput_available():
                    raise SwayError(
                        "/dev/uinput is not writable by this user, so input "
                        "injection is unavailable. See README for setup.")
                inj = Injector()
                try:
                    inj.set_bounds(self.desktop_bounds(await self.monitors()))
                except SwayError:
                    pass
                self._injector = inj
            return self._injector

    async def cursor_position(self) -> tuple[int, int] | None:
        # Wayland has no global cursor-position protocol; sway doesn't expose
        # it over IPC either. Best effort: XWayland pointer, then the last
        # position this process moved the (uinput) cursor to.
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
        if mode == "screen" and not monitor:
            mons = await self.monitors()
            monitor = next((m.name for m in mons if m.primary), mons[0].name)
        elif mode == "window":
            w = await self.window_info(window)
            region = (w.x or 0, w.y or 0, w.width or 1, w.height or 1)
        elif mode == "activewindow":
            w = await self.active_window()
            if not w:
                raise SwayError("no active window")
            region = (w.x or 0, w.y or 0, w.width or 1, w.height or 1)
            mode = "window"
        return await grim_capture(mode, rect=region, output=monitor,
                                  include_cursor=include_cursor)


def _in_scratchpad(node: dict) -> bool:
    # _to_wininfo is static; scratchpad detection happens during the walk via
    # _collect_cons (which tags nodes). Fall back to the tag.
    return bool(node.get("_dmcp_scratchpad"))
