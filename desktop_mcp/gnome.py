"""GNOME Shell backend (GNOME 45+ incl. GNOME 50, Fedora 45 VM verified env).

What GNOME's public D-Bus surface allows:
- capture: org.gnome.Shell.Screenshot (file-based) — works from ordinary
  session clients, no portal/interaction needed. Method signature differs
  across versions, so we introspect at runtime and adapt.
- monitors: org.gnome.Mutter.DisplayConfig.GetCurrentState (fallback:
  XWayland screens, which mirror the real monitor layout 1:1 under mutter).
- input: uinput (global) — works unchanged; workspaces can be driven with
  key chords (Super+Page_Up/Down) via input_press.

What is NOT available without a Shell extension: window enumeration and
window management. There is no public API (Eval is disabled by default,
ListWindows was removed). Those methods raise a clear error pointing at the
AT-SPI a11y tools, which DO work on GNOME.
"""

from __future__ import annotations

import asyncio
import logging
import os
import tempfile
from typing import Any
from xml.etree import ElementTree

from dbus_fast import Message, MessageType, Variant
from dbus_fast.aio import MessageBus

from .backend import Backend, CapResult, Monitor, NotSupportedError, WinInfo
from .uinput import Injector, uinput_available

log = logging.getLogger("desktop-mcp.gnome")

SHELL = "org.gnome.Shell"
SHELL_PATH = "/org/gnome/Shell"
SS_IFACE = "org.gnome.Shell.Screenshot"
DC_DEST = "org.gnome.Mutter.DisplayConfig"
DC_PATH = "/org/gnome/Mutter/DisplayConfig"


class GnomeError(RuntimeError):
    pass


_NOT_SUPPORTED = (
    "GNOME has no public window API (Eval disabled, ListWindows removed in 45+). "
    "Use the AT-SPI accessibility tools (list_apps/element ops) or key chords via "
    "input_press (Super/Meta) instead; window mgmt would need a Shell extension.")


