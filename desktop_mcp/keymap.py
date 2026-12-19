"""Key symbol tables: names -> evdev keycodes, text -> (keycode, shift).

The evdev tables drive the uinput injector (Wayland/X11 alike); the keysym
table drives KWin's sendInputKeyEvent* for background key injection.
"""

from __future__ import annotations

import os

# evdev key codes (Linux input-event-codes.h)
KEYS: dict[str, int] = {
    "esc": 1, "escape": 1,
    "1": 2, "2": 3, "3": 4, "4": 5, "5": 6, "6": 7, "7": 8, "8": 9, "9": 10, "0": 11,
    "minus": 12, "equal": 13, "backspace": 14, "tab": 15,
    "enter": 28, "return": 28,
    "ctrl": 29, "ctrl_l": 29, "control": 29, "ctrl_r": 97,
    "alt": 56, "alt_l": 56, "altgr": 100, "alt_r": 100,
    "shift": 42, "shift_l": 42, "shift_r": 54,
    "capslock": 58, "caps": 58,
    "f1": 59, "f2": 60, "f3": 61, "f4": 62, "f5": 63, "f6": 64,
    "f7": 65, "f8": 66, "f9": 67, "f10": 68, "f11": 69, "f12": 70,
    "super": 125, "win": 125, "meta": 125, "super_l": 125, "super_r": 126,
    "compose": 127, "menu": 139, "contextmenu": 139, "help": 146,
    "pause": 119, "scrolllock": 70, "numlock": 69,
    "printscreen": 210, "print": 210,
    "insert": 110, "ins": 110, "delete": 111, "del": 111,
    "home": 102, "pageup": 104, "pgup": 104,
    "end": 107, "pagedown": 109, "pgdn": 109,
    "right": 106, "left": 105, "down": 108, "up": 103,
    "space": 57, "spacebar": 57,
    "audio_mute": 113, "audio_play": 164, "audio_prev": 163, "audio_next": 165,
    "volume_down": 114, "volume_up": 115,
    "brightnessdown": 225, "brightnessup": 224,
}

MODIFIERS = {"ctrl", "ctrl_l", "ctrl_r", "control", "shift", "shift_l", "shift_r",
             "alt", "alt_l", "alt_r", "altgr", "super", "super_l", "super_r",
             "win", "meta"}

# US-layout text map: char -> (keycode, needs_shift)
# NOTE: evdev codes are physical key positions (ANSI): top row is 16..25
# (q w e r t y u i o p), home row 30..38, bottom row 44..50.
CHARMAP: dict[str, tuple[int, bool]] = {}

for _i, _c in enumerate("qwertyuiop"):
    CHARMAP[_c] = (16 + _i, False)
    CHARMAP[_c.upper()] = (16 + _i, True)
for _i, _c in enumerate("asdfghjkl"):
    CHARMAP[_c] = (30 + _i, False)
    CHARMAP[_c.upper()] = (30 + _i, True)
for _i, _c in enumerate("zxcvbnm"):
    CHARMAP[_c] = (44 + _i, False)
    CHARMAP[_c.upper()] = (44 + _i, True)
for _i, _c in enumerate("1234567890"):
    CHARMAP[_c] = (2 + _i, False)
    CHARMAP["!@#$%^&*()"[_i]] = (2 + _i, True)

CHARMAP.update({
    " ": (57, False), "\t": (15, False), "\n": (28, False),
    "`": (41, False), "~": (41, True),
    "-": (12, False), "_": (12, True),
    "=": (13, False), "+": (13, True),
    "[": (26, False), "{": (26, True),
    "]": (27, False), "}": (27, True),
    "\\": (43, False), "|": (43, True),
    ";": (39, False), ":": (39, True),
    "'": (40, False), '"': (40, True),
    ",": (51, False), "<": (51, True),
    ".": (52, False), ">": (52, True),
    "/": (53, False), "?": (53, True),
})
del _i, _c

# Physical positions differ on other layouts: keys are at the same evdev
# *codes* but produce different characters. Overrides replace/extend the US
# base map. AltGr-only characters (@ { [ on de) are not supported via type_text.
_US_BASE = dict(CHARMAP)

LAYOUT_OVERRIDES: dict[str, dict[str, tuple[int, bool]]] = {
    "us": {},
    "de": {
        # y and z sit at each other's US physical positions (verified live)
        "y": (44, False), "Y": (44, True),
        "z": (21, False), "Z": (21, True),
        # umlauts + sharp s (xkb symbols/de: AE11=ssharp, AD11=oe, AC10/11)
        "ü": (26, False), "Ü": (26, True),
        "ö": (39, False), "Ö": (39, True),
        "ä": (40, False), "Ä": (40, True),
        "ß": (12, False), "?": (12, True),
        # shifted digits on de:  1! 2" 3§ 4$ 5% 6& 7/ 8( 9) 0=
        "!": (2, True), "\"": (3, True), "§": (4, True), "$": (5, True),
        "%": (6, True), "&": (7, True), "/": (8, True), "(": (9, True),
        ")": (10, True), "=": (11, True),
        # ISO extra key left of Y
        "<": (86, False), ">": (86, True),
        # bottom right: de '-' sits where US has '/'
        "-": (53, False), "_": (53, True),
        ";": (51, True), ":": (52, True),
        # +* is AD12=xkb 35 -> evdev 27 (next to ü); #' is BKSL -> evdev 43
        "+": (27, False), "*": (27, True),
        "#": (43, False), "'": (43, True),
    },
}

