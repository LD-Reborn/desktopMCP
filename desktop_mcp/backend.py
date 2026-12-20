"""Backend selection and shared data models."""

from __future__ import annotations

import asyncio
import os
from abc import ABC, abstractmethod
from dataclasses import dataclass, field


@dataclass
class Monitor:
    name: str
    model: str | None
    x: int
    y: int
    width: int
    height: int
    scale: float = 1.0
    primary: bool = False
    enabled: bool = True
    rotation: str | None = None
    priority: int | None = None  # kscreen display priority (lowest number = main)

    def to_dict(self) -> dict:
        return {"name": self.name, "model": self.model, "x": self.x, "y": self.y,
                "width": self.width, "height": self.height, "scale": self.scale,
                "primary": self.primary, "enabled": self.enabled, "rotation": self.rotation,
                "priority": self.priority}


@dataclass
class WinInfo:
    id: str
    title: str | None
    wm_class: str | None
    pid: int | None
    x: int | None = None
    y: int | None = None
    width: int | None = None
    height: int | None = None
    minimized: bool = False
    active: bool = False
    fullscreen: bool = False
    keep_above: bool = False
    on_all_desktops: bool = False
    maximize_mode: int | None = None
    closeable: bool | None = None
    win_type: str | None = None
    raw: dict = field(default_factory=dict)

    def to_dict(self, full: bool = False) -> dict:
        d = {"id": self.id, "title": self.title, "class": self.wm_class, "pid": self.pid,
             "geometry": [self.x, self.y, self.width, self.height],
             "minimized": self.minimized, "active": self.active,
             "fullscreen": self.fullscreen, "keep_above": self.keep_above,
             "type": self.win_type}
        if full:
            d["on_all_desktops"] = self.on_all_desktops
            d["maximize_mode"] = self.maximize_mode
            d["closeable"] = self.closeable
        return d

    @property
    def label(self) -> str:
        return f"{self.title or '<untitled>'} ({self.wm_class or '?'} #{self.id})"


@dataclass
class CapResult:
    png: bytes
    meta: dict


class NotSupportedError(RuntimeError):
    """Capability intentionally unavailable on this compositor (no API)."""


