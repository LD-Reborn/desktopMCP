#!/usr/bin/env python3
"""desktop-mcp — consent-guarded desktop automation MCP server.

Default policy: every action that reads pixels, injects input, or manages
windows triggers an on-screen consent dialog showing *what* (window/screen),
*why* (reason string supplied by the MCP caller) and a *lifetime* choice
(once / 5 / 10 / 30 / 60 min / ...; default 10, caller may propose others).
Grants are cached per scope until they expire.

Scopes are per monitor: `view:DP-2` (look) < `control:DP-2` (look + mouse +
keyboard + windows), each also as `:ALL`. One `control:<monitor>` approval
covers everything targeting that monitor; actions spanning monitors ask for
`control:ALL`. Callers should mention the monitor in `reason`.

Run:  .venv/bin/python server.py   (stdio transport; see README.md)
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import sys
from pathlib import Path

from pydantic import BaseModel, Field

from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from mcp.types import ImageContent, TextContent

from desktop_mcp import __version__
from desktop_mcp import safeapproval as sa
from desktop_mcp.backend import Backend, get_backend
from desktop_mcp.consent import ConsentDenied, ConsentManager, ConsentRequest
from desktop_mcp.config import Settings, option_label
from desktop_mcp.uinput import uinput_available

log = logging.getLogger("desktop-mcp")


class ConsentHints(BaseModel):
    """Optional per-call consent preferences (what the MCP caller may propose)."""
    minutes: int | None = Field(None, description="Requested lifetime for this grant; 0 = once. "
                                "Pre-selected in the consent dialog.")
    default_minutes: int | None = Field(None, description="Default lifetime for this dialog "
                                        "(overrides the server default).")
    options: list[int] | None = Field(None, description="Lifetime options to offer, in minutes "
                                      "(0 = once, -1 = always). Overrides the server list.")


class State:
    def __init__(self) -> None:
        self.settings: Settings | None = None
        self.consent: ConsentManager | None = None
        self.backend: Backend | None = None
        self._a11y = None
        self._a11y_failed = False

    def a11y(self):
        if self._a11y is None:
            from desktop_mcp.a11y import A11y
            self._a11y = A11y()
        return self._a11y


state = State()
app = FastMCP(
    "desktop",
    instructions=(
        "Desktop automation (screenshots, mouse, keyboard, windows, UI automation, "
        "multi-monitor) for the current KDE/Wayland or X11 session. "
        "Every state-reading or state-changing tool needs user consent unless a "
        "non-expired grant covers its scope. Scopes are per monitor: "
        "view:<monitor> (screenshots/reads) < control:<monitor> (adds mouse, "
        "keyboard, windows); :ALL covers every monitor, and control:<monitor> "
        "implies view on it. Pass a clear `reason` naming the monitor; propose a "
        "lifetime via `consent` (e.g. {\"minutes\": 30}); prefer one broad grant "
        "over many dialogs. Read-only helpers "
        "(desktop_info, list_monitors, list_windows, mouse_position, consent_status) "
        "are consent-free by default. Start with desktop_info, then list_windows. "
        "For UI element level automation prefer the a11y_* tools (they work on "
        "background windows); use mouse/keyboard for apps without accessibility "
        "trees. "
        "Secrets never pass through chat: keyboard_type and a11y_set_text "
        "accept a SafeApproval secret_handle ('sec-…') instead of text — the "
        "value is fetched daemon-to-daemon from the SafeApproval vault and "
        "injected without ever being shown; an approval-required handle asks "
        "the user and may take a while."
    ),
)


async def ensure_state() -> State:
    if state.settings is None:
        state.settings = Settings.from_env()
        state.settings.store_dir.mkdir(parents=True, exist_ok=True)
        _setup_logging(state.settings)
        state.consent = ConsentManager(state.settings)
        state.backend = get_backend()
        log.info("desktop-mcp %s starting: backend=%s consent_mode=%s provider=%s",
                 __version__, state.backend.name, state.settings.mode, state.settings.provider)
    return state


def _setup_logging(settings: Settings) -> None:
    if log.handlers:
        return
    log.setLevel(os.environ.get("DESKTOPMCP_LOGLEVEL", "INFO").upper())
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    try:
        fh = logging.FileHandler(settings.log_path)
        fh.setFormatter(fmt)
        log.addHandler(fh)
    except OSError:
        pass
    sh = logging.StreamHandler(sys.stderr)
    sh.setFormatter(fmt)
    log.addHandler(sh)


def fail(msg: str) -> None:
    raise ToolError(msg)


async def resolve_secret(handle: str, reason: str) -> tuple[str, str]:
    """Fetch a SafeApproval vault value off the event loop. Returns
    (value, label). The value must never reach a tool result or a log."""
    try:
        return await asyncio.to_thread(sa.fetch_secret, handle, reason)
    except sa.SafeApprovalError as e:
        fail(f"SafeApproval secret fetch failed: {e}. The entry may be "
             f"expired, already used, or the required approval was denied.")


async def guard(action: str, scope: str, reason: str, details: list[str] | None = None,
                consent: ConsentHints | None = None, always_ask: bool = False):
    st = await ensure_state()
    req = ConsentRequest(scope=scope, action=action, reason=reason or "",
                         details=details or [], always_ask=always_ask)
    if consent:
        req.requested_minutes = consent.minutes
        req.default_minutes = consent.default_minutes
        req.options = consent.options
    try:
        return await st.consent.require(req)
    except ConsentDenied as e:
        raise ToolError(f"CONSENT DENIED: {e}. The user declined this action "
                        f"(scope: {scope}). Do not retry immediately; ask the user.") from None
    except NotImplementedError as e:
        raise ToolError(str(e)) from None


async def screen_scope(kind: str, rects: list[tuple[int, int, int, int]]) -> str:
    """Consent scope for geometry: 'view'/'control' + the single monitor all
    rects touch, or ':ALL' when they span more than one screen."""
    st = await ensure_state()
    mons = await st.backend.monitors()
    if not mons:
        return f"{kind}:ALL"
    hits: set[str] = set()
    for (x, y, w, h) in rects:
        touched = [m for m in mons
                   if x < m.x + m.width and x + max(w, 1) > m.x
                   and y < m.y + m.height and y + max(h, 1) > m.y]
        if not touched:
            cx, cy = x + w / 2, y + h / 2
            touched = [min(mons, key=lambda m: (cx - (m.x + m.width / 2)) ** 2
                                            + (cy - (m.y + m.height / 2)) ** 2)]
        hits |= {m.name for m in touched}
    if len(hits) == 1:
        return f"{kind}:{hits.pop()}"
    return f"{kind}:ALL"


async def scope_here(kind: str, x: int | None = None, y: int | None = None) -> str:
    """Consent scope for a point (default: current cursor position)."""
    st = await ensure_state()
    if x is None or y is None:
        pos = await st.backend.cursor_position()
        if pos is None:
            return f"{kind}:ALL"
        x, y = pos
    return await screen_scope(kind, [(x, y, 0, 0)])


async def scope_focused(kind: str) -> str:
    """Consent scope for keyboard injection: the monitor holding the focused
    window (keyboard events have no coordinates, the window is the target)."""
    st = await ensure_state()
    try:
        w = await st.backend.active_window()
        if w and w.x is not None:
            return await screen_scope(kind, [(w.x, w.y, w.width, w.height)])
    except Exception:
        pass
    return f"{kind}:ALL"


async def scope_for_app(kind: str, app_name: str) -> str:
    """Consent scope for driving an app via accessibility: where its windows
    currently live. Apps present on every screen (plasmashell panels and
    backgrounds) fall back to the focused monitor instead of demanding ALL."""
    st = await ensure_state()
    try:
        wins = await st.backend.windows()
    except Exception:
        return f"{kind}:ALL"
    needle = app_name.lower()
    hits = [w for w in wins if needle in (w.wm_class or "").lower()
            or needle in (w.title or "").lower()]
    if not hits:
        return f"{kind}:ALL"
    scope = await screen_scope(kind, [(w.x or 0, w.y or 0, w.width or 1, w.height or 1)
                                      for w in hits])
    if scope == f"{kind}:ALL":
        # prefer the monitor the user actually works on: the pointer is more
        # reliable than active_output when fullscreen overlays (e.g. a screen
        # capture tool) distort keyboard focus
        point = None
        try:
            point = await st.backend.cursor_position()
        except Exception:
            pass
        if point is None:
            try:
                out = await st.backend.active_output()
                for m in await st.backend.monitors():
                    if m.name == out:
                        point = (m.x + m.width // 2, m.y + m.height // 2)
                        break
            except Exception:
                pass
        if point is not None:
            return await screen_scope(kind, [(point[0], point[1], 0, 0)])
    return scope


async def describe_window(window: str) -> str:
    st = await ensure_state()
    try:
        w = await st.backend.window_info(window)
        return w.label + (f" at {w.x},{w.y} {w.width}x{w.height}" if w.x is not None else "")
    except Exception:
        return f"window #{window}"


async def focused_target() -> str:
    st = await ensure_state()
    try:
        w = await st.backend.active_window()
        return w.label if w else "no focused window"
    except Exception:
        return "unknown"


def _grant_info(grant) -> dict:
    if grant.one_shot:
        return {"consent": "once"}
    return {"consent": grant.label}


# ============================== info tools ==============================

@app.tool()
async def desktop_info() -> str:
    """Session/backend capabilities and the current consent policy. No consent."""
    st = await ensure_state()
    a11y_desc = {"available": False, "error": "unavailable"}
    if not state._a11y_failed:
        try:
            a11y_desc = await state.a11y().describe()
        except Exception as e:
            state._a11y_failed = True
            a11y_desc = {"available": False, "error": str(e)}
    try:
        mons = await st.backend.monitors()
    except Exception as e:
        mons = []
    return json.dumps({
        "version": __version__,
        "session_type": os.environ.get("XDG_SESSION_TYPE"),
        "desktop": os.environ.get("XDG_CURRENT_DESKTOP"),
        "backend": st.backend.name,
        "monitors": [m.name for m in mons],
        "main_monitor": next((m.name for m in mons if m.primary), None),
        "active_output": await st.backend.active_output(),
        "input_backend": "uinput" if uinput_available() else "xtest" if st.backend.name == "x11" else "none",
        "accessibility": a11y_desc,
        "consent": {"mode": st.settings.mode, "default_minutes": st.settings.default_minutes,
                    "options": st.settings.options, "provider": st.settings.provider,
                    "lists_need_consent": st.settings.list_consent == "strict",
                    "active_grants": len(state.consent.active())},
    }, indent=1)


@app.tool()
async def list_monitors() -> str:
    """List monitors: name, geometry (global logical coords), scale, priority
    and primary=true for the main monitor (lowest kscreen display priority;
    this is a stable user setting, independent of where windows are focused)."""
    st = await ensure_state()
    mons = await st.backend.monitors()
    return json.dumps([m.to_dict() for m in mons], indent=1)


@app.tool()
async def list_windows(all: bool = False) -> str:
    """List windows (id, title, class, geometry, active/minimized). By default
    only normal taskbar windows; all=true includes docks/menus/etc.
    No consent in 'standard' mode; ids feed the window_* tools."""
    st = await ensure_state()
    if st.settings.list_consent == "strict":
        await guard("list open windows", "lists:windows", reason="enumeration requested",
                    details=[])
    wins = await st.backend.windows()
    if not all:
        keep = {"normalWindow", "dialog", "normal", None}
        wins = [w for w in wins if w.title and (w.win_type in keep
                                                or str(w.win_type).isdigit())]
    return json.dumps([w.to_dict() for w in wins], indent=1)


@app.tool()
async def mouse_position() -> str:
    """Current mouse pointer position in global coords. No consent."""
    st = await ensure_state()
    pos = await st.backend.cursor_position()
    return json.dumps({"x": pos[0], "y": pos[1]} if pos else {"error": "unknown"})


@app.tool()
async def desktops_list() -> str:
    """List virtual desktops (num, id, name, current)."""
    st = await ensure_state()
    return json.dumps(await st.backend.desktops(), indent=1)


# ============================== screenshot ==============================

@app.tool()
async def screenshot(scope: str = "workspace", monitor: str | None = None,
                     window: str | None = None, region: list[int] | None = None,
                     include_cursor: bool = False, ocr: bool = False,
                     ocr_lang: str | None = None, save_path: str | None = None,
                     reason: str = "", consent: ConsentHints | None = None):
    """Capture the screen.

    scope: 'workspace' (all monitors), 'screen' (one monitor by name),
    'window' (specific window even if occluded/background), 'area' (region).
    region: [x, y, width, height] global coords for scope='area'.
    window: window id or title substring.
    ocr=true runs tesseract on the image and returns the recognized text.
    save_path: also save the PNG to this path.
    Returns the image (plus a JSON meta text block).
    """
    st = await ensure_state()
    mode = scope
    details: list[str] = []
    cap_window: str | None = None
    cap_monitor: str | None = monitor
    reg = tuple(region) if region else None

    if mode == "activewindow":
        aw = await st.backend.active_window()
        if aw is None:
            fail("no active window")
        mode = "window"
        cap_window = aw.id
        details.append(aw.label)
        cscope = await screen_scope("view", [(aw.x or 0, aw.y or 0,
                                              aw.width or 1, aw.height or 1)])
    elif mode == "window":
        if not window:
            fail("scope=window needs window=<id or title>")
        w = await st.backend.window_info(window)
        cap_window = w.id
        details.append(w.label)
        cscope = await screen_scope("view", [(w.x or 0, w.y or 0,
                                              w.width or 1, w.height or 1)])
    elif mode == "screen":
        mons = await st.backend.monitors()
        m = next((m for m in mons if m.name == monitor), None) if monitor else \
            next((m for m in mons if m.primary), mons[0])
        cap_monitor = m.name
        details.append(f"monitor {m.name} ({m.width}x{m.height} at {m.x},{m.y})")
        cscope = f"view:{m.name}"
    elif mode == "area":
        if not reg or len(reg) != 4:
            fail("scope=area needs region=[x, y, width, height]")
        details.append(f"region {region[0]},{region[1]} {region[2]}x{region[3]}")
        cscope = await screen_scope("view", [(reg[0], reg[1], reg[2], reg[3])])
    else:
        mode = "workspace"
        cscope = "view:ALL"
        names = [m.name for m in await st.backend.monitors()]
        details.append(f"entire desktop ({', '.join(names)})")

    await guard(f"take a screenshot ({mode})", cscope, reason, details, consent)
    cap = await st.backend.capture(mode, monitor=cap_monitor, window=cap_window,
                                   region=reg, include_cursor=include_cursor)
    meta = dict(cap.meta)
    if ocr:
        from desktop_mcp.ocr import ocr_png
        try:
            meta["ocr_text"] = await ocr_png(cap.png, ocr_lang)
        except Exception as e:
            meta["ocr_error"] = str(e)
    if save_path:
        p = Path(save_path).expanduser()
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(cap.png)
        meta["saved_to"] = str(p)
    img = ImageContent(type="image", data=base64.b64encode(cap.png).decode(),
                       mimeType="image/png")
    return [img, TextContent(type="text", text=json.dumps(meta, indent=1))]


# ============================== mouse ==============================

@app.tool()
async def mouse_move(x: int | None = None, y: int | None = None,
                     dx: int | None = None, dy: int | None = None,
                     reason: str = "", consent: ConsentHints | None = None) -> str:
    """Move the mouse pointer to absolute global coords (x,y) or by a delta (dx,dy)."""
    st = await ensure_state()
    if (x is None) != (y is None) and not (dx is not None or dy is not None):
        fail("provide both x and y, or dx/dy")
    g = await guard("move the mouse pointer", await scope_here("control", x, y), reason,
                    [await focused_target()], consent)
    await st.backend.input_move(x=x, y=y, dx=dx, dy=dy)
    return json.dumps({"ok": True, **_grant_info(g)})


@app.tool()
async def mouse_click(button: str = "left", x: int | None = None, y: int | None = None,
                      double: bool = False, reason: str = "",
                      consent: ConsentHints | None = None) -> str:
    """Click a mouse button (left/right/middle/back/forward); optional target coords."""
    st = await ensure_state()
    g = await guard(f"send a {button} mouse click" + (" (double)" if double else ""),
                    await scope_here("control", x, y), reason,
                    [await focused_target()], consent)
    await st.backend.input_click(button, x, y, double)
    return json.dumps({"ok": True, **_grant_info(g)})


@app.tool()
async def mouse_drag(x1: int, y1: int, x2: int, y2: int, button: str = "left",
                     reason: str = "", consent: ConsentHints | None = None) -> str:
    """Press at (x1,y1), drag to (x2,y2), release."""
    st = await ensure_state()
    g = await guard(
        f"drag with the {button} button from {x1},{y1} to {x2},{y2}",
        await screen_scope("control", [(x1, y1, 0, 0), (x2, y2, 0, 0)]),
        reason, [await focused_target()], consent)
    await st.backend.input_drag(x1, y1, x2, y2, button)
    return json.dumps({"ok": True, **_grant_info(g)})


@app.tool()
async def mouse_scroll(vertical: int = 0, horizontal: int = 0,
                       x: int | None = None, y: int | None = None,
                       reason: str = "", consent: ConsentHints | None = None) -> str:
    """Scroll wheel; positive vertical scrolls down, positive horizontal right."""
    st = await ensure_state()
    g = await guard("scroll the mouse wheel", await scope_here("control", x, y), reason,
                    [await focused_target()], consent)
    await st.backend.input_scroll(vertical, horizontal, x, y)
    return json.dumps({"ok": True, **_grant_info(g)})


@app.tool()
async def input_release_all(reason: str = "safety release",
                            consent: ConsentHints | None = None) -> str:
    """Release any mouse buttons this server still holds down (safety hatch)."""
    st = await ensure_state()
    await st.backend.release_all_input()
    return json.dumps({"ok": True})


# ============================== keyboard ==============================

@app.tool()
async def keyboard_type(text: str | None = None, char_delay: float = 0.02,
                        reason: str = "", secret_handle: str | None = None,
                        consent: ConsentHints | None = None) -> str:
    """Type literal text into the focused window (US-layout chars; use
    keyboard_press for special keys).

    Instead of `text`, pass a SafeApproval `secret_handle` ("sec-…") that
    another MCP server stored: the value is fetched daemon-to-daemon and
    typed WITHOUT ever appearing in chat, logs or this result. A handle
    configured with require_approval triggers a human approval round —
    the call then blocks until the user decides."""
    st = await ensure_state()
    if secret_handle:
        if text:
            fail("use text or secret_handle, not both")
        g = await guard(f"type a SafeApproval secret ({secret_handle}) into "
                        f"the focused window", await scope_focused("control"),
                        reason,
                        [await focused_target(),
                         f"secret handle {secret_handle} — value is fetched "
                         f"after consent and never displayed"], consent)
        text, label = await resolve_secret(secret_handle, reason)
        await st.backend.input_type_text(text, char_delay)
        return json.dumps({"ok": True, "chars": len(text), "secret": label,
                           **_grant_info(g)})
    if not text:
        fail("provide text (or a secret_handle)")
    preview = text[:40] + ("…" if len(text) > 40 else "")
    g = await guard(f"type {len(text)} character(s) into the focused window",
                    await scope_focused("control"), reason,
                    [await focused_target(), f'text starts with "{preview}"'], consent)
    await st.backend.input_type_text(text, char_delay)
    return json.dumps({"ok": True, **_grant_info(g)})


@app.tool()
async def keyboard_press(keys: list[str], reason: str = "",
                         consent: ConsentHints | None = None) -> str:
    """Press keys/chords, e.g. ["ctrl+alt+t", "return", "f11"].
    Modifiers: ctrl, shift, alt, super. Names: enter, esc, tab, arrows, f1-f12, ..."""
    st = await ensure_state()
    g = await guard("press key(s): " + ", ".join(keys), await scope_focused("control"),
                    reason, [await focused_target()], consent)
    for k in keys:
        await st.backend.input_press(k)
    return json.dumps({"ok": True, **_grant_info(g)})


# ============================== windows ==============================

@app.tool()
async def window_info(window: str) -> str:
    """Detailed info for one window (id or unique title substring)."""
    st = await ensure_state()
    w = await st.backend.window_info(window)
    return json.dumps(w.to_dict(full=True), indent=1)


async def _window_op(label: str, op, window: str, reason: str,
                     consent: ConsentHints | None, **kw) -> str:
    st = await ensure_state()
    w = await st.backend.window_info(window)
    await guard(label, await screen_scope("control", [(w.x or 0, w.y or 0,
                                                       w.width or 1, w.height or 1)]),
                reason,
                [w.label, f"geometry {w.x},{w.y} {w.width}x{w.height}"], consent)
    res = await op(w.id, **kw)
    if hasattr(res, "to_dict"):
        return json.dumps(res.to_dict(), indent=1)
    return json.dumps({"ok": True, "window": w.id}, indent=1)


@app.tool()
async def window_activate(window: str, reason: str = "",
                          consent: ConsentHints | None = None) -> str:
    """Focus/raise a window (id or title substring)."""
    return await _window_op("activate a window", st0().backend.activate, window, reason, consent)


@app.tool()
async def window_close(window: str, reason: str = "",
                       consent: ConsentHints | None = None) -> str:
    """Ask a window to close (graceful WM close request)."""
    return await _window_op("close a window", st0().backend.close, window, reason, consent)


@app.tool()
async def window_minimize(window: str, minimize: bool = True, reason: str = "",
                          consent: ConsentHints | None = None) -> str:
    """Minimize (or unminimize) a window."""
    return await _window_op("minimize a window" if minimize else "restore a minimized window",
                            st0().backend.minimize, window, reason, consent, minimize=minimize)


@app.tool()
async def window_maximize(window: str, mode: str = "full", reason: str = "",
                          consent: ConsentHints | None = None) -> str:
    """Maximize a window: mode = full | restore | horizontal | vertical."""
    if mode not in ("full", "restore", "horizontal", "vertical"):
        fail("mode must be full|restore|horizontal|vertical")
    return await _window_op(f"change window maximized state to '{mode}'",
                            st0().backend.set_maximize, window, reason, consent, mode=mode)


@app.tool()
async def window_fullscreen(window: str, on: bool = True, reason: str = "",
                            consent: ConsentHints | None = None) -> str:
    """Toggle/force fullscreen state of a window."""
    return await _window_op("toggle fullscreen", st0().backend.set_fullscreen, window,
                            reason, consent, on=on)


@app.tool()
async def window_keep_above(window: str, on: bool = True, reason: str = "",
                            consent: ConsentHints | None = None) -> str:
    """Set/reset 'keep above' state."""
    return await _window_op("toggle keep-above", st0().backend.set_keep_above, window,
                            reason, consent, on=on)


@app.tool()
async def window_move_resize(window: str, x: int | None = None, y: int | None = None,
                             width: int | None = None, height: int | None = None,
                             reason: str = "", consent: ConsentHints | None = None) -> str:
    """Move and/or resize a window in global logical coords."""
    return await _window_op("move/resize a window", st0().backend.move_resize, window,
                            reason, consent, x=x, y=y, width=width, height=height)


@app.tool()
async def window_set_desktop(window: str, desktop: str, reason: str = "",
                             consent: ConsentHints | None = None) -> str:
    """Move a window to a virtual desktop (id, number or name; 'all' = sticky)."""
    return await _window_op("move a window to another virtual desktop",
                            st0().backend.set_desktop, window, reason, consent, desktop=desktop)


@app.tool()
async def window_send_keys(window: str, text: str | None = None,
                           keys: list[str] | None = None,
                           restore_focus: bool = False,
                           reason: str = "", consent: ConsentHints | None = None) -> str:
    """Send keys/text to a specific window. On X11 this uses synthetic events
    (true background delivery). On Wayland (KWin 6) there is no per-window
    injection API, so this focuses the target window first and injects globally;
    with restore_focus=true the previously focused window is reactivated
    afterwards. Background-capable alternatives: a11y_action / a11y_set_text."""
    st = await ensure_state()
    if not text and not keys:
        fail("provide text and/or keys")
    w = await st.backend.window_info(window)
    await guard("send key events to a window", await screen_scope(
        "control", [(w.x or 0, w.y or 0, w.width or 1, w.height or 1)]), reason,
                [w.label, "window will be FOCUSED for key delivery"
                          if st.backend.name == "kwin-wayland" else "background delivery"],
                consent)
    if st.backend.name != "kwin-wayland":
        from desktop_mcp.keymap import keysym_for_char, keysym_for_name, parse_chord
        events: list[dict] = []
        if text:
            for ch in text:
                ks = keysym_for_char(ch)
                events.append({"keysym": ks, "text": ch, "press": True})
                events.append({"keysym": ks, "text": ch, "press": False})
        for spec in keys or []:
            mods, main = parse_chord(spec)
            canon = {"control": "ctrl", "ctrl_l": "ctrl", "ctrl_r": "ctrl",
                     "alt_l": "alt", "alt_r": "alt", "altgr": "alt",
                     "shift_l": "shift", "shift_r": "shift",
                     "super_l": "super", "super_r": "super", "win": "super", "meta": "super"}
            held = []
            for m in mods:
                ks = keysym_for_name(canon.get(m, m))
                events.append({"keysym": ks, "press": True})
                held.append(ks)
            ks = ord(main) if len(main) == 1 else keysym_for_name(main)
            events.append({"keysym": ks, "text": main if len(main) == 1 else "", "press": True})
            events.append({"keysym": ks, "text": main if len(main) == 1 else "", "press": False})
            for ks in reversed(held):
                events.append({"keysym": ks, "press": False})
        await st.backend.send_keys_to_window(w.id, events)
        return json.dumps({"ok": True, "window": w.id, "events": len(events),
                           "mode": "background"})
    # Wayland: focus, inject, optionally restore
    prev = await st.backend.active_window() if restore_focus else None
    await st.backend.activate(w.id)
    await asyncio.sleep(0.25)
    # The first real key after an activation can be swallowed while focus
    # settles (observed with KCalc). A lone Shift press/release is a universal
    # no-op and wakes the input path; then type for real.
    inj = await st.backend.get_injector()
    if inj is not None:
        await asyncio.to_thread(inj.press_chord, "shift")
        # the wake tap releases Shift, and the first real keydown must wait
        # out the same modifier-settle window as in type_text (~100 ms)
        await asyncio.sleep(0.12)
    if text:
        await st.backend.input_type_text(text)
    for k in keys or []:
        await st.backend.input_press(k)
    if restore_focus and prev and prev.id != w.id:
        await st.backend.activate(prev.id)
    return json.dumps({"ok": True, "window": w.id, "mode": "focus+inject",
                       "focus_restored": bool(restore_focus)})


# ============================== virtual desktops ==============================

@app.tool()
async def desktop_switch(desktop: str, reason: str = "",
                         consent: ConsentHints | None = None) -> str:
    """Switch to a virtual desktop (id, number or name)."""
    st = await ensure_state()
    g = await guard("switch the virtual desktop", "control:ALL", reason,
                    [f"desktop: {desktop}"], consent)
    await st.backend.switch_desktop(desktop)
    return json.dumps({"ok": True, **_grant_info(g)})


# ============================== accessibility ==============================

@app.tool()
async def a11y_list_apps() -> str:
    """List applications on the AT-SPI accessibility bus (UI automation targets).
    No consent."""
    st = await ensure_state()
    try:
        return json.dumps(await st.a11y().list_apps(), indent=1)
    except Exception as e:
        fail(f"accessibility unavailable: {e}")


@app.tool()
async def a11y_tree(app_name: str, path: str | None = None, depth: int = 6,
                    max_nodes: int = 800, include_offscreen: bool = False,
                    reason: str = "", consent: ConsentHints | None = None) -> str:
    """Dump an app's accessibility tree (role, name, states, actions, screen
    extents, child paths). Works on background/minimized windows. Start with
    a small depth (3-4); use `path` to descend and a11y_find to search."""
    st = await ensure_state()
    await guard(f"read the UI structure of {app_name}",
                await scope_for_app("view", app_name), reason,
                [f"app: {app_name}"], consent)
    try:
        return json.dumps(await st.a11y().tree(app_name, path, depth, max_nodes,
                                               include_offscreen), indent=1)
    except Exception as e:
        fail(str(e))


@app.tool()
async def a11y_find(app_name: str, name: str | None = None, role: str | None = None,
                    text: str | None = None, limit: int = 30, reason: str = "",
                    consent: ConsentHints | None = None) -> str:
    """Search an app's accessibility tree for elements by name/role/text.
    Returns paths usable by a11y_action / a11y_set_text / a11y_click."""
    st = await ensure_state()
    await guard(f"search the UI of {app_name}", await scope_for_app("view", app_name),
                reason,
                [f"app: {app_name}", f"filters: name={name} role={role} text={text}"], consent)
    try:
        return json.dumps(await st.a11y().find(app_name, name, role, text, limit), indent=1)
    except Exception as e:
        fail(str(e))


@app.tool()
async def a11y_action(app_name: str, path: str, action: str | None = None,
                      reason: str = "", consent: ConsentHints | None = None) -> str:
    """Perform an element's AT-SPI action (e.g. 'press', 'click', 'toggle') —
    no pointer involved, works on background windows."""
    st = await ensure_state()
    await guard(f"activate a UI element of {app_name}",
                await scope_for_app("control", app_name), reason,
                [f"app: {app_name}", f"element: {path}"], consent)
    try:
        return await st.a11y().action(app_name, path, action)
    except Exception as e:
        fail(str(e))


@app.tool()
async def a11y_click(app_name: str, path: str, button: str = "left",
                     reason: str = "", consent: ConsentHints | None = None) -> str:
    """Pointer-click the center of an element's screen extents (falls back to
    this when the element exposes no AT-SPI action). Moves the real pointer."""
    st = await ensure_state()
    try:
        x, y = await st.a11y().click_extents(app_name, path)
    except Exception as e:
        fail(str(e))
    g = await guard(f"click a UI element of {app_name} at {x},{y}",
                    await scope_here("control", x, y), reason,
                    [f"app: {app_name}", f"element: {path}", f"coords: {x},{y}"], consent)
    await st.backend.input_click(button, x, y)
    return json.dumps({"ok": True, "x": x, "y": y, **_grant_info(g)})


@app.tool()
async def a11y_set_text(app_name: str, path: str, text: str | None = None,
                        secret_handle: str | None = None, reason: str = "",
                        consent: ConsentHints | None = None) -> str:
    """Replace the text of an editable element via AT-SPI (background-capable).

    Instead of `text`, pass a SafeApproval `secret_handle` ("sec-…"): the
    value goes daemon-to-daemon into the field without ever appearing in
    chat, logs or this result (require_approval handles ask the user)."""
    st = await ensure_state()
    if secret_handle:
        if text:
            fail("use text or secret_handle, not both")
        await guard(f"set a SafeApproval secret ({secret_handle}) in a UI "
                    f"field of {app_name}", await scope_for_app("control", app_name),
                    reason,
                    [f"app: {app_name}", f"element: {path}",
                     f"secret handle {secret_handle} — value is fetched "
                     f"after consent and never displayed"], consent)
        text, label = await resolve_secret(secret_handle, reason)
        try:
            await st.a11y().set_text(app_name, path, text)
        except Exception as e:
            fail(str(e))
        return json.dumps({"ok": True, "chars": len(text), "secret": label})
    if not text:
        fail("provide text (or a secret_handle)")
    await guard(f"set text in a UI field of {app_name}",
                await scope_for_app("control", app_name), reason,
                [f"app: {app_name}", f"element: {path}", f"text: {text[:60]}"], consent)
    try:
        return await st.a11y().set_text(app_name, path, text)
    except Exception as e:
        fail(str(e))


@app.tool()
async def a11y_focus(app_name: str, path: str, reason: str = "",
                     consent: ConsentHints | None = None) -> str:
    """Give a UI element keyboard focus via AT-SPI (may raise the window)."""
    st = await ensure_state()
    await guard(f"focus a UI element of {app_name}",
                await scope_for_app("control", app_name), reason,
                [f"app: {app_name}", f"element: {path}"], consent)
    try:
        return await st.a11y().grab_focus(app_name, path)
    except Exception as e:
        fail(str(e))


# ============================== consent management ==============================

@app.tool()
async def consent_status() -> str:
    """Show the consent policy and all currently active grants. No consent."""
    st = await ensure_state()
    return json.dumps({
        "mode": st.settings.mode,
        "default_minutes": st.settings.default_minutes,
        "options": st.settings.options,
        "provider": st.settings.provider,
        "dialog_timeout_s": st.settings.dialog_timeout,
        "grants": st.consent.active(),
    }, indent=1)


@app.tool()
async def consent_revoke(scope: str | None = None) -> str:
    """Revoke one grant (exact scope) or all grants (scope omitted). Instant
    safety hatch for the user. No consent."""
    st = await ensure_state()
    removed = st.consent.revoke(scope)
    return json.dumps({"revoked": removed}, indent=1)


@app.tool()
async def set_consent_policy(mode: str | None = None, default_minutes: int | None = None,
                             options: list[int] | None = None, provider: str | None = None,
                             list_consent: str | None = None, dialog_timeout: int | None = None,
                             reason: str = "") -> str:
    """Change the consent policy persistently. ALWAYS requires a confirmation
    dialog (cannot be pre-granted). Only call this when the user asked for it!
    mode: on|auto|off; list_consent: standard|strict; provider: auto|kdialog|zenity."""
    st = await ensure_state()
    changes = []
    if mode:
        if mode not in ("on", "auto", "off"):
            fail("mode must be on|auto|off")
        changes.append(f"mode -> {mode}")
    if default_minutes is not None:
        changes.append(f"default lifetime -> {option_label(default_minutes)}")
    if options:
        changes.append(f"offered lifetimes -> {options}")
    if provider:
        changes.append(f"provider -> {provider}")
    if list_consent:
        if list_consent not in ("standard", "strict"):
            fail("list_consent must be standard|strict")
        changes.append(f"lists need consent -> {list_consent}")
    if dialog_timeout:
        changes.append(f"dialog timeout -> {dialog_timeout}s")
    if not changes:
        fail("nothing to change")
    await guard("CHANGE THE CONSENT POLICY: " + "; ".join(changes),
                "consent:policy", reason, always_ask=True)
    if mode:
        st.settings.mode = mode
    if default_minutes is not None:
        st.settings.default_minutes = default_minutes
    if options:
        st.settings.options = options
    if provider:
        st.settings.provider = provider
        st.consent._provider = None  # re-resolve lazily
    if list_consent:
        st.settings.list_consent = list_consent
    if dialog_timeout:
        st.settings.dialog_timeout = dialog_timeout
    st.settings.save_policy()
    return json.dumps({"ok": True, "changes": changes}, indent=1)


# small helper so @app.tool decorators can reach the backend after startup
def st0() -> State:
    assert state.settings is not None, "ensure_state() not run yet"
    return state


def main() -> None:
    try:
        import asyncio
        asyncio.run(ensure_state())
    except Exception as e:
        print(f"desktop-mcp failed to initialize: {e}", file=sys.stderr)
        raise SystemExit(1)
    app.run(transport="stdio")


if __name__ == "__main__":
    main()
