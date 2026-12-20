"""KWin/Wayland backend (KDE Plasma 6).

- Screenshots: org.kde.KWin.ScreenShot2 (D-Bus, fd passing). KWin restricts
  this interface to binaries whose .desktop file declares
  X-KDE-DBUS-Restricted-Interfaces=org.kde.KWin.ScreenShot2; install.sh sets
  that up for the desktop-mcp interpreter copy. Fallback: spectacle CLI
  (no arbitrary-window support).
- Window management / cursor / desktops: throwaway KWin JS scripts executed
  through org.kde.kwin.Scripting (loadScript(main.js) + start). Results come
  back via scripting's callDBus() to a service this process exports.
  Plasma 6 scripting exposes (as Q_PROPERTY/Q_INVOKABLE): internalId,
  frameGeometry (writable), minimized/fullScreen/keepAbove/onAllDesktops/
  desktops (writable), setMaximize(), workspace.activeWindow (writable),
  workspace.cursorPos, workspace.screens.
- Closing: Window.closeWindow() slot (fallback: focus + Alt+F4 via uinput).
  Key sending to a specific window is not exposed to scripts in Plasma 6;
  that is done by focusing the window and using the uinput device.
- Monitors: kscreen-doctor (fallback: KWin scripting).
- Mouse/keyboard injection: uinput (from .uinput).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any

from dbus_fast import Message, MessageType, Variant
from dbus_fast.aio import MessageBus

from .backend import Backend, CapResult, Monitor, WinInfo
from .uinput import Injector, uinput_available

log = logging.getLogger("desktop-mcp.kwin")

KWIN = "org.kde.KWin"
SS_PATH = "/org/kde/KWin/ScreenShot2"
SS_IFACE = "org.kde.KWin.ScreenShot2"

# QImage::Format -> (PIL raw decoder, PIL mode)
_QIMG_FORMATS = {
    4: ("BGRX", "RGB"),       # RGB32
    5: ("BGRA", "RGBA"),      # ARGB32
    6: ("BGRA", "RGBA"),      # ARGB32_Premultiplied
    9: ("BGRX", "RGB"),       # RGBX8888
    29: ("RGBA", "RGBA"),     # RGBA8888
    30: ("RGBA", "RGBA"),     # RGBA8888_Premultiplied
}

_JS_TEMPLATE = r"""
var REQ = __REQ__;

function rect(r) { return {x: r.x, y: r.y, w: r.width, h: r.height}; }

function findWin(req) {
    var wins = workspace.windowList();
    var i, w;
    if (req.window) {
        for (i = 0; i < wins.length; i++) {
            try {
                if (String(wins[i].internalId) === String(req.window)
                    || String(wins[i].windowId) === String(req.window)) return wins[i];
            } catch (e) {}
        }
        return null;
    }
    if (req.window_title) {
        var needle = req.window_title.toLowerCase();
        for (i = 0; i < wins.length; i++) {
            try {
                if (wins[i].caption && wins[i].caption.toLowerCase().indexOf(needle) >= 0) return wins[i];
            } catch (e) {}
        }
    }
    return null;
}

function winInfo(w) {
    var info = {};
    var simple = ["caption", "pid", "minimized", "active", "fullScreen", "keepAbove",
                  "onAllDesktops", "maximizeMode", "closeable"];
    for (var i = 0; i < simple.length; i++) {
        try { info[simple[i]] = w[simple[i]]; } catch (e) {}
    }
    var flags = ["normalWindow", "dialog", "dock", "desktopWindow", "menu", "toolbar",
                 "splash", "utility", "popupMenu", "tooltip", "notification"];
    info.flags = {};
    for (var i = 0; i < flags.length; i++) {
        try { if (w[flags[i]]) info.flags[flags[i]] = true; } catch (e) {}
    }
    try { info.id = String(w.internalId); } catch (e) { info.id = null; }
    try { info.class = w.resourceClass; } catch (e) {}
    try { info.resourceName = w.resourceName; } catch (e) {}
    try { info.type = w.windowType; } catch (e) {}
    try { info.geometry = rect(w.frameGeometry); } catch (e) {}
    try {
        var dsk = [];
        for (var i = 0; i < w.desktops.length; i++) dsk.push(String(w.desktops[i].id));
        info.desktops = dsk;
    } catch (e) {}
    return info;
}