class Backend(ABC):
    """Interface implemented by kwin-wayland / x11 backends."""

    name: str = "base"

    # ---- enumeration ----
    @abstractmethod
    async def monitors(self) -> list[Monitor]: ...

    async def active_output(self) -> str | None:
        """Monitor currently holding the active window/cursor (KWin notion).
        Not the same as the *primary* (main) monitor."""
        return None

    @abstractmethod
    async def windows(self) -> list[WinInfo]: ...

    @abstractmethod
    async def active_window(self) -> WinInfo | None: ...

    async def window_info(self, window: str) -> WinInfo:
        for w in await self.windows():
            if w.id == str(window):
                return w
        hits = [w for w in await self.windows()
                if w.title and str(window).lower() in w.title.lower()]
        if len(hits) == 1:
            return hits[0]
        if len(hits) > 1:
            raise RuntimeError(f"ambiguous window {window!r}: {[(h.id, h.title) for h in hits][:8]}")
        raise RuntimeError(f"no window {window!r}")

    # ---- virtual desktops ----
    async def desktops(self) -> list[dict]:
        raise NotImplementedError

    async def switch_desktop(self, desktop: str) -> None:
        raise NotImplementedError

    # ---- window management ----
    @abstractmethod
    async def activate(self, window: str) -> None: ...

    @abstractmethod
    async def close(self, window: str) -> None: ...

    @abstractmethod
    async def minimize(self, window: str, minimize: bool = True) -> WinInfo: ...

    @abstractmethod
    async def set_maximize(self, window: str, mode: str) -> WinInfo: ...

    @abstractmethod
    async def set_fullscreen(self, window: str, on: bool) -> WinInfo: ...

    async def set_keep_above(self, window: str, on: bool) -> WinInfo:
        raise NotImplementedError

    @abstractmethod
    async def move_resize(self, window: str, x: int | None, y: int | None,
                          width: int | None, height: int | None) -> WinInfo: ...

    async def set_desktop(self, window: str, desktop: str) -> None:
        raise NotImplementedError

    # ---- input ----
    @abstractmethod
    async def get_injector(self): ...

    async def release_all_input(self) -> None:
        inj = self.__dict__.get("_injector")
        if inj:
            await asyncio.to_thread(inj.release_all)

    @abstractmethod
    async def cursor_position(self) -> tuple[int, int] | None: ...

    # unified input operations; base implementation uses the uinput injector
    async def _inj_call(self, fn, *args) -> None:
        """Run an injector op in a thread; ALWAYS release held keys/buttons
        afterwards (stuck-modifier guard). fn is a bound injector method."""
        inj = await self.get_injector()
        if inj is None:
            raise RuntimeError("no input backend available")
        try:
            await asyncio.to_thread(fn, *args)
        finally:
            await asyncio.to_thread(inj.release_all)

    async def input_move(self, x: int | None = None, y: int | None = None,
                         dx: int | None = None, dy: int | None = None) -> None:
        inj = await self.get_injector()
        if inj is None:
            raise RuntimeError("no input backend available")
        if dx is not None or dy is not None:
            await asyncio.to_thread(inj.move_rel, dx or 0, dy or 0)
        elif x is not None and y is not None:
            await asyncio.to_thread(inj.move_abs, int(x), int(y))
        else:
            raise ValueError("need x/y or dx/dy")

    async def input_click(self, button: str = "left", x: int | None = None,
                          y: int | None = None, double: bool = False) -> None:
        inj = await self.get_injector()
        await self._inj_call(inj.click, button, x, y, double)

    async def input_drag(self, x1: int, y1: int, x2: int, y2: int, button: str = "left") -> None:
        inj = await self.get_injector()
        await self._inj_call(inj.drag, x1, y1, x2, y2, button)

    async def input_scroll(self, vertical: int = 0, horizontal: int = 0,
                           x: int | None = None, y: int | None = None) -> None:
        inj = await self.get_injector()
        await self._inj_call(inj.scroll, vertical, horizontal, x, y)

    async def input_type_text(self, text: str, char_delay: float = 0.02) -> None:
        inj = await self.get_injector()
        await self._inj_call(inj.type_text, text, char_delay)

    async def input_press(self, spec: str) -> None:
        inj = await self.get_injector()
        await self._inj_call(inj.press_chord, spec)

    async def send_keys_to_window(self, window: str, events: list[dict]) -> None:
        raise NotImplementedError("this backend cannot inject keys into background windows")

    # ---- capture ----
    @abstractmethod
    async def capture(self, mode: str, monitor: str | None = None, window: str | None = None,
                      region: tuple[int, int, int, int] | None = None,
                      include_cursor: bool = False) -> CapResult: ...

    # ---- helpers ----
    @staticmethod
    def desktop_bounds(monitors: list[Monitor]) -> tuple[int, int, int, int]:
        """Bounding box of the whole virtual desktop (all enabled monitors)."""
        mons = [m for m in monitors if m.enabled and m.width > 0] or monitors
        x0 = min(m.x for m in mons)
        y0 = min(m.y for m in mons)
        x1 = max(m.x + m.width for m in mons)
        y1 = max(m.y + m.height for m in mons)
        return x0, y0, x1 - x0, y1 - y0

    async def describe(self) -> dict:
        return {"backend": self.name}


def _wayland_compositor_backend() -> Backend | None:
    """Compositor-specific Wayland backends, most specific first."""
    env = os.environ
    desktop = env.get("XDG_CURRENT_DESKTOP", "").lower()

    if env.get("HYPRLAND_INSTANCE_SIGNATURE") or "hyprland" in desktop:
        from .hyprland import HyprlandBackend
        return HyprlandBackend()

    if env.get("SWAYSOCK") or "sway" in desktop or "i3" in desktop:
        from .sway import SwayBackend, find_sway_socket
        try:
            find_sway_socket()
        except Exception:
            if "sway" not in desktop:
                return None
        return SwayBackend()

    if "gnome" in desktop or "ubuntu" in desktop:
        from .gnome import GnomeBackend
        return GnomeBackend()

    if "cosmic" in desktop:
        from .cosmic import CosmicBackend
        return CosmicBackend()

    if "kde" in desktop:
        from .kwin import KwinBackend
        return KwinBackend()

    return None


def get_backend() -> Backend:
    """Pick a backend from the session environment.

    Selection order on Wayland: Hyprland (HYPRLAND_INSTANCE_SIGNATURE) →
    sway/i3 (SWAYSOCK / XDG_CURRENT_DESKTOP) → GNOME → COSMIC → KWin.
    An *unknown* Wayland compositor still gets KwinBackend as before (best
    guess for KDE setups with a missing/mangled XDG_CURRENT_DESKTOP), which
    self-reports as broken via clear KwinErrors on every call.
    On X11 the EWMH-based X11Backend works for any WM/DE.
    """
    env = os.environ
    session = env.get("XDG_SESSION_TYPE", "").lower()
    kde = "kde" in env.get("XDG_CURRENT_DESKTOP", "").lower()
    wayland = session == "wayland" or bool(env.get("WAYLAND_DISPLAY"))
    if wayland or (session != "x11" and kde and not env.get("DISPLAY")):
        backend = _wayland_compositor_backend()
        if backend is not None:
            return backend
        from .kwin import KwinBackend
        return KwinBackend()
    from .x11 import X11Backend
    return X11Backend()
