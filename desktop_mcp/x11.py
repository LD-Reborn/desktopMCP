"""X11 backend (python-xlib + uinput), used when the session is X11.

Also exposes true background interaction that X11 allows: synthetic key
events delivered straight to a specific window.

Note: under XWayland this backend sees only XWayland clients.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

from .backend import Backend, CapResult, Monitor, WinInfo
from .uinput import Injector, uinput_available

log = logging.getLogger("desktop-mcp.x11")

# X.h: #define AllPlanes 0xffffffff — python-xlib does not export it at all.
ALL_PLANES = 0xFFFFFFFF

try:
    from Xlib import X, display as xdisplay, error as xerror
    from Xlib.ext import xtest
    from Xlib.protocol import event as xevent
except Exception:  # pragma: no cover
    xdisplay = None


class X11Error(RuntimeError):
    pass


class X11Backend(Backend):
    name = "x11"

    def __init__(self) -> None:
        if xdisplay is None:
            raise X11Error("python3-xlib is not installed")
        self._d = None
        self._injector: Injector | None = None
        self._atom: dict[str, int] = {}
        self._mods: dict[str, int] = {}

    # ---------------- plumbing ----------------

    def _conn(self):
        if self._d is None:
            self._d = xdisplay.Display()
            # NOTE: Xlib.display.Display has no get_error_handler(); the old
            # probe for one raised AttributeError here and killed _conn()
            # before _setup_atoms() ever ran (every _NET_* lookup then died
            # with KeyError). Verified on KDE/GNOME/Sway/COSMIC XWayland.
            self._setup_atoms()
        return self._d

    def _setup_atoms(self) -> None:
        d = self._d
        for name in ("_NET_CLIENT_LIST", "_NET_CLIENT_LIST_STACKING", "_NET_ACTIVE_WINDOW",
                     "_NET_NUMBER_OF_DESKTOPS", "_NET_DESKTOP_NAMES", "_NET_CURRENT_DESKTOP",
                     "_NET_WM_NAME", "_NET_WM_STATE", "_NET_WM_STATE_HIDDEN",
                     "_NET_WM_STATE_MAXIMIZED_VERT", "_NET_WM_STATE_MAXIMIZED_HORZ",
                     "_NET_WM_STATE_FULLSCREEN", "_NET_WM_STATE_ABOVE",
                     "_NET_WM_DESKTOP", "_NET_WM_WINDOW_TYPE", "_NET_WM_PID",
                     "_NET_CLOSE_WINDOW", "_NET_MOVERESIZE_WINDOW",
                     "_NET_FRAME_EXTENTS", "UTF8_STRING", "WM_STATE", "WM_NAME"):
            self._atom[name] = d.intern_atom(name)

    async def _run(self, fn, *args):
        return await asyncio.to_thread(fn, *args)

    def _root(self):
        return self._conn().screen().root

    def _send_msg(self, win, atom: int, mask: int, data: list[int]):
        d = self._conn()
        data = list(data)
        for build in (
            # python-xlib 0.31 spelling
            lambda dd: xevent.ClientMessage(window=win, client_data=(32, dd),
                                            message_type=atom),
            # python-xlib >= 0.33 renamed the fields…
            lambda dd: xevent.ClientMessage(window=win, data=(32, dd),
                                            client_type=atom),
            # …and validates the full 20-LONG EWMH payload
            lambda dd: xevent.ClientMessage(window=win, data=(32, (dd + [0] * 20)[:20]),
                                            client_type=atom),
        ):
            try:
                ev = build(data)
                break
            except (TypeError, Exception):  # noqa: BLE001
                continue
        else:
            raise X11Error("cannot construct ClientMessage with this python-xlib")
        win.send_event(event=ev, event_mask=mask)
        d.flush()

    def _get_window_prop(self, win, atom: int, a_type=None):
        try:
            return win.get_full_property(atom, a_type or X.AnyPropertyType)
        except Exception:
            return None

    def _atom_name(self, value: int) -> str:
        try:
            return self._conn().get_atom_name(value) or ""
        except Exception:
            return ""

    # ---------------- enumeration ----------------

    def _sync_monitors(self) -> list[Monitor]:
        d = self._conn()
        out: list[Monitor] = []
        try:
            scr = d.xinerama_query_screens()
            for i, s in enumerate(scr):
                out.append(Monitor(name=s.__dict__.get("name", f"x{i}"), model=None,
                                   x=s.x_origin, y=s.y_origin, width=s.width, height=s.height,
                                   primary=(s.x_origin == 0 and s.y_origin == 0)))
            # name via RandR if present
            try:
                rr = d.xrandr_get_screen_resources(d.screen().root).resources
                names = [d.xrandr_get_output_name(o, True) for o in rr.outputs]
                for m, n in zip(out, names):
                    if n:
                        m.name = n.decode(errors="replace")
            except Exception:
                pass
            return out
        except Exception:
            s = d.screen()
            return [Monitor(name="x0", model=None, x=0, y=0,
                            width=s.width_in_pixels, height=s.height_in_pixels, primary=True)]

    def _sync_windows(self) -> list[WinInfo]:
        d = self._conn()
        root = d.screen().root
        ids = self._get_window_prop(root, self._atom["_NET_CLIENT_LIST"], X.AnyPropertyType)
        ids = list(ids.value) if ids else []
        active_prop = self._get_window_prop(root, self._atom["_NET_ACTIVE_WINDOW"])
        active = int(active_prop.value[0]) if active_prop and len(active_prop.value) else 0
        out = []
        for wid in ids:
            win = d.create_resource_object("window", wid)
            w = self._sync_wininfo(win, wid, active)
            if w is not None:
                out.append(w)
        return out

    def _sync_wininfo(self, win, wid: int, active: int) -> WinInfo | None:
        d = self._conn()
        try:
            title = None
            p = self._get_window_prop(win, self._atom["_NET_WM_NAME"], self._atom["UTF8_STRING"])
            if p:
                title = p.value.decode(errors="replace") if isinstance(p.value, bytes) else str(p.value)
            if not title:
                # legacy clients (xterm, SDL, …) only set WM_NAME/STRING
                p = self._get_window_prop(win, self._atom["WM_NAME"], X.AnyPropertyType)
                if p is not None and p.value:
                    title = p.value.decode(errors="replace") if isinstance(p.value, bytes) \
                        else str(p.value)
            wm_class = None
            try:
                c = win.get_wm_class()
                wm_class = c[1] if c else None
            except Exception:
                pass
            pid = None
            p = self._get_window_prop(win, self._atom["_NET_WM_PID"])
            if p:
                pid = int(p.value[0])
            geo = None
            try:
                g = win.get_geometry()
                root_w = d.screen().root
                # NOTE argument direction: translate_coords converts a point
                # FROM the argument window INTO self, so ask the ROOT to map
                # the window's origin (win.translate_coords(root, ...) would
                # return the negated root position).
                r = root_w.translate_coords(win, 0, 0)
                tx, ty = r if isinstance(r, tuple) else (r.x, r.y)
                geo = (tx, ty, g.width, g.height)
            except Exception:
                pass
            states = []
            p = self._get_window_prop(win, self._atom["_NET_WM_STATE"])
            if p:
                states = [self._atom_name(v) for v in p.value]
            wtype = None
            p = self._get_window_prop(win, self._atom["_NET_WM_WINDOW_TYPE"])
            if p:
                wtype = self._atom_name(int(p.value[0])).replace("_NET_WM_WINDOW_TYPE_", "").lower()
            return WinInfo(
                id=str(wid), title=title, wm_class=wm_class, pid=pid,
                x=geo[0] if geo else None, y=geo[1] if geo else None,
                width=geo[2] if geo else None, height=geo[3] if geo else None,
                minimized="_NET_WM_STATE_HIDDEN" in states,
                active=(wid == active),
                fullscreen="_NET_WM_STATE_FULLSCREEN" in states,
                keep_above="_NET_WM_STATE_ABOVE" in states,
                maximize_mode=3 if {"_NET_WM_STATE_MAXIMIZED_VERT", "_NET_WM_STATE_MAXIMIZED_HORZ"} <= set(states) else 0,
                win_type=wtype,
                raw={"states": states},
            )
        except Exception:
            return None

    async def monitors(self) -> list[Monitor]:
        return await self._run(self._sync_monitors)

    async def windows(self) -> list[WinInfo]:
        return await self._run(self._sync_windows)

    def _sync_active(self) -> WinInfo | None:
        d = self._conn()
        p = self._get_window_prop(d.screen().root, self._atom["_NET_ACTIVE_WINDOW"])
        if not p or not len(p.value):
            return None
        wid = int(p.value[0])
        if wid == 0:
            return None
        win = d.create_resource_object("window", wid)
        return self._sync_wininfo(win, wid, wid)

    async def active_window(self) -> WinInfo | None:
        return await self._run(self._sync_active)

    async def window_info(self, window: str) -> WinInfo:
        wins = await self.windows()
        for w in wins:
            if w.id == str(window):
                return w
        hits = [w for w in wins if w.title and str(window).lower() in w.title.lower()]
        if len(hits) == 1:
            return hits[0]
        if len(hits) > 1:
            raise X11Error(f"ambiguous window {window!r}: {[(h.id, h.title) for h in hits][:8]}")
        raise X11Error(f"no window {window!r}")

    # ---------------- virtual desktops ----------------

    def _sync_desktops(self) -> list[dict]:
        d = self._conn()
        root = d.screen().root
        n = self._get_window_prop(root, self._atom["_NET_NUMBER_OF_DESKTOPS"])
        count = int(n.value[0]) if n else 1
        names_p = self._get_window_prop(root, self._atom["_NET_DESKTOP_NAMES"], self._atom["UTF8_STRING"])
        names = names_p.value.split(b"\0") if names_p and isinstance(names_p.value, bytes) else []
        names = [x.decode(errors="replace") for x in names if x]
        cur = self._get_window_prop(root, self._atom["_NET_CURRENT_DESKTOP"])
        cur_i = int(cur.value[0]) if cur else 0
        return [{"num": i, "id": str(i), "name": names[i] if i < len(names) else f"desktop {i}",
                 "current": i == cur_i} for i in range(count)]

    async def desktops(self) -> list[dict]:
        return await self._run(self._sync_desktops)

    async def switch_desktop(self, desktop: str) -> None:
        ds = await self.desktops()
        numeric = str(desktop).lstrip("-").isdigit()

        def match(x):
            if x["id"] == str(desktop) or x["name"] == str(desktop):
                return True
            return numeric and x["num"] == int(desktop)

        hit = next((x for x in ds if match(x)), None)
        if not hit:
            raise X11Error(f"unknown desktop {desktop!r}")
        def go():
            self._send_msg(self._root(), self._atom["_NET_CURRENT_DESKTOP"],
                           X.SubstructureRedirectMask | X.SubstructureNotifyMask,
                           [hit["num"], X.CurrentTime, 0, 0, 0])
        await self._run(go)

    # ---------------- window management ----------------

    def _wm_state(self, wid: str, action: int, state_atom: str):
        d = self._conn()
        win = d.create_resource_object("window", int(wid))
        self._send_msg(win, self._atom["_NET_WM_STATE"],
                       X.SubstructureNotifyMask | X.SubstructureRedirectMask,
                       [action, self._atom[state_atom], 0, 1, 0])

    async def activate(self, window: str) -> None:
        w = await self.window_info(window)
        def go():
            self._send_msg(self._root(), self._atom["_NET_ACTIVE_WINDOW"],
                           X.SubstructureRedirectMask | X.SubstructureNotifyMask,
                           [int(w.id), 2, X.CurrentTime, 0, 0])  # 2 = page (from MCP)
        await self._run(go)

    async def close(self, window: str) -> None:
        w = await self.window_info(window)
        def go():
            d = self._conn()
            win = d.create_resource_object("window", int(w.id))
            delete = None
            try:
                protos = win.get_wm_protocols()
                plist = getattr(protos, "protocols", protos) or []  # 0.33: bare array
                names = [d.get_atom_name(a) for a in plist]
                if "WM_DELETE_WINDOW" in names:
                    delete = d.intern_atom("WM_DELETE_WINDOW")
            except Exception:
                pass
            if delete is not None:
                # direct WM_PROTOCOLS delete: works on plain WMs and XWayland
                # xwm, which often ignore _NET_CLOSE_WINDOW on root
                self._send_msg(win, d.intern_atom("WM_PROTOCOLS"), 0,
                               [delete, X.CurrentTime, 0, 0, 0])
            else:
                self._send_msg(self._root(), self._atom["_NET_CLOSE_WINDOW"],
                               X.SubstructureNotifyMask | X.SubstructureRedirectMask,
                               [int(w.id), 2, 0, 0, 0])
        await self._run(go)

    async def minimize(self, window: str, minimize: bool = True) -> WinInfo:
        w = await self.window_info(window)
        await self._run(self._wm_state, w.id, 1 if minimize else 0, "_NET_WM_STATE_HIDDEN")
        return await self.window_info(window)

    async def set_maximize(self, window: str, mode: str) -> WinInfo:
        w = await self.window_info(window)
        vert = mode in ("vertical", "full")
        horz = mode in ("horizontal", "full")
        restore = mode == "restore"
        act = 0 if restore else 1
        for flag, on in (("_NET_WM_STATE_MAXIMIZED_VERT", vert),
                         ("_NET_WM_STATE_MAXIMIZED_HORZ", horz)):
            if on or restore:
                await self._run(self._wm_state, w.id, act, flag)
        return await self.window_info(window)

    async def set_fullscreen(self, window: str, on: bool) -> WinInfo:
        w = await self.window_info(window)
        await self._run(self._wm_state, w.id, 1 if on else 0, "_NET_WM_STATE_FULLSCREEN")
        return await self.window_info(window)

    async def set_keep_above(self, window: str, on: bool) -> WinInfo:
        w = await self.window_info(window)
        await self._run(self._wm_state, w.id, 1 if on else 0, "_NET_WM_STATE_ABOVE")
        return await self.window_info(window)

    async def move_resize(self, window: str, x, y, width, height) -> WinInfo:
        w = await self.window_info(window)

        def get_extents():
            win = self._conn().create_resource_object("window", int(w.id))
            try:
                r = self._get_window_prop(win, self._atom["_NET_FRAME_EXTENTS"])
                if r and getattr(r, "value", None) and len(r.value) == 4:
                    return tuple(int(v) for v in r.value)  # l,r,t,b
            except Exception:
                pass
            return (0, 0, 0, 0)

        ext = await self._run(get_extents)

        def ewmh():
            # _NET_MOVERESIZE_WINDOW speaks frame coordinates; some WMs
            # (openbox) only honor it with position hints set, hence the
            # frame-configure fallback below.
            flags = ((1 << 8) if x is not None else 0) \
                | ((1 << 9) if y is not None else 0) \
                | ((1 << 10) if width is not None else 0) \
                | ((1 << 11) if height is not None else 0)
            if not flags:
                return
            fx = int(x) - ext[0] if x is not None else 0
            fy = int(y) - ext[2] if y is not None else 0
            self._send_msg(self._root(), self._atom["_NET_MOVERESIZE_WINDOW"],
                           0, [flags, fx, fy, width or 0, height or 0])
            self._conn().flush()
        await self._run(ewmh)
        want = (x, y, width, height)

        def close(info) -> bool:
            return all(b is None or (a is not None and abs(a - b) <= 12)
                       for a, b in zip((info.x, info.y, info.width, info.height),
                                       want))

        info = w
        for _ in range(6):
            info = await self.window_info(window)
            if close(info):
                return info
            await asyncio.sleep(0.15)

        def raw():
            d = self._conn()
            root_w = d.screen().root
            win = d.create_resource_object("window", int(w.id))
            try:
                par = win.query_tree().parent
                pid = int(getattr(par, "id", par))
            except Exception:
                pid = root_w.id
            if pid != root_w.id:
                # Reparenting WM: move/size the WM *frame* so the client lands
                # at the requested root geometry. Use live root-translated
                # offsets instead of frame extents -> correct even for nested
                # frame windows or WMs that omit _NET_FRAME_EXTENTS.
                frame = d.create_resource_object("window", pid)
                cr = root_w.translate_coords(win, 0, 0)
                fr = root_w.translate_coords(frame, 0, 0)
                f = frame.get_geometry()
                cg = win.get_geometry()
                kw = {}
                if x is not None:
                    kw["x"] = f.x + int(x) - cr.x
                if y is not None:
                    kw["y"] = f.y + int(y) - cr.y
                if width is not None:
                    kw["width"] = int(width) + (f.width - cg.width)
                if height is not None:
                    kw["height"] = int(height) + (f.height - cg.height)
                if kw:
                    frame.configure(**kw)
                # let the frame settle, then pin the client size exactly
                d.sync()
                kw = {}
                if width is not None:
                    kw["width"] = int(width)
                if height is not None:
                    kw["height"] = int(height)
                if kw:
                    win.configure(**kw)
            else:
                kw = {}
                if x is not None:
                    kw["x"] = int(x)
                if y is not None:
                    kw["y"] = int(y)
                if width is not None:
                    kw["width"] = int(width)
                if height is not None:
                    kw["height"] = int(height)
                if kw:
                    win.configure(**kw)
            d.flush()
        await self._run(raw)
        for _ in range(5):
            info = await self.window_info(window)
            if all(b is None or (a is not None and abs(a - b) <= 12)
                   for a, b in zip((info.x, info.y, info.width, info.height),
                                   want)):
                break
            await asyncio.sleep(0.15)
        return info

    async def set_desktop(self, window: str, desktop: str) -> None:
        w = await self.window_info(window)
        target = 0xFFFFFFFF if desktop in ("all", "*") else int(desktop)
        def go():
            win = self._conn().create_resource_object("window", int(w.id))
            self._send_msg(win, self._atom["_NET_WM_DESKTOP"],
                           X.SubstructureNotifyMask | X.SubstructureRedirectMask,
                           [target, 2, 0, 0, 0])
        await self._run(go)

    # ---------------- pointer / keyboard ----------------

    async def get_injector(self) -> Injector | None:
        if self._injector is None:
            if not uinput_available():
                return None  # XTEST fallback is used instead
            inj = Injector()
            inj.set_bounds(self.desktop_bounds(await self.monitors()))
            self._injector = inj
        return self._injector

    # XTEST fallbacks for input when /dev/uinput is not writable
    async def input_move(self, x=None, y=None, dx=None, dy=None) -> None:
        inj = await self.get_injector()
        if inj is not None:
            return await super().input_move(x, y, dx, dy)

        def go():
            d = self._conn()
            if dx is not None or dy is not None:
                p = d.screen().root.query_pointer()
                xtest.fake_input(d, X.MotionNotify, root_x=p.root_x + (dx or 0),
                                 root_y=p.root_y + (dy or 0))
            else:
                xtest.fake_input(d, X.MotionNotify, root_x=int(x), root_y=int(y))
            d.flush()
        await self._run(go)

    async def input_click(self, button: str = "left", x=None, y=None, double=False) -> None:
        inj = await self.get_injector()
        if inj is not None:
            return await super().input_click(button, x, y, double)
        bmap = {"left": 1, "middle": 2, "right": 3, "back": 8, "forward": 9}
        b = bmap[button]

        def go():
            d = self._conn()
            if x is not None and y is not None:
                xtest.fake_input(d, X.MotionNotify, root_x=int(x), root_y=int(y))
            for down in (True, False):
                xtest.fake_input(d, X.ButtonPress if down else X.ButtonRelease, b)
            if double:
                for down in (True, False):
                    xtest.fake_input(d, X.ButtonPress if down else X.ButtonRelease, b)
            d.flush()
        await self._run(go)

    async def input_scroll(self, vertical: int = 0, horizontal: int = 0, x=None, y=None) -> None:
        inj = await self.get_injector()
        if inj is not None:
            return await super().input_scroll(vertical, horizontal, x, y)

        def go():
            d = self._conn()
            if x is not None and y is not None:
                xtest.fake_input(d, X.MotionNotify, root_x=int(x), root_y=int(y))
            for btn, times in ((4, vertical), (5, -vertical), (6, horizontal), (7, -horizontal)):
                for _ in range(abs(times)):
                    xtest.fake_input(d, X.ButtonPress, btn)
                    xtest.fake_input(d, X.ButtonRelease, btn)
            d.flush()
        await self._run(go)

    async def input_type_text(self, text: str, char_delay: float = 0.01) -> None:
        inj = await self.get_injector()
        if inj is not None:
            return await super().input_type_text(text, char_delay)

        def go():
            from Xlib import XK
            d = self._conn()
            shift_kc = d.keysym_to_keycode(XK.XK_Shift_L)
            shift_down = False
            for ch in text:
                ks = XK.XK_lower(ch) if ch.isalpha() else ord(ch)
                kc = d.keysym_to_keycode(ks)
                if not kc:
                    ks2 = XK.XK_to_lower(ord(ch))
                    kc = d.keysym_to_keycode(ks2)
                    if not kc:
                        continue
                    need_shift = True
                else:
                    # uppercase letter or symbol needing shift?
                    key_sym = d.keycode_to_keysym(kc, 0)
                    need_shift = (ch.isalpha() and ch.isupper()) or key_sym != ks
                if need_shift and not shift_down:
                    xtest.fake_input(d, X.KeyPress, shift_kc)
                    shift_down = True
                elif not need_shift and shift_down:
                    xtest.fake_input(d, X.KeyRelease, shift_kc)
                    shift_down = False
                xtest.fake_input(d, X.KeyPress, kc)
                xtest.fake_input(d, X.KeyRelease, kc)
                if char_delay:
                    time.sleep(char_delay)
            if shift_down:
                xtest.fake_input(d, X.KeyRelease, shift_kc)
            d.flush()
        await self._run(go)

    async def input_press(self, spec: str) -> None:
        inj = await self.get_injector()
        if inj is not None:
            return await super().input_press(spec)

        def go():
            from Xlib import XK
            from .keymap import parse_chord, keysym_for_name
            d = self._conn()
            mods, main = parse_chord(spec)
            mod_kcs = [d.keysym_to_keycode(getattr(XK, f"XK_{m}", None) or 0) for m in mods]
            if len(main) == 1:
                main_kc = d.keysym_to_keycode(ord(main)) or d.keysym_to_keycode(XK.XK_to_lower(ord(main)))
                need_shift = main.isupper()
            else:
                try:
                    name_ks = keysym_for_name(main)
                except KeyError:
                    name_ks = getattr(XK, "XK_" + main, 0)
                main_kc = d.keysym_to_keycode(name_ks)
                need_shift = False
            shift_kc = d.keysym_to_keycode(XK.XK_Shift_L)
            held = [k for k in mod_kcs if k]
            if need_shift:
                held.append(shift_kc)
            try:
                for k in held:
                    xtest.fake_input(d, X.KeyPress, k)
                if main_kc:
                    xtest.fake_input(d, X.KeyPress, main_kc)
                    xtest.fake_input(d, X.KeyRelease, main_kc)
            finally:
                for k in reversed(held):
                    xtest.fake_input(d, X.KeyRelease, k)
            d.flush()
        await self._run(go)

    def _xtest_button(self, button: int, down: bool):
        d = self._conn()
        xtest.fake_input(d, X.ButtonPress if down else X.ButtonRelease, button, X.CurrentTime)
        d.flush()

    def _xtest_key(self, keycode: int, down: bool):
        d = self._conn()
        xtest.fake_input(d, X.KeyPress if down else X.KeyRelease, keycode, X.CurrentTime)
        d.flush()

    async def cursor_position(self) -> tuple[int, int] | None:
        def go():
            p = self._root().query_pointer()
            return p.root_x, p.root_y
        try:
            return await self._run(go)
        except Exception:
            inj = await self.get_injector()
            return inj.last_pos if inj else None

    async def send_keys_to_window(self, window: str, events: list[dict]) -> None:
        """Synthetic KeyPress/KeyRelease to a specific window (classic XSendEvent)."""
        w = await self.window_info(window)

        def go():
            d = self._conn()
            win = d.create_resource_object("window", int(w.id))
            from Xlib import XK
            for e in events:
                keysym = e["keysym"]
                kc = d.keysym_to_keycode(keysym)
                if not kc:
                    continue
                ev = xevent.KeyPress(detail=kc, time=X.CurrentTime, root=d.screen().root,
                                     event=win, child=None, same_screen=True,
                                     root_x=0, root_y=0, event_x=0, event_y=0,
                                     state=0) if e["press"] else xevent.KeyRelease(
                    detail=kc, time=X.CurrentTime, root=d.screen().root, event=win,
                    child=None, same_screen=True, root_x=0, root_y=0, event_x=0,
                    event_y=0, state=0)
                win.send_event(event=ev, propagate=False, event_mask=X.KeyPressMask | X.KeyReleaseMask)
            d.flush()
        await self._run(go)

    # ---------------- capture ----------------

    def _ximage_to_png(self, xi, w: int | None = None, h: int | None = None) -> bytes:
        """Decode a GetImage reply into PNG.

        python-xlib 0.31 wraps replies in an XImage with get_as_image();
        python-xlib >= 0.33 returns the raw reply (.data bytes + _data dict,
        which unfortunately lacks width/height -> caller passes them).
        """
        import io
        from PIL import Image
        conv = getattr(xi, "get_as_image", None)
        if callable(conv) and hasattr(xi, "width"):
            raw = conv("BGRA")
            img = Image.frombytes("RGBA", (xi.width, xi.height), raw, "raw", "BGRA")
        else:
            def fld(name):
                v = getattr(xi, name, None)
                if v is None:
                    d = getattr(xi, "_data", None)
                    if isinstance(d, dict):
                        v = d.get(name)
                return v
            data = fld("data")
            w, h = fld("width") or w, fld("height") or h
            if data is None or not w or not h:
                raise X11Error(f"cannot decode XImage reply {type(xi).__name__}")
            stride = len(data) // int(h)
            img = Image.frombytes("RGB", (int(w), int(h)), data, "raw", "BGRX", stride)
        img = img.convert("RGB")
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        return buf.getvalue()

    def _grab_screen_pixels(self, d, x, y, w, h):
        """Screen grab preferring the COMPOSITE overlay window: plain root
        GetImage raises BadMatch on XWayland and misses the compositor output
        on redirected X11; the overlay always holds the final composited
        screen wherever COMPOSITE exists (XWayland, KDE/X11, GNOME/X11…)."""
        try:
            import Xlib.ext.composite  # noqa: F401  (registers ext methods)
            ow = d.screen().root.composite_get_overlay_window()
            ow = getattr(ow, "overlay_window", None) or getattr(ow, "overlay_win", None)
            if not hasattr(ow, "get_image"):
                ow = d.create_resource_object("window", int(ow))
            return ow.get_image(x, y, w, h, format=X.ZPixmap, plane_mask=ALL_PLANES)
        except Exception:
            return d.screen().root.get_image(x, y, w, h,
                                             format=X.ZPixmap, plane_mask=ALL_PLANES)

    async def capture(self, mode, monitor=None, window=None, region=None,
                      include_cursor: bool = False) -> CapResult:
        def go():
            d = self._conn()
            if mode == "window":
                if not window:
                    raise X11Error("window required")
                win = d.create_resource_object("window", int(window))
                g = win.get_geometry()
                # NOTE kwargs required: python-xlib >= 1.0 reordered get_image to
                # (x, y, w, h, format, plane_mask); 0.31 had plane_mask before format.
                xi = win.get_image(0, 0, g.width, g.height,
                                   format=X.ZPixmap, plane_mask=ALL_PLANES)
                return self._ximage_to_png(xi, g.width, g.height), {
                    "width": g.width, "height": g.height,
                    "capture": "window",
                    "note": "direct window grab; occluded parts included, "
                            "unredirected content may be black"}
            if mode == "area" and region:
                x, y, w, h = region
            elif mode == "screen" and monitor:
                mons = self._sync_monitors()
                m = next((m for m in mons if m.name == monitor), mons[0])
                x, y, w, h = m.x, m.y, m.width, m.height
            else:  # workspace
                s = d.screen()
                x, y = 0, 0
                mons = self._sync_monitors()
                bx, by, bw, bh = self.desktop_bounds(mons)
                x, y, w, h = bx, by, bw, bh
            xi = self._grab_screen_pixels(d, x, y, w, h)
            return self._ximage_to_png(xi, w, h), {"width": w, "height": h,
                                                   "capture": mode}
        png, meta = await self._run(go)
        return CapResult(png=png, meta=meta)