function handle(req) {
    switch (req.op) {
    case "ping":
        return "pong";
    case "windows": {
        var out = [];
        var wins = workspace.windowList();
        for (var i = 0; i < wins.length; i++) {
            try { out.push(winInfo(wins[i])); } catch (e) {}
        }
        return out;
    }
    case "active": {
        var w = workspace.activeWindow;
        return w ? winInfo(w) : null;
    }
    case "cursor": {
        var p = workspace.cursorPos;
        return {x: p.x, y: p.y};
    }
    case "screens": {
        if (typeof workspace.screens === "undefined" || !workspace.screens) return null;
        var scr = [];
        for (var i = 0; i < workspace.screens.length; i++) {
            var s = workspace.screens[i];
            var o = {name: null, geometry: null, scale: 1, primary: false, enabled: true};
            try { o.name = s.name; } catch (e) {}
            try { o.geometry = rect(s.geometry); } catch (e) {}
            try { o.scale = s.scaleFactor; } catch (e) {}
            try { o.primary = !!s.primaryOutput; } catch (e) {}
            scr.push(o);
        }
        return scr;
    }
    case "activate": {
        var w = findWin(req); if (!w) return {__err: "window not found"};
        try { workspace.raiseWindow(w); } catch (e) {}
        workspace.activeWindow = w;
        return true;
    }
    case "minimize": {
        var w = findWin(req); if (!w) return {__err: "window not found"};
        w.minimized = !!req.value;
        return winInfo(w);
    }
    case "maximize": {
        var w = findWin(req); if (!w) return {__err: "window not found"};
        // req.mode: restore | vertical | horizontal | full
        w.setMaximize(req.mode === "vertical" || req.mode === "full",
                      req.mode === "horizontal" || req.mode === "full");
        return winInfo(w);
    }
    case "fullscreen": {
        var w = findWin(req); if (!w) return {__err: "window not found"};
        w.fullScreen = !!req.value;
        return winInfo(w);
    }
    case "keepabove": {
        var w = findWin(req); if (!w) return {__err: "window not found"};
        w.keepAbove = !!req.value;
        return winInfo(w);
    }
    case "geometry": {
        var w = findWin(req); if (!w) return {__err: "window not found"};
        var g = {x: w.frameGeometry.x, y: w.frameGeometry.y,
                 width: w.frameGeometry.width, height: w.frameGeometry.height};
        if (typeof req.x === "number") g.x = req.x;
        if (typeof req.y === "number") g.y = req.y;
        if (typeof req.width === "number") g.width = req.width;
        if (typeof req.height === "number") g.height = req.height;
        // Plasma 6.x: the invokable move()/resize() are the reliable setters;
        // plain frameGeometry assignment is a silent no-op for many CSD clients.
        var ok = false;
        try {
            if (typeof w.move === "function") { w.move(g.x, g.y); ok = true; }
            if (typeof w.resize === "function") w.resize(g.width, g.height);
        } catch (e) { ok = false; }
        if (!ok) w.frameGeometry = g;
        return winInfo(w);
    }
    case "close": {
        var w = findWin(req); if (!w) return {__err: "window not found"};
        w.closeWindow();
        return true;
    }
    case "set_desktop": {
        var w = findWin(req); if (!w) return {__err: "window not found"};
        if (req.all) { w.onAllDesktops = true; return true; }
        var vds = workspace.desktops;
        for (var i = 0; i < vds.length; i++) {
            if (String(vds[i].id) === String(req.desktop)) {
                w.desktops = [vds[i]];
                return true;
            }
        }
        return {__err: "virtual desktop not found"};
    }
    }
    return {__err: "unknown op " + req.op};
}