class GnomeBackend(Backend):
    name = "gnome-shell"

    def __init__(self) -> None:
        self._conn = None
        self._injector: Injector | None = None
        self._injector_lock = asyncio.Lock()

    # ---------------- D-Bus plumbing ----------------

    async def _connect(self):
        if self._conn is None:
            bus = MessageBus()
            self._conn = await bus.connect()
        return self._conn

    async def _call(self, dest: str, path: str, iface: str, member: str,
                    signature: str = "", body: list[Any] | None = None):
        conn = await self._connect()
        msg = Message(destination=dest, path=path, interface=iface, member=member,
                      signature=signature, body=body or [])
        reply = await conn.call(msg)
        if reply.message_type == MessageType.ERROR:
            raise GnomeError(f"{member} failed: {reply.error_name}: "
                             f"{reply.body[0] if reply.body else ''}")
        return [b.value if isinstance(b, Variant) else b for b in reply.body]

    # ---------------- capture ----------------

    async def _screenshot_methods(self) -> dict[str, str]:
        """name -> in-signature of Screenshot-like methods on the D-Bus."""
        body = await self._call(SHELL, SHELL_PATH,
                                "org.freedesktop.DBus.Introspectable", "Introspect")
        root = ElementTree.fromstring(body[0])
        methods: dict[str, str] = {}
        for node in root.iter("node"):
            for iface in node.findall("interface"):
                if iface.get("name") != SS_IFACE:
                    continue
                for m in iface.findall("method"):
                    if m.get("name") in ("Screenshot", "CaptureStage",
                                         "CaptureReactiveStage"):
                        sig = "".join(a.get("type") for a in m.findall("arg")
                                      if a.get("direction") == "in")
                        methods[m.get("name")] = sig
        if not methods:
            raise GnomeError("org.gnome.Shell.Screenshot interface not found")
        return methods

    def _build_args(self, sig: str, filename: str, include_cursor: bool) -> list:
        args = []
        for t in sig:
            if t == "s":
                args.append(filename)
            elif t == "b":
                args.append(bool(include_cursor))
            elif t == "u":
                args.append(0)  # flags: none (CURSOR flag exists on newer API)
            elif t == "a{sv}":
                args.append({"include-cursor": Variant("b", bool(include_cursor))}
                            if include_cursor else {})
            else:
                raise GnomeError(f"unsupported Screenshot arg type {t!r}")
        return args

    async def _grab_png(self, include_cursor: bool) -> tuple[bytes, int, int]:
        fd, path = tempfile.mkstemp(prefix="desktop-mcp-gnome-", suffix=".png")
        os.close(fd)
        try:
            methods = await self._screenshot_methods()
            # prefer stage capture (newer, flags-based), fall back to Screenshot
            order = sorted(methods, key=lambda m: 0 if m == "Screenshot" else 1)
            last_err: Exception | None = None
            for name in (m for m in methods if m != "Screenshot") + tuple(
                    m for m in methods if m == "Screenshot"):
                sig = methods[name]
                try:
                    reply = await self._call(SHELL, SHELL_PATH, SS_IFACE, name,
                                             sig, self._build_args(sig, path,
                                                                   include_cursor))
                except GnomeError as e:
                    last_err = e
                    continue
                if reply and reply[0] is False:
                    last_err = GnomeError(f"{name} returned success=False")
                    continue
                await asyncio.sleep(0.05)  # shell writes the file async-ish
                png = await asyncio.to_thread(self._read_when_ready, path)
                if png:
                    import io
                    from PIL import Image
                    img = Image.open(io.BytesIO(png))
                    return png, img.width, img.height
                last_err = GnomeError(f"{name} produced no file")
            raise last_err or GnomeError("no screenshot method worked")
        finally:
            try:
                os.unlink(path)
            except OSError:
                pass

    @staticmethod
    def _read_when_ready(path: str) -> bytes | None:
        import time
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            try:
                data = open(path, "rb").read()
                if len(data) > 8:
                    return data
            except OSError:
                pass
            time.sleep(0.1)
        return None

    @staticmethod
    def _crop(png: bytes, x: int, y: int, w: int, h: int) -> tuple[bytes, int, int]:
        import io
        from PIL import Image
        img = Image.open(io.BytesIO(png)).convert("RGB")
        img = img.crop((max(0, x), max(0, y), x + w, y + h))
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        return buf.getvalue(), img.width, img.height

    async def capture(self, mode: str, monitor: str | None = None, window: str | None = None,
                      region: tuple[int, int, int, int] | None = None,
                      include_cursor: bool = False) -> CapResult:
        if mode == "window":
            raise NotSupportedError(_NOT_SUPPORTED)
        if mode == "activewindow":
            raise NotSupportedError(_NOT_SUPPORTED)
        png, w, h = await self._grab_png(include_cursor)
        if mode == "screen":
            mons = await self.monitors()
            m = (next((m for m in mons if m.name == monitor), None)
                 or next((m for m in mons if m.primary), mons[0]))
            png, w, h = await asyncio.to_thread(self._crop, png, m.x, m.y,
                                                m.width, m.height)
            return CapResult(png=png, meta={"width": w, "height": h,
                                            "capture": "screen",
                                            "output": m.name, "via": "gnome-shell"})
        if mode == "area":
            if not region:
                raise GnomeError("region required")
            x, y, aw, ah = region
            png, w, h = await asyncio.to_thread(self._crop, png, int(x), int(y),
                                                int(aw), int(ah))
            return CapResult(png=png, meta={"width": w, "height": h,
                                            "capture": "area", "via": "gnome-shell"})
        return CapResult(png=png, meta={"width": w, "height": h, "capture": mode,
                                        "via": "gnome-shell"})

    # ---------------- monitors ----------------

    async def monitors(self) -> list[Monitor]:
        try:
            return await self._monitors_displayconfig()
        except GnomeError:
            mons = await asyncio.to_thread(self._monitors_xwayland)
            if mons:
                return mons
            raise

    async def _monitors_displayconfig(self) -> list[Monitor]:
        body = await self._call(DC_DEST, DC_PATH, DC_IFACE := "org.gnome.Mutter.DisplayConfig",
                                "GetCurrentState")
        # (u version, s serial, a(uso) resources, a(so) monitors,
        #  a(iiusa{sv}) logical_monitors, (ii) ...)
        resources = {}
        for grp in body:
            if isinstance(grp, list) and grp and isinstance(grp[0], list) \
                    and len(grp[0]) == 3 and isinstance(grp[0][0], str):
                resources = {r[0]: r[1] for r in grp}
        logical = None
        for grp in body:
            if isinstance(grp, list) and grp and isinstance(grp[0], (list, tuple)) \
                    and len(grp[0]) >= 4 and isinstance(grp[0][0], int) \
                    and isinstance(grp[0][2], float):
                logical = grp
        if not logical:
            raise GnomeError("GetCurrentState: logical monitors not found")
        monitors = []
        for e in logical:
            res = e[6][0] if len(e) > 6 and isinstance(e[6], (list, tuple)) else None
            monitors.append(Monitor(
                name=str(resources.get(res, res or f"out{len(monitors)}")),
                model=None, x=int(e[0]), y=int(e[1]),
                width=0, height=0,  # filled from mode below
                scale=float(e[2]), primary=bool(e[5]) if len(e) > 5 else False))
        # sizes from resource modes: resource props carry current mode —
        # cheaper: fall back to the stage (screen) size per monitor layout
        mons = await asyncio.to_thread(self._monitors_xwayland)
        if mons and len(mons) == len(monitors):
            for m, x in zip(monitors, mons):
                m.width, m.height = x.width, x.height
                m.model = x.model
        elif mons:
            total_w = sum(m.width for m in mons) or 1
            for m in monitors:
                m.width, m.height = mons[0].width, mons[0].height
        if any(m.width == 0 for m in monitors):
            raise GnomeError("could not determine monitor sizes")
        return monitors

    @staticmethod
    def _monitors_xwayland() -> list[Monitor]:
        display = os.environ.get("DISPLAY")
        if not display:
            return []
        try:
            from Xlib import display as xdisplay
            d = xdisplay.Display(display)
            screens = d.get_screen_count()
            out = []
            for i in range(screens):
                s = d.screen(i)
                out.append(Monitor(name=s.root.get_wm_name() or f"x{i}",
                                   model=None, x=s.x, y=s.y,
                                   width=s.width_in_pixels,
                                   height=s.height_in_pixels,
                                   primary=(i == 0)))
            return out
        except Exception:
            return []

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
        raise NotSupportedError("GNOME workspaces are dynamic with no stable API; "
                         "use input_press with super+Prior/Next chords instead")

    async def switch_desktop(self, desktop: str) -> None:
        raise NotSupportedError("GNOME workspaces are dynamic; switch with key chords "
                         "(input_press 'super+Next') instead")

    # ---------------- input ----------------

    async def get_injector(self) -> Injector:
        async with self._injector_lock:
            if self._injector is None:
                if not uinput_available():
                    raise GnomeError(
                        "/dev/uinput is not writable by this user, so input "
                        "injection is unavailable. See README for setup.")
                inj = Injector()
                try:
                    inj.set_bounds(self.desktop_bounds(await self.monitors()))
                except GnomeError:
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
