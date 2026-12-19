"""Pure-Python uinput injector.

Creates one virtual keyboard and one virtual absolute+relative mouse via
/dev/uinput (no daemon, no root as long as the node is writable by the user).
Works identically under Wayland and X11 because events enter through the
kernel, exactly like a real device.
"""

from __future__ import annotations

import ctypes
import fcntl
import os
import struct
import time

from . import keymap

# ---- uinput ioctls (see linux/uinput.h) ----
UI_DEV_CREATE = 0x5501
UI_DEV_DESTROY = 0x5502
UI_SET_EVBIT = 0x40045564
UI_SET_KEYBIT = 0x40045565
UI_SET_RELBIT = 0x40045566
UI_SET_ABSBIT = 0x40045567

EV_SYN, EV_KEY, EV_REL, EV_ABS = 0x00, 0x01, 0x02, 0x03
SYN_REPORT = 0x00
ABS_X, ABS_Y = 0x00, 0x01
REL_X, REL_Y, REL_WHEEL, REL_HWHEEL = 0x00, 0x01, 0x06, 0x07

BTN_NAMES = {
    "left": 0x110, "right": 0x111, "middle": 0x112,
    "back": 0x114, "forward": 0x115, "extra": 0x113, "task": 0x119,
}

ABS_MAX = 30000  # normalized absolute coordinate range (like touchscreens)

_EVENT_FMT = "@llHHi"  # timeval(sec, usec), type, code, value
_EVENT_SIZE = struct.calcsize(_EVENT_FMT)


class UInputError(RuntimeError):
    pass


class _Device:
    def __init__(self, name: str, evbits: list[int], keybits: list[int] | None = None,
                 relbits: list[int] | None = None, absbits: list[int] | None = None,
                 absinfo: dict[int, tuple[int, int]] | None = None):
        try:
            self.fd = os.open("/dev/uinput", os.O_WRONLY | os.O_NONBLOCK)
        except OSError as e:
            raise UInputError(
                f"cannot open /dev/uinput: {e}. Grant access with a udev rule, e.g. "
                'KERNEL=="uinput", MODE="0666" (see install.sh / README).'
            ) from e
        try:
            for ev in evbits:
                fcntl.ioctl(self.fd, UI_SET_EVBIT, ev)
            for k in keybits or []:
                fcntl.ioctl(self.fd, UI_SET_KEYBIT, k)
            for r in relbits or []:
                fcntl.ioctl(self.fd, UI_SET_RELBIT, r)
            for a in absbits or []:
                fcntl.ioctl(self.fd, UI_SET_ABSBIT, a)
            self._setup(name)
            for code, (lo, hi) in (absinfo or {}).items():
                self._abs_setup(code, lo, hi)
            fcntl.ioctl(self.fd, UI_DEV_CREATE)
        except OSError as e:
            os.close(self.fd)
            raise UInputError(f"uinput device setup failed: {e}") from e
        # give libinput a moment to pick the device up
        time.sleep(0.15)

    def _setup(self, name: str) -> None:
        # struct uinput_setup { struct input_id id; char name[80]; __u32 ff_effects_max; }
        raw = struct.pack("HHHH", 0x19, 0x0553, 0x0001, 1)  # virtual, vendor, product, ver
        raw += name.encode()[:79].ljust(80, b"\0")
        raw += struct.pack("I", 0)
        # UI_DEV_SETUP = _IOW('U', 3, struct uinput_setup) ; size 92 = 0x5C
        UI_DEV_SETUP = 0x405C5503
        fcntl.ioctl(self.fd, UI_DEV_SETUP, raw)

    def _abs_setup(self, code: int, lo: int, hi: int) -> None:
        # struct uinput_abs_setup { __u16 code; __u16 padding; struct input_absinfo absinfo; }
        # struct input_absinfo { s32 value, minimum, maximum, fuzz, flat, resolution; }
        data = struct.pack("HHiiiiii", code, 0, 0, lo, hi, 0, 0, 0)
        # UI_ABS_SETUP = _IOW('U', 4, struct uinput_abs_setup) ; size 28 = 0x1C
        UI_ABS_SETUP = 0x401C5504
        fcntl.ioctl(self.fd, UI_ABS_SETUP, data)

    def write(self, etype: int, code: int, value: int) -> None:
        now = time.clock_gettime(time.CLOCK_REALTIME)
        sec, usec = int(now), int((now % 1) * 1_000_000)
        os.write(self.fd, struct.pack(_EVENT_FMT, sec, usec, etype, code, value))

    def syn(self) -> None:
        self.write(EV_SYN, SYN_REPORT, 0)

    def close(self) -> None:
        try:
            fcntl.ioctl(self.fd, UI_DEV_DESTROY)
        finally:
            os.close(self.fd)