var result;
try {
    result = handle(REQ);
} catch (e) {
    result = {__err: String(e)};
}
try {
    callDBus("__RPCDEST__", "/Result", "org.desktopmcp.Result", "deliver",
             "__RID__", JSON.stringify({ok: true, data: result}));
} catch (e2) {
    print("desktop-mcp: could not deliver result over dbus: " + e2);
}
"""


class KwinError(RuntimeError):
    pass


class KwinBackend(Backend):
    name = "kwin-wayland"

    def __init__(self) -> None:
        self._bus: MessageBus | None = None
        self._conn = None
        self._script_lock = asyncio.Lock()
        self._injector: Injector | None = None
        self._injector_lock = asyncio.Lock()
        self._spectacle = shutil.which("spectacle")
        self._rpc_name = f"org.desktopmcp.Result-{os.getuid()}-{os.getpid()}"
        self._pending: dict[str, asyncio.Future] = {}
        self._delivered: dict[str, str] = {}
        self._exported = False

    # ---------------- D-Bus plumbing ----------------

    async def _connect(self):
        if self._conn is None:
            # negotiate_unix_fd=True is REQUIRED for ScreenShot2 fd passing
            self._bus = MessageBus(negotiate_unix_fd=True)
            self._conn = await self._bus.connect()
            if not self._exported:
                from dbus_fast.service import ServiceInterface, method as dbus_method

                backend = self

                class ResultIface(ServiceInterface):
                    def __init__(self):
                        super().__init__("org.desktopmcp.Result")

                    @dbus_method()
                    def deliver(self, rid: "s", payload: "s"):
                        backend._deliver(rid, payload)

                self._conn.export("/Result", ResultIface())
                await self._conn.request_name(self._rpc_name, 0)
                self._exported = True
        return self._conn

    def _deliver(self, rid: str, payload: str) -> None:
        fut = self._pending.pop(rid, None)
        if fut and not fut.done():
            fut.set_result(payload)
        else:
            self._delivered[rid] = payload

    async def call(self, path: str, iface: str, member: str, signature: str = "",
                   body: list[Any] | None = None, fds: list[int] | None = None,
                   dest: str = KWIN):
        conn = await self._connect()
        msg = Message(destination=dest, path=path, interface=iface, member=member,
                      signature=signature, body=body or [])
        if fds:
            msg.unix_fds = fds
        reply = await conn.call(msg)
        if reply.message_type == MessageType.ERROR:
            raise KwinError(f"{member} failed: {reply.error_name}: {reply.body[0] if reply.body else ''}")
        return reply.body

    async def get_prop(self, path: str, iface: str, prop: str):
        body = await self.call(path, "org.freedesktop.DBus.Properties", "Get",
                               "ss", [iface, prop])
        v = body[0]
        return v.value if hasattr(v, "value") else v

    # ---------------- KWin scripting RPC ----------------

    async def script(self, req: dict, timeout: float = 5.0):
        """Run one-shot KWin script; returns the JSON value it produced via callDBus."""
        async with self._script_lock:
            await self._connect()
            rid = f"dmcp{time.time_ns()}"
            base = Path(tempfile.gettempdir()) / f"desktop-mcp-{os.getuid()}"
            sdir = base / rid
            sdir.mkdir(parents=True, exist_ok=True)
            js = (_JS_TEMPLATE
                  .replace("__REQ__", json.dumps(req))
                  .replace("__RPCDEST__", self._rpc_name)
                  .replace("__RID__", rid))
            main_js = sdir / "main.js"
            main_js.write_text(js)
            fut = asyncio.get_running_loop().create_future()
            self._pending[rid] = fut
            try:
                # KWin's signature is loadScript(filePath, pluginName); filePath
                # must point AT main.js.
                await self.call("/Scripting", "org.kde.kwin.Scripting", "loadScript",
                                "ss", [str(main_js), rid])
                await self.call("/Scripting", "org.kde.kwin.Scripting", "start")
                if rid in self._delivered:  # delivered before we awaited
                    payload = self._delivered.pop(rid)
                else:
                    try:
                        payload = await asyncio.wait_for(fut, timeout)
                    except asyncio.TimeoutError:
                        raise KwinError(f"KWin script {req.get('op')} timed out") from None
                    finally:
                        self._pending.pop(rid, None)
                data = json.loads(payload)
                if isinstance(data, dict) and isinstance(data.get("data"), dict) \
                        and "__err" in data["data"]:
                    raise KwinError(str(data["data"]["__err"]))
                return data.get("data") if isinstance(data, dict) else data
            finally:
                try:
                    await self.call("/Scripting", "org.kde.kwin.Scripting", "unloadScript", "s", [rid])
                except KwinError:
                    pass
                shutil.rmtree(sdir, ignore_errors=True)

    # ---------------- monitors ----------------

    async def monitors(self) -> list[Monitor]:
        monitors = self._monitors_kscreen()
        if monitors:
            prios = [m.priority for m in monitors if m.priority is not None]
            if prios:
                # kscreen: the display priority with the lowest number wins ->
                # that is the user's main monitor (stable across focus changes)
                best = min(prios)
                for m in monitors:
                    m.primary = (m.priority == best)
            else:
                try:
                    active = await self.active_output()
                    for m in monitors:
                        m.primary = (m.name == active)
                except KwinError:
                    pass
            return monitors
        scr = await self.script({"op": "screens"})
        if scr:
            return [Monitor(name=s["name"] or f"screen{i}", model=None,
                            x=int(s["geometry"]["x"]), y=int(s["geometry"]["y"]),
                            width=int(s["geometry"]["w"]), height=int(s["geometry"]["h"]),
                            scale=float(s.get("scale") or 1.0),
                            primary=bool(s.get("primary")), enabled=True)
                    for i, s in enumerate(scr)]
        raise KwinError("could not enumerate monitors")

    async def active_output(self) -> str | None:
        """Output holding the active window/cursor — follows focus, NOT the
        user's main monitor (that is `primary`, from kscreen priority)."""
        try:
            return (await self.call("/KWin", "org.kde.KWin", "activeOutputName"))[0]
        except KwinError:
            return None

    def _monitors_kscreen(self) -> list[Monitor] | None:
        tool = shutil.which("kscreen-doctor")
        if not tool:
            return None
        try:
            out = subprocess.run([tool, "-o"], capture_output=True, text=True, timeout=10).stdout
        except Exception:
            return None
        out = re.sub(r"\x1b\[[0-9;]*m", "", out)
        monitors: list[Monitor] = []
        cur: dict[str, Any] | None = None
        rotations = {0: "None", 1: "Left", 2: "Inverted", 3: "Right"}
        for line in out.splitlines():
            line = line.strip()
            m = re.match(r"Output:\s+(\d+)\s+(\S+)\s+([0-9a-f-]+)", line)
            if m:
                if cur:
                    monitors.append(self._finish_monitor(cur))
                cur = {"id": m.group(1), "name": m.group(2), "enabled": False,
                       "connected": False, "x": 0, "y": 0, "w": 0, "h": 0,
                       "scale": 1.0, "mode": None, "rotation": None, "priority": None}
                continue
            if cur is None:
                continue
            if line == "enabled":
                cur["enabled"] = True
            elif line == "disabled":
                cur["enabled"] = False
            elif line.startswith("priority"):
                mm = re.match(r"priority\s+(\d+)", line)
                if mm:
                    cur["priority"] = int(mm.group(1))
            elif line.startswith("Geometry:"):
                mm = re.match(r"Geometry:\s*(-?\d+),\s*(-?\d+)\s+(\d+)x(\d+)", line)
                if mm:
                    cur["x"], cur["y"] = int(mm.group(1)), int(mm.group(2))
                    cur["w"], cur["h"] = int(mm.group(3)), int(mm.group(4))
            elif line.startswith("Scale:"):
                mm = re.match(r"Scale:\s*([\d.]+)", line)
                if mm:
                    cur["scale"] = float(mm.group(1))
            elif line.startswith("Rotation:"):
                mm = re.match(r"Rotation:\s*(\d+)", line)
                if mm:
                    cur["rotation"] = rotations.get(int(mm.group(1)), mm.group(1))
            elif line.startswith("Modes:"):
                # current mode is marked with '!' (preferred with '*')
                tokens = line.split()
                cur_tok = next((t for t in tokens if "!" in t),
                               next((t for t in tokens if t.endswith("*")), None))
                if cur_tok:
                    mm = re.search(r"(\d+x\d+@[\d.]+)", cur_tok)
                    if mm:
                        cur["mode"] = mm.group(1)
        if cur:
            monitors.append(self._finish_monitor(cur))
        monitors = [m for m in monitors if m.enabled and m.width > 0]
        return monitors or None

    @staticmethod
    def _finish_monitor(cur: dict) -> Monitor:
        return Monitor(name=cur["name"], model=cur.get("mode"),
                       x=cur["x"], y=cur["y"], width=cur["w"], height=cur["h"],
                       scale=cur["scale"], primary=False,
                       enabled=cur["enabled"], rotation=cur.get("rotation"),
                       priority=cur.get("priority"))

    # ---------------- windows ----------------

    async def windows(self) -> list[WinInfo]:
        raw = await self.script({"op": "windows"}) or []
        return [self._to_wininfo(w) for w in raw]

    @staticmethod
    def _to_wininfo(w: dict) -> WinInfo:
        g = w.get("geometry") or {}
        flags = w.get("flags") or {}
        wtype = None
        for key in ("normalWindow", "dialog", "dock", "desktopWindow", "menu",
                    "toolbar", "splash", "utility", "popupMenu", "tooltip", "notification"):
            if flags.get(key):
                wtype = key
                break
        return WinInfo(
            id=str(w.get("id")), title=w.get("caption"),
            wm_class=w.get("class"), pid=w.get("pid"),
            x=int(g.get("x", 0)), y=int(g.get("y", 0)),
            width=int(g.get("w", 0)), height=int(g.get("h", 0)),
            minimized=bool(w.get("minimized")), active=bool(w.get("active")),
            fullscreen=bool(w.get("fullScreen")), keep_above=bool(w.get("keepAbove")),
            on_all_desktops=bool(w.get("onAllDesktops")),
            maximize_mode=w.get("maximizeMode"),
            closeable=w.get("closeable"),
            win_type=wtype,
            raw={"desktops": w.get("desktops"), "flags": flags},
        )

    async def active_window(self) -> WinInfo | None:
        w = await self.script({"op": "active"})
        return self._to_wininfo(w) if w else None

    async def window_info(self, window: str) -> WinInfo:
        wins = await self.windows()
        for w in wins:
            if w.id == str(window):
                return w
        hits = [w for w in wins if w.title and str(window).lower() in w.title.lower()]
        if len(hits) == 1:
            return hits[0]
        if len(hits) > 1:
            raise KwinError(f"ambiguous window {window!r}: {[(h.id, h.title) for h in hits][:8]}")
        raise KwinError(f"no window {window!r} (use list_windows)")

    async def activate(self, window: str) -> None:
        await self.script({"op": "activate", "window": str(window)})

    async def close(self, window: str) -> None:
        try:
            await self.script({"op": "close", "window": str(window)})
        except KwinError:
            # older KWin without the Window.closeWindow() slot: focus + Alt+F4
            w = await self.window_info(window)
            await self.script({"op": "activate", "window": w.id})
            await asyncio.sleep(0.2)
            inj = await self.get_injector()
            await asyncio.to_thread(inj.press_chord, "alt+f4")

    async def minimize(self, window: str, minimize: bool = True) -> WinInfo:
        return self._to_wininfo(await self.script({"op": "minimize", "window": str(window), "value": minimize}))

    async def set_maximize(self, window: str, mode: str) -> WinInfo:
        if mode not in ("restore", "vertical", "horizontal", "full"):
            raise KwinError("mode must be restore|vertical|horizontal|full")
        return self._to_wininfo(await self.script({"op": "maximize", "window": str(window), "mode": mode}))

    async def set_fullscreen(self, window: str, on: bool) -> WinInfo:
        return self._to_wininfo(await self.script({"op": "fullscreen", "window": str(window), "value": on}))

    async def set_keep_above(self, window: str, on: bool) -> WinInfo:
        return self._to_wininfo(await self.script({"op": "keepabove", "window": str(window), "value": on}))

    async def move_resize(self, window: str, x: int | None, y: int | None,
                          width: int | None, height: int | None) -> WinInfo:
        req: dict = {"op": "geometry", "window": str(window)}
        if x is not None:
            req["x"] = int(x)
        if y is not None:
            req["y"] = int(y)
        if width is not None:
            req["width"] = int(width)
        if height is not None:
            req["height"] = int(height)
        info = self._to_wininfo(await self.script(req))
        # kwin applies moves/resizes asynchronously; follow until settled
        want = (x, y, width, height)
        for _ in range(10):
            got = (info.x, info.y, info.width, info.height)
            if all(b is None or (a is not None and abs(a - b) <= 12)
                   for a, b in zip(got, want)):
                break
            await asyncio.sleep(0.15)
            info = await self.window_info(window)
        return info

    async def set_desktop(self, window: str, desktop: str) -> None:
        if desktop in ("all", "*"):
            await self.script({"op": "set_desktop", "window": str(window), "all": True})
        else:
            desktops = await self.desktops()
            hit = next((d for d in desktops if d["id"] == desktop or str(d["num"]) == str(desktop)
                        or d["name"] == desktop), None)
            if not hit:
                raise KwinError(f"unknown desktop {desktop!r}")
            await self.script({"op": "set_desktop", "window": str(window), "desktop": hit["id"]})

    # ---------------- virtual desktops ----------------

    async def desktops(self) -> list[dict]:
        data = await self.get_prop("/VirtualDesktopManager", "org.kde.KWin.VirtualDesktopManager", "desktops")
        current = await self.get_prop("/VirtualDesktopManager", "org.kde.KWin.VirtualDesktopManager", "current")
        return [{"num": int(n), "id": str(i), "name": str(nm), "current": str(i) == str(current)}
                for n, i, nm in data]

    async def switch_desktop(self, desktop: str) -> None:
        hits = [d for d in await self.desktops()
                if d["id"] == str(desktop) or str(d["num"]) == str(desktop) or d["name"] == str(desktop)]
        if not hits:
            raise KwinError(f"unknown desktop {desktop!r}")
        await self.set_prop("/VirtualDesktopManager", "org.kde.KWin.VirtualDesktopManager",
                            "current", "s", hits[0]["id"])

    # ---------------- pointer ----------------

    async def cursor_position(self) -> tuple[int, int] | None:
        try:
            p = await self.script({"op": "cursor"})
            if p:
                return int(p["x"]), int(p["y"])
        except KwinError:
            pass
        inj = await self.get_injector()
        return inj.last_pos if inj else None

    # ---------------- input ----------------

    async def get_injector(self) -> Injector:
        async with self._injector_lock:
            if self._injector is None:
                if not uinput_available():
                    raise KwinError(
                        "/dev/uinput is not writable by this user, so input injection is "
                        "unavailable. Run install.sh / see README for the setup.")
                inj = Injector()
                try:
                    inj.set_bounds(self.desktop_bounds(await self.monitors()))
                except KwinError:
                    inj.set_bounds((0, 0, 3840, 1080))  # conservative fallback
                self._injector = inj
            return self._injector

    # ---------------- screenshots ----------------

    async def capture(self, mode: str, monitor: str | None = None, window: str | None = None,
                      region: tuple[int, int, int, int] | None = None,
                      include_cursor: bool = False) -> CapResult:
        try:
            return await self._capture_ss2(mode, monitor, window, region, include_cursor)
        except KwinError as e:
            if "NoAuthorized" not in str(e):
                raise
            log.warning("ScreenShot2 unauthorized (%s), falling back to spectacle", e)
            return await self._capture_spectacle(mode, monitor, window, region, include_cursor)

    async def _capture_ss2(self, mode, monitor, window, region, include_cursor) -> CapResult:
        import ctypes
        libc = ctypes.CDLL("libc.so.6")
        memfd = libc.memfd_create(b"desktop-mcp-cap", 0)
        if memfd < 0:
            raise KwinError("memfd_create failed")
        options = {"includeCursor": Variant("b", bool(include_cursor)),
                   "hide-caller-windows": Variant("b", False)}
        try:
            if mode == "workspace":
                member, sig, body = "CaptureWorkspace", "a{sv}h", [options, 0]
            elif mode == "screen":
                if not monitor:
                    mons = await self.monitors()
                    monitor = next((m.name for m in mons if m.primary), mons[0].name)
                member, sig, body = "CaptureScreen", "sa{sv}h", [monitor, options, 0]
            elif mode == "window":
                if not window:
                    raise KwinError("window required")
                member, sig, body = "CaptureWindow", "sa{sv}h", [str(window), options, 0]
            elif mode == "area":
                if not region:
                    raise KwinError("region required")
                x, y, w, h = region
                member, sig, body = "CaptureArea", "iiuua{sv}h", [x, y, int(w), int(h), options, 0]
            else:
                raise KwinError(f"bad capture mode {mode}")
            reply = await self.call(SS_PATH, SS_IFACE, member, sig, body, fds=[memfd])
            meta = {k: (v.value if isinstance(v, Variant) else v) for k, v in reply[0].items()}
            # KWin's writer thread may still be streaming into the memfd when
            # the D-Bus reply arrives -> wait until the full buffer landed.
            expected = int(meta.get("size") or int(meta["stride"]) * int(meta["height"]))
            deadline = time.monotonic() + 10
            size = 0
            while time.monotonic() < deadline:
                size = os.fstat(memfd).st_size
                if size >= expected:
                    break
                await asyncio.sleep(0.05)
            if size < expected:
                raise KwinError(f"incomplete capture: {size}/{expected} bytes")
            data = os.pread(memfd, expected, 0)
            return self._decode(meta, data, mode)
        finally:
            os.close(memfd)

    @staticmethod
    def _decode(meta: dict, data: bytes, mode: str) -> CapResult:
        import io
        from PIL import Image
        w, h = int(meta["width"]), int(meta["height"])
        stride = int(meta.get("stride") or w * 4)
        fmt = int(meta.get("format", meta.get("imageFormat", 6)))
        raw_mode, pil_mode = _QIMG_FORMATS.get(fmt, ("BGRA", "RGBA"))
        img = Image.frombytes(pil_mode, (w, h), data, "raw", raw_mode, stride)
        img = img.convert("RGB")  # screenshots are opaque; smaller PNGs
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        return CapResult(png=buf.getvalue(),
                         meta={"width": w, "height": h, "capture": mode})

    async def _capture_spectacle(self, mode, monitor, window, region, include_cursor) -> CapResult:
        if not self._spectacle:
            raise KwinError(
                "ScreenShot2 is not authorized for this process (run install.sh to "
                "register the .desktop entry) and no spectacle binary exists as fallback.")
        if mode == "window":
            raise KwinError(
                "background-window capture needs the ScreenShot2 authorization "
                "(run install.sh); the spectacle fallback only supports "
                "workspace/screen/area/active-window.")
        with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as f:
            out = f.name
        args = [self._spectacle, "-b", "-n", "-o", out]
        if mode == "workspace":
            args.append("-f")
        elif mode == "screen":
            args.append("-m")
        elif mode == "area":
            x, y, w, h = region
            args += ["-r", f"{x},{y},{w}x{h}"]
        elif mode == "activewindow":
            args.append("-a")
        try:
            proc = await asyncio.to_thread(subprocess.run, args, capture_output=True, timeout=30)
            if proc.returncode != 0 or not Path(out).exists():
                raise KwinError(f"spectacle failed: {proc.stderr.decode()[:300]}")
            png = Path(out).read_bytes()
        finally:
            Path(out).unlink(missing_ok=True)
        import io
        from PIL import Image
        img = Image.open(io.BytesIO(png))
        return CapResult(png=png,
                         meta={"width": img.width, "height": img.height,
                               "capture": mode, "via": "spectacle"})