# characters whose only US mapping would type the WRONG key on de
# (e.g. US '[' shares evdev 26 with 'ü'); AltGr-only chars are unsupported.
LAYOUT_REMOVE: dict[str, set[str]] = {
    "de": {"[", "]", "{", "}", "\\", "|", "`", "~"},
}

LAYOUT = "us"


def detect_layout() -> str:
    """Best-effort current keyboard layout: env -> KDE kxkbrc -> localectl."""
    env = os.environ.get("XKB_DEFAULT_LAYOUT", "").split(",")[0].strip().lower()
    if env:
        return env
    import shutil as _sh
    import subprocess as _sp
    try:
        kcfg = _sh.which("kreadconfig6") or _sh.which("kreadconfig5")
        if kcfg:
            out = _sp.run([kcfg, "--file", "kxkbrc", "--group", "Layout", "--key", "List"],
                          capture_output=True, text=True, timeout=5).stdout.strip()
            if out:
                return out.split(",")[0].strip().lower()
    except Exception:
        pass
    try:
        out = _sp.run(["localectl", "status"], capture_output=True, text=True, timeout=5).stdout
        for line in out.splitlines():
            if "X11 Layout" in line:
                return line.split(":", 1)[1].strip().split(",")[0].lower()
    except Exception:
        pass
    return "us"


def apply_layout(name: str | None = None) -> str:
    """Rebuild CHARMAP for a layout ('de', 'us'); unknown layouts keep US base."""
    global LAYOUT
    name = (name or detect_layout()).lower()
    if name not in LAYOUT_OVERRIDES:
        import logging
        logging.getLogger("desktop-mcp.keymap").warning(
            "keyboard layout %r not modelled, assuming US physical positions; "
            "type_text may mistype layout-specific characters", name)
        name = "us" if name != "us" else name
    CHARMAP.clear()
    CHARMAP.update(_US_BASE)
    CHARMAP.update(LAYOUT_OVERRIDES.get(name, {}))
    for ch in LAYOUT_REMOVE.get(name, ()):
        CHARMAP.pop(ch, None)
    LAYOUT = name
    return name

# X11 keysyms for background key injection (KWin scripting)
KEYSYM_BY_NAME: dict[str, int] = {
    "esc": 0xFF1B, "escape": 0xFF1B, "enter": 0xFF0D, "return": 0xFF0D,
    "tab": 0xFF09, "backspace": 0xFF08, "delete": 0xFFFF, "insert": 0xFF63,
    "home": 0xFF50, "end": 0xFF57, "pageup": 0xFF55, "pagedown": 0xFF56,
    "left": 0xFF51, "up": 0xFF52, "right": 0xFF53, "down": 0xFF54,
    "menu": 0xFF67, "printscreen": 0xFF61, "pause": 0xFF13,
    "capslock": 0xFFE5, "scrolllock": 0xFF14, "numlock": 0xFF7F,
    "ctrl": 0xFFE3, "shift": 0xFFE1, "alt": 0xFFE9, "super": 0xFFEB,
    "f1": 0xFFBE, "f2": 0xFFBF, "f3": 0xFFC0, "f4": 0xFFC1, "f5": 0xFFC2,
    "f6": 0xFFC3, "f7": 0xFFC4, "f8": 0xFFC5, "f9": 0xFFC6, "f10": 0xFFC7,
    "f11": 0xFFC8, "f12": 0xFFC9,
    "audio_play": 0x1008FF14, "audio_prev": 0x1008FF16, "audio_next": 0x1008FF15,
    "audio_mute": 0x1008FF12, "volume_down": 0x1008FF11, "volume_up": 0x1008FF13,
}


def keysym_for_char(ch: str) -> int:
    """X keysym for a character (latin1 maps directly, else named)."""
    if ch in KEYSYM_BY_NAME and len(ch) > 1:
        return KEYSYM_BY_NAME[ch]
    return ord(ch)


def parse_chord(spec: str) -> tuple[list[str], str]:
    """'ctrl+alt+t' -> (['ctrl', 'alt'], 't'); single keys return no mods."""
    parts = [p.strip().lower() for p in spec.split("+") if p.strip()]
    if not parts:
        raise ValueError("empty key specification")
    if len(parts) == 1:
        return [], parts[0]
    mods, main = parts[:-1], parts[-1]
    for m in mods:
        if m not in MODIFIERS:
            raise ValueError(f"unknown modifier {m!r} in key spec {spec!r}")
    return mods, main


def keys_for_char(ch: str) -> tuple[int, bool]:
    """(keycode, shift) for a printable character; KeyError if unsupported."""
    try:
        return CHARMAP[ch]
    except KeyError:
        raise KeyError(f"character {ch!r} is not typeable via uinput keymap "
                       "(use keyboard_press with named keys, see TODO for clipboard support)") from None


def keycode_for_name(name: str) -> int:
    """Keycode for a key name like 'enter'/'f5' or a single character."""
    name = name.lower()
    if name in KEYS:
        return KEYS[name]
    if len(name) == 1 and name in CHARMAP:
        return CHARMAP[name][0]
    raise KeyError(f"unknown key name {name!r}")


def keysym_for_name(name: str) -> int:
    """X keysym for a key name or single character."""
    if len(name) == 1:
        return ord(name)
    low = name.lower()
    if low in KEYSYM_BY_NAME:
        return KEYSYM_BY_NAME[low]
    raise KeyError(f"no keysym known for key name {name!r}")