class Injector:
    """Mouse + keyboard injection for one desktop session."""

    # bounding box of the whole desktop in logical coords; used to map
    # absolute coordinates into the 0..ABS_MAX normalized device range.
    def __init__(self, bounds: tuple[int, int, int, int] | None = None):
        keymap.apply_layout()  # adapt CHARMAP to the session keyboard layout
        keys = list(range(1, 0x1FF))  # all EV_KEY codes we may need
        self.kbd = _Device("desktop-mcp keyboard", [EV_KEY], keybits=keys)
        self.mouse = _Device(
            "desktop-mcp mouse",
            [EV_KEY, EV_REL, EV_ABS],
            keybits=list(BTN_NAMES.values()),
            relbits=[REL_X, REL_Y, REL_WHEEL, REL_HWHEEL],
            absbits=[ABS_X, ABS_Y],
            absinfo={ABS_X: (0, ABS_MAX), ABS_Y: (0, ABS_MAX)},
        )
        self.bounds = bounds  # (x, y, w, h) or None -> set by backend
        self.last_pos: tuple[int, int] | None = None
        self._down: set[int] = set()
        self._down_keys: set[int] = set()

    def set_bounds(self, bounds: tuple[int, int, int, int]) -> None:
        self.bounds = bounds

    # ---------- pointer ----------

    def move_abs(self, x: int, y: int) -> None:
        if self.bounds is None:
            raise UInputError("desktop bounds unknown; cannot map absolute coordinates")
        bx, by, bw, bh = self.bounds
        nx = round((x - bx) / max(bw - 1, 1) * ABS_MAX)
        ny = round((y - by) / max(bh - 1, 1) * ABS_MAX)
        nx = min(max(nx, 0), ABS_MAX)
        ny = min(max(ny, 0), ABS_MAX)
        self.mouse.write(EV_ABS, ABS_X, nx)
        self.mouse.write(EV_ABS, ABS_Y, ny)
        self.mouse.syn()
        self.last_pos = (x, y)

    def move_rel(self, dx: int, dy: int) -> None:
        self.mouse.write(EV_REL, REL_X, dx)
        self.mouse.write(EV_REL, REL_Y, dy)
        self.mouse.syn()
        if self.last_pos:
            self.last_pos = (self.last_pos[0] + dx, self.last_pos[1] + dy)

    def button(self, name: str, down: bool) -> None:
        code = BTN_NAMES[name.lower()]
        self.mouse.write(EV_KEY, code, 1 if down else 0)
        self.mouse.syn()
        if down:
            self._down.add(code)
        else:
            self._down.discard(code)

    def click(self, button: str = "left", x: int | None = None, y: int | None = None,
              double: bool = False) -> None:
        if x is not None and y is not None:
            self.move_abs(x, y)
        self.button(button, True)
        time.sleep(0.02)
        self.button(button, False)
        if double:
            time.sleep(0.05)
            self.button(button, True)
            time.sleep(0.02)
            self.button(button, False)

    def drag(self, x1: int, y1: int, x2: int, y2: int, button: str = "left",
             steps: int = 24, hold: float = 0.05) -> None:
        self.move_abs(x1, y1)
        time.sleep(hold)
        self.button(button, True)
        for i in range(1, steps + 1):
            t = i / steps
            self.move_abs(round(x1 + (x2 - x1) * t), round(y1 + (y2 - y1) * t))
            time.sleep(0.004)
        time.sleep(hold)
        self.button(button, False)

    def scroll(self, vertical: int = 0, horizontal: int = 0,
               x: int | None = None, y: int | None = None) -> None:
        if x is not None and y is not None:
            self.move_abs(x, y)
        if vertical:
            self.mouse.write(EV_REL, REL_WHEEL, vertical)
        if horizontal:
            self.mouse.write(EV_REL, REL_HWHEEL, horizontal)
        self.mouse.syn()

    # ---------- keyboard ----------

    def key(self, keycode: int, down: bool) -> None:
        self.kbd.write(EV_KEY, keycode, 1 if down else 0)
        self.kbd.syn()
        if down:
            self._down_keys.add(keycode)
        else:
            self._down_keys.discard(keycode)

    def tap(self, keycode: int, hold: float = 0.012) -> None:
        self.key(keycode, True)
        time.sleep(hold)
        self.key(keycode, False)

    def press_chord(self, spec: str) -> None:
        mods, main = keymap.parse_chord(spec)
        keycodes: list[int] = [keymap.keycode_for_name(m) for m in mods]
        shift = False
        if len(main) == 1:
            kc, shift = keymap.keys_for_char(main)
        else:
            kc = keymap.keycode_for_name(main)
        if shift:
            keycodes.append(keymap.KEYS["shift"])
        try:
            for k in keycodes:
                self.key(k, True)
                time.sleep(0.012)
            self.key(kc, True)
            time.sleep(0.02)
            self.key(kc, False)
        finally:
            # always release modifiers, even if the main key failed
            for k in reversed(keycodes):
                self.key(k, False)
            time.sleep(0.008)

    def type_text(self, text: str, char_delay: float = 0.01) -> None:
        shift_held = False
        pressed_mods: list[int] = []
        try:
            for ch in text:
                if ch == "\n":
                    self.tap(keymap.CHARMAP["\n"][0])
                    continue
                if ch == "\t":
                    self.tap(keymap.CHARMAP["\t"][0])
                    continue
                kc, shift = keymap.keys_for_char(ch)
                if shift and not shift_held:
                    self.key(keymap.KEYS["shift"], True)
                    pressed_mods.append(keymap.KEYS["shift"])
                    shift_held = True
                elif not shift and shift_held:
                    self.key(keymap.KEYS["shift"], False)
                    pressed_mods.pop()
                    shift_held = False
                    # XWayland/X11 clients may still apply the just-released
                    # modifier to the *next* keydown (observed with KCalc:
                    # "9*9" -> "9x" because the 9 arrived as ')' on de and
                    # KCalc silently swallowed the stray paren). Measured on
                    # a warm KCalc: 20ms/60ms still fail ~50-60% of trials,
                    # 100ms was clean in 7/7 runs. Do not lower casually.
                    time.sleep(0.1)
                self.tap(kc)
                if char_delay:
                    time.sleep(char_delay)
        finally:
            while pressed_mods:
                self.key(pressed_mods.pop(), False)

    def release_all(self) -> None:
        for code in list(self._down_keys):
            self.kbd.write(EV_KEY, code, 0)
        self.kbd.syn()
        self._down_keys.clear()
        for code in list(self._down):
            self.mouse.write(EV_KEY, code, 0)
        self.mouse.syn()
        self._down.clear()

    def close(self) -> None:
        try:
            self.kbd.close()
        finally:
            self.mouse.close()


def uinput_available() -> bool:
    try:
        fd = os.open("/dev/uinput", os.O_WRONLY | os.O_NONBLOCK)
    except OSError:
        return False
    os.close(fd)
    return True
