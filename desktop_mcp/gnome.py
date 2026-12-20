"""GNOME Shell backend (GNOME 45+ incl. GNOME 50, Fedora 45 VM verified env).

What GNOME's public D-Bus surface allows:
- capture: org.gnome.Shell.Screenshot (file-based) — works from ordinary
  session clients, no portal/interaction needed. Method signature differs
  across versions, so we introspect at runtime and adapt.
- monitors: org.gnome.Mutter.DisplayConfig.GetCurrentState (fallback:
  XWayland screens, which mirror the real monitor layout 1:1 under mutter).
- input: uinput (global) — works unchanged; workspaces can be driven with
  key chords (Super+Page_Up/Down) via input_press.

Window enumeration/management and screen capture are served by the bundled
companion extension (gnome-extension/, org.gnome.Shell.DesktopMCP) because
GNOME 49+ locked the private Screenshot API and removed Eval plus every
public window API. Without the extension those methods raise a clear error
pointing at the extension or the AT-SPI a11y tools, which work without it.
"""

from __future__ import annotations

import asyncio
import json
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
DMCP_IFACE = "org.gnome.Shell.DesktopMCP"
DMCP_PATH = "/org/gnome/Shell/DesktopMCP"


class GnomeError(RuntimeError):
    pass


_NOT_SUPPORTED = (
    "GNOME 49+ has no public window API (Eval and Screenshot allow-listed, "
    "ListWindows removed). Install the bundled companion extension to enable "
    "this: `gnome-extensions install --force <repo>/gnome-extension && "
    "gnome-extensions enable desktopmcp@local`. Without it use the AT-SPI "
    "accessibility tools (list_apps/element ops) or key chords via input_press.")


