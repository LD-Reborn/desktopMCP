"""Hyprland backend.

- Everything via `hyprctl -j` JSON (monitors/clients/activewindow/workspaces)
  and `hyprctl dispatch` for window ops; socket lives at
  $XDG_RUNTIME_DIR/hypr/$HYPRLAND_INSTANCE_SIGNATURE/.socket.sock.
- Screenshots: grim (wlr-screencopy) — verified on Hyprland 0.57.
- Input: uinput.
- Divergences from KWin: no minimize (raise), maximize "full" == fullscreen,
  dispatch-based move/resize act on the focused window so we focus first.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import subprocess

from .backend import Backend, CapResult, Monitor, NotSupportedError, WinInfo
from .grimcap import grim_capture
from .uinput import Injector, uinput_available

log = logging.getLogger("desktop-mcp.hyprland")


class HyprlandError(RuntimeError):
    pass


class HyprlandBackend(Backend):
    name = "hyprland"

    def __init__(self) -> None:
        self._hyprctl = shutil.which("hyprctl")
        if not self._hyprctl:
            raise HyprlandError("hyprctl is not installed")
        self._injector: Injector | None = None
        self._injector_lock = asyncio.Lock()

    # ---------------- hyprctl plumbing ----------------

    async def _ctl(self, *args: str) -> object:
        proc = await asyncio.to_thread(
            subprocess.run, [self._hyprctl, *args],
            capture_output=True, timeout=15)
        if proc.returncode != 0:
            raise HyprlandError(f"hyprctl {' '.join(args)} failed: "
                                f"{proc.stderr.decode()[:200]}")
        out = proc.stdout.decode().strip()
        if "-j" in args:
            try:
                return json.loads(out) if out else None
            except json.JSONDecodeError as e:
                raise HyprlandError(f"hyprctl {args[0]}: bad JSON: {e}") from e
        return out

    async def _dispatch(self, command: str) -> None:
        out = await self._ctl("dispatch", command)
        # hyprctl reports "ok" per dispatched command
        if isinstance(out, str) and out and "ok" not in out:
            raise HyprlandError(f"dispatch {command!r}: {out[:200]}")

    async def _dispatch_lua(self, expr: str) -> None:
        """Hyprland >= 0.55: dispatch takes Lua dispatcher expressions
        (hl.dsp.*) instead of legacy strings; errors come back as text."""
        proc = await asyncio.to_thread(
            subprocess.run, [self._hyprctl, "dispatch", expr],
            capture_output=True, timeout=15)
        out = (proc.stdout.decode() + proc.stderr.decode()).strip()
        if proc.returncode != 0 or "error" in out.lower():
            raise HyprlandError(f"dispatch {expr!r}: {out[:200]}")

    async def _dispatch_compat(self, legacy: str, lua: str) -> None:
        """Try the legacy string dispatcher first (Hyprland <= 0.54), fall
        back to the Lua hl.dsp API (>= 0.55)."""
        try:
            await self._dispatch(legacy)
            return
        except HyprlandError:
            pass
        await self._dispatch_lua(lua)

    async def _find(self, window: str) -> dict:
        clients = await self._ctl("clients", "-j") or []
        for c in clients:
            if c.get("address") == window:
                return c
        hits = [c for c in clients
                if c.get("title") and str(window).lower() in c["title"].lower()]
        if len(hits) == 1:
            return hits[0]
        if len(hits) > 1:
            raise HyprlandError(f"ambiguous window {window!r}: "
                                f"{[(h['address'], h['title']) for h in hits][:8]}")
        raise HyprlandError(f"no window {window!r} (use list_windows)")

    # ---------------- enumeration ----------------

    async def monitors(self) -> list[Monitor]:
        data = await self._ctl("monitors", "-j") or []
        monitors = []
        for m in data:
            if m.get("disabled"):
                continue
            monitors.append(Monitor(
                name=m.get("name") or "?",
                model=m.get("description") or None,
                x=int(m.get("x", 0)), y=int(m.get("y", 0)),
                width=int(m.get("width", 0)), height=int(m.get("height", 0)),
                scale=float(m.get("scale") or 1.0),
                primary=bool(m.get("primary")), enabled=True))
        if not monitors:
            raise HyprlandError("no enabled monitors reported by hyprctl")
        if not any(m.primary for m in monitors):
            focused = next((m for m in data if m.get("focused")), data[0])
            for m in monitors:
                m.primary = (m.name == focused.get("name"))
        return monitors

    async def active_output(self) -> str | None:
        data = await self._ctl("monitors", "-j") or []
        m = next((m for m in data if m.get("focused")), None)
        return m.get("name") if m else None

    @staticmethod
    def _to_wininfo(c: dict) -> WinInfo:
        at = c.get("at") or [0, 0]
        size = c.get("size") or [0, 0]
        ws = c.get("workspace") or {}
        return WinInfo(
            id=str(c.get("address")), title=c.get("title"),
            wm_class=c.get("class"), pid=c.get("pid"),
            x=int(at[0]), y=int(at[1]), width=int(size[0]), height=int(size[1]),
            minimized=False,  # hyprland has no minimized state
            active=bool(c.get("focused")),
            fullscreen=int(c.get("fullscreen") or 0) > 0,
            raw={"floating": c.get("floating"), "pseudo": c.get("pseudo"),
                 "workspace": ws.get("name"), "workspace_id": ws.get("id"),
                 "initial_class": c.get("initialClass")},
        )

    async def windows(self) -> list[WinInfo]:
        return [self._to_wininfo(c)
                for c in await self._ctl("clients", "-j") or []]

    async def active_window(self) -> WinInfo | None:
        c = await self._ctl("activewindow", "-j")
        return self._to_wininfo(c) if isinstance(c, dict) and c.get("address") else None

    async def window_info(self, window: str) -> WinInfo:
        return self._to_wininfo(await self._find(window))

    # ---------------- window management ----------------

    async def activate(self, window: str) -> None:
        c = await self._find(window)
        await self._dispatch_compat(
            f"focuswindow address:{c['address']}",
            f'hl.dsp.focus({{ window = "address:{c["address"]}" }})')

    async def close(self, window: str) -> None:
        c = await self._find(window)
        await self._dispatch_compat(
            f"closewindow address:{c['address']}",
            f'hl.dsp.window.close({{ window = "address:{c["address"]}" }})')

    async def minimize(self, window: str, minimize: bool = True) -> WinInfo:
        raise NotSupportedError(
            "Hyprland has no window minimize concept; 'hide' via "
            "dispatch movetoworkspacesilent is not equivalent. Input+uinput "
            "super-key workflows are the practical alternative.")

    async def set_maximize(self, window: str, mode: str) -> WinInfo:
        c = await self._find(window)
        if mode == "full":
            want = 1
        elif mode == "restore":
            want = 0
        else:
            raise NotSupportedError(
                "Hyprland: only 'full' and 'restore' supported "
                "(pseudo-tiling covers half-maximize workflows)")
        if int(c.get("fullscreen") or 0) != want:
            await self._dispatch_compat(
                f"focuswindow address:{c['address']}",
                f'hl.dsp.focus({{ window = "address:{c["address"]}" }})')
            await self._dispatch_compat("fullscreen 1",
                                        'hl.dsp.window.fullscreen({ mode = "fullscreen", action = "toggle" })')
        return await self.window_info(c["address"])

    async def set_fullscreen(self, window: str, on: bool) -> WinInfo:
        c = await self._find(window)
        if bool(int(c.get("fullscreen") or 0)) != bool(on):
            await self._dispatch_compat(
                f"focuswindow address:{c['address']}",
                f'hl.dsp.focus({{ window = "address:{c["address"]}" }})')
            await self._dispatch_compat("fullscreen 1",
                                        'hl.dsp.window.fullscreen({ mode = "fullscreen", action = "toggle" })')
        return await self.window_info(c["address"])

    async def move_resize(self, window: str, x: int | None, y: int | None,
                          width: int | None, height: int | None) -> WinInfo:
        c = await self._find(window)
        addr = c["address"]
        await self._dispatch_compat(
            f"focuswindow address:{addr}",
            f'hl.dsp.focus({{ window = "address:{addr}" }})')
        if not c.get("floating"):
            # absolute geometry only applies to floating windows
            await self._dispatch_compat("floating 1",
                                        f'hl.dsp.window.float({{ window = "address:{addr}", action = "enable" }})')
        if width is not None and height is not None:
            # NOTE: hl.dsp.window.resize uses x/y for the new SIZE (verified 0.57)
            await self._dispatch_compat(
                f"resizewindowpixel exact {int(width)} {int(height)}",
                f'hl.dsp.window.resize({{ window = "address:{addr}", '
                f'x = {int(width)}, y = {int(height)} }})')
        if x is not None and y is not None:
            await self._dispatch_compat(
                f"movewindowpixel exact {int(x)} {int(y)}",
                f'hl.dsp.window.move({{ window = "address:{addr}", '
                f'x = {int(x)}, y = {int(y)} }})')
        return await self.window_info(addr)

    async def set_desktop(self, window: str, desktop: str) -> None:
        c = await self._find(window)
        ws = str(desktop)
        target = f"id:{int(ws)}" if ws.lstrip("-").isdigit() else f"name:{ws}"
        await self._dispatch_compat(
            f"movetoworkspacesilent {target},address:{c['address']}",
            f'hl.dsp.window.move({{ workspace = "{ws}", '
            f'window = "address:{c["address"]}", follow = false }})')

    # ---------------- virtual desktops ----------------

    async def desktops(self) -> list[dict]:
        ws = await self._ctl("workspaces", "-j") or []
        mons = await self._ctl("monitors", "-j") or []
        current_ids = {m.get("workspace", {}).get("id") for m in mons}
        return [{"num": int(w.get("id", 0)), "id": str(w.get("id")),
                 "name": w.get("name") or str(w.get("id")),
                 "current": w.get("id") in current_ids}
                for w in ws if w.get("id", -1) > 0]

    async def switch_desktop(self, desktop: str) -> None:
        ds = await self.desktops()
        hit = next((d for d in ds if d["id"] == str(desktop)
                    or str(d["num"]) == str(desktop) or d["name"] == str(desktop)), None)
        if not hit:
            raise HyprlandError(f"unknown desktop {desktop!r}")
        await self._dispatch_compat(f'workspace name:{hit["name"]}',
                                    f'hl.dsp.focus({{ workspace = "{hit["name"]}" }})')

    # ---------------- input ----------------

    async def get_injector(self) -> Injector:
        async with self._injector_lock:
            if self._injector is None:
                if not uinput_available():
                    raise HyprlandError(
                        "/dev/uinput is not writable by this user, so input "
                        "injection is unavailable. See README for setup.")
                inj = Injector()
                try:
                    inj.set_bounds(self.desktop_bounds(await self.monitors()))
                except HyprlandError:
                    pass
                self._injector = inj
            return self._injector

    async def cursor_position(self) -> tuple[int, int] | None:
        # cursorpos availability varies by Hyprland version
        try:
            out = await self._ctl("cursorpos")
            parts = [int(float(p)) for p in out.replace(",", " ").split()]
            if len(parts) >= 2:
                return parts[0], parts[1]
        except (HyprlandError, ValueError):
            pass
        inj = await self.get_injector()
        return inj.last_pos if inj else None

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
                raise HyprlandError("no active window")
            region = (w.x or 0, w.y or 0, w.width or 1, w.height or 1)
            mode = "window"
        return await grim_capture(mode, rect=region, output=monitor,
                                  include_cursor=include_cursor)