class GnomeBackend(Backend):
    name = "gnome-shell"

    def __init__(self) -> None:
        self._conn = None
        self._injector: Injector | None = None
        self._injector_lock = asyncio.Lock()
        self._ss_api: tuple[str, str, dict[str, str]] | None = None
        self._dmcp_ok: bool | None = None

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

    async def _screenshot_api(self) -> tuple[str, str, dict[str, str]]:
        """(bus-name, object-path, {method: in-signature}) for the screenshot API.

        Historically the interface lived at org.gnome.Shell /org/gnome/Shell;
        GNOME 49+ moved it to its own name/path org.gnome.Shell.Screenshot.
        Introspection is not recursive, so probe each candidate location."""
        if self._ss_api is not None:
            return self._ss_api
        candidates = [
            ("org.gnome.Shell.Screenshot", "/org/gnome/Shell/Screenshot"),
            (SHELL, "/org/gnome/Shell/Screenshot"),
            (SHELL, SHELL_PATH),
            (SHELL, "/org/gnome/ScreenShot"),  # pre-3.28 capitalisation
        ]
        for dest, path in candidates:
            try:
                body = await self._call(dest, path,
                                        "org.freedesktop.DBus.Introspectable",
                                        "Introspect")
                root = ElementTree.fromstring(body[0])
            except Exception:
                continue
            methods: dict[str, str] = {}
            for iface in root.iter("interface"):
                if iface.get("name") != SS_IFACE:
                    continue
                for m in iface.findall("method"):
                    if m.get("name") in ("Screenshot", "CaptureStage",
                                         "CaptureReactiveStage"):
                        sig = "".join(a.get("type") for a in m.findall("arg")
                                      if a.get("direction") == "in")
                        methods[m.get("name")] = sig
            if methods:
                self._ss_api = (dest, path, methods)
                return self._ss_api
        raise GnomeError("org.gnome.Shell.Screenshot interface not found")

    def _build_args(self, sig: str, filename: str, include_cursor: bool) -> list:
        args = []
        seen_b = 0
        for t in sig:
            if t == "s":
                args.append(filename)
            elif t == "b":
                seen_b += 1
                # first bool is include-cursor; any further one is "flash" -> off
                args.append(bool(include_cursor) if seen_b == 1 else False)
            elif t == "u":
                args.append(0)  # flags: none (CURSOR flag exists on newer API)
            elif t == "a{sv}":
                args.append({"include-cursor": Variant("b", bool(include_cursor))}
                            if include_cursor else {})
            else:
                raise GnomeError(f"unsupported Screenshot arg type {t!r}")
        return args

    async def _grab_png(self, include_cursor: bool) -> tuple[bytes, int, int]:
        if await self._extension_available():
            try:
                _, raw = await self._dmcp("capture",
                                          {"include_cursor": include_cursor})
                if raw:
                    import io
                    from PIL import Image
                    img = Image.open(io.BytesIO(raw))
                    return raw, img.width, img.height
            except Exception as e:  # fall through to D-Bus screenshot
                log.debug("extension capture failed: %s", e)
        fd, path = tempfile.mkstemp(prefix="desktop-mcp-gnome-", suffix=".png")
        os.close(fd)
        try:
            dest, obj, methods = await self._screenshot_api()
            # prefer the classic Screenshot method, then stage-capture variants
            order = sorted(methods, key=lambda m: 0 if m == "Screenshot" else 1)
            last_err: Exception | None = None
            for name in order:
                sig = methods[name]
                try:
                    reply = await self._call(dest, obj, SS_IFACE, name,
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
        if mode in ("window", "activewindow"):
            if not await self._extension_available():
                raise NotSupportedError(_NOT_SUPPORTED)
            w = await self._win_json("active" if mode == "activewindow"
                                     else window)
            png, _, _ = await self._grab_png(include_cursor)
            png, cw, ch = await asyncio.to_thread(
                self._crop, png, w["x"], w["y"], w["width"], w["height"])
            return CapResult(png=png, meta={
                "width": cw, "height": ch, "capture": mode, "via": "gnome-shell",
                "note": "stage capture cropped to window frame; occluded "
                        "parts show overlapping windows"})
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
        body = await self._call(DC_DEST, DC_PATH,
                                "org.gnome.Mutter.DisplayConfig",
                                "GetCurrentState")
        # GNOME >= 48: (serial, monitors, logical, properties) with
        #   monitor = ((connector, vendor, product, serial), modes, props)
        #   mode    = (id, width, height, refresh, max-scale, scales, props)
        #   logical = (x, y, scale, transform, primary, [(connector,..)], props)
        # Older GNOME has an entirely different layout -> XWayland fallback.
        try:
            _serial, monitors, logical, *_rest = body
        except ValueError:
            raise GnomeError("GetCurrentState: unexpected reply shape")
        if not (monitors and logical
                and isinstance(monitors[0][0], (list, tuple))
                and isinstance(logical[0][0], int)):
            raise GnomeError("GetCurrentState: unsupported display layout")
        current: dict[str, tuple[int, int]] = {}
        model: dict[str, str | None] = {}
        for mon in monitors:
            conn = str(mon[0][0])
            vendor = str(mon[0][1]) if len(mon[0]) > 1 else ""
            product = str(mon[0][2]) if len(mon[0]) > 2 else ""
            model[conn] = (f"{vendor} {product}".strip() or None)
            for mode in mon[1]:
                props = mode[6] if len(mode) > 6 else {}
                if isinstance(props, dict) and props.get("is-current"):
                    current[conn] = (int(mode[1]), int(mode[2]))
        out: list[Monitor] = []
        for e in logical:
            conns = e[5] or [()]
            name = str(conns[0][0])
            w, h = current.get(name, (0, 0))
            out.append(Monitor(name=name, model=model.get(name),
                               x=int(e[0]), y=int(e[1]), width=w, height=h,
                               scale=float(e[2]), primary=bool(e[4])))
        if any(m.width == 0 for m in out):
            raise GnomeError("could not determine monitor sizes")
        return out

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

    # ---------------- window ops via the companion extension ----------------
    # GNOME 49+ removed every public window API; the bundled extension in
    # gnome-extension/ runs inside the Shell and exports
    # org.gnome.Shell.DesktopMCP. Without it these methods raise a clear
    # pointer to the AT-SPI a11y tools + the extension.

    async def _dmcp(self, method: str, params: dict | None = None
                    ) -> tuple[dict, bytes]:
        """Call the desktopMCP Shell extension -> (json result, binary)."""
        conn = await self._connect()
        msg = Message(destination=SHELL, path=DMCP_PATH, interface=DMCP_IFACE,
                      member="Call", signature="ss",
                      body=[method, json.dumps(params or {})])
        reply = await conn.call(msg)
        if reply.message_type == MessageType.ERROR:
            raise GnomeError(f"{method} failed: {reply.error_name}: "
                             f"{reply.body[0] if reply.body else ''}")
        raw = bytes(reply.body[1]) if reply.body[1] else b""
        return json.loads(reply.body[0]), raw

    async def _extension_available(self) -> bool:
        if self._dmcp_ok is None:
            try:
                r, _ = await self._dmcp("ping")
                self._dmcp_ok = bool(r.get("ok"))
            except Exception:
                self._dmcp_ok = False
        return self._dmcp_ok

    def _need_extension(self) -> None:
        raise NotSupportedError(_NOT_SUPPORTED)

    @staticmethod
    def _wid(window: str) -> int:
        try:
            return int(window)
        except (TypeError, ValueError):
            raise GnomeError(f"invalid window id {window!r}")

    @staticmethod
    def _wininfo(w: dict) -> WinInfo:
        return WinInfo(id=str(w["id"]), title=w.get("title") or None,
                       wm_class=w.get("app") or None, pid=w.get("pid"),
                       x=w.get("x"), y=w.get("y"),
                       width=w.get("width"), height=w.get("height"),
                       minimized=bool(w.get("minimized")),
                       active=bool(w.get("focused")),
                       fullscreen=bool(w.get("fullscreen")),
                       maximize_mode=3 if w.get("maximized") else 0,
                       raw=w)

    async def _win_json(self, window: str) -> dict:
        if str(window) in ("active", "0"):
            st, _ = await self._dmcp("get_state")
            if st.get("active_id") is None:
                raise GnomeError("no active window")
            window = st["active_id"]
        r, _ = await self._dmcp("window_info", {"id": self._wid(window)})
        return r["window"]

    async def windows(self) -> list[WinInfo]:
        if not await self._extension_available():
            self._need_extension()
        r, _ = await self._dmcp("windows")
        return [self._wininfo(w) for w in r["windows"]]

    async def active_window(self) -> WinInfo | None:
        if not await self._extension_available():
            self._need_extension()
        st, _ = await self._dmcp("get_state")
        if st.get("active_id") is None:
            return None
        return self._wininfo(await self._win_json(st["active_id"]))

    async def window_info(self, window: str) -> WinInfo:
        if not await self._extension_available():
            self._need_extension()
        return self._wininfo(await self._win_json(window))

    async def activate(self, window: str) -> None:
        if not await self._extension_available():
            self._need_extension()
        await self._dmcp("activate", {"id": self._wid(window)})

    async def close(self, window: str) -> None:
        if not await self._extension_available():
            self._need_extension()
        await self._dmcp("close", {"id": self._wid(window)})

    async def minimize(self, window: str, minimize: bool = True) -> WinInfo:
        if not await self._extension_available():
            self._need_extension()
        await self._dmcp("minimize", {"id": self._wid(window),
                                      "minimize": bool(minimize)})
        return await self.window_info(window)

    async def set_maximize(self, window: str, mode: str) -> WinInfo:
        if not await self._extension_available():
            self._need_extension()
        m = {"restore": "none", "none": "none", "h": "horizontal",
             "v": "vertical", "full": "both", "both": "both"}.get(
                 str(mode), str(mode))
        await self._dmcp("maximize", {"id": self._wid(window), "mode": m})
        return await self.window_info(window)

    async def set_fullscreen(self, window: str, on: bool) -> WinInfo:
        if not await self._extension_available():
            self._need_extension()
        await self._dmcp("fullscreen", {"id": self._wid(window),
                                        "on": bool(on)})
        return await self.window_info(window)

    async def move_resize(self, window: str, x, y, width, height) -> WinInfo:
        if not await self._extension_available():
            self._need_extension()
        await self._dmcp("move_resize", {"id": self._wid(window),
                                         "x": x, "y": y,
                                         "width": width, "height": height})
        info = await self.window_info(window)
        # mutter relayouts asynchronously; follow until close enough
        want = (x, y, width, height)
        for _ in range(10):
            got = (info.x, info.y, info.width, info.height)
            if all(a is None or abs(a - b) <= 12
                   for a, b in zip(got, want)
                   if b is not None):
                break
            await asyncio.sleep(0.15)
            info = await self.window_info(window)
        return info

    async def desktops(self) -> list[dict]:
        if not await self._extension_available():
            raise NotSupportedError(
                "GNOME workspaces are dynamic with no public API. Install the "
                "bundled gnome-extension for workspace support, or use "
                "input_press with super+Prior/Next chords.")
        r, _ = await self._dmcp("workspaces")
        return r["workspaces"]

    async def switch_desktop(self, desktop: str) -> None:
        if not await self._extension_available():
            raise NotSupportedError(
                "GNOME workspaces have no public API; install the bundled "
                "gnome-extension or use key chords (super+Next).")
        await self._dmcp("switch_workspace", {"desktop": desktop})

    async def set_desktop(self, window: str, desktop: str) -> None:
        if not await self._extension_available():
            raise NotSupportedError(
                "GNOME workspaces have no public API; install the bundled "
                "gnome-extension first.")
        await self._dmcp("move_to_workspace", {"id": self._wid(window),
                                               "desktop": desktop})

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
        if await self._extension_available():
            try:
                st, _ = await self._dmcp("get_state")
                if st.get("cursor"):
                    return int(st["cursor"][0]), int(st["cursor"][1])
            except Exception:
                pass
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
