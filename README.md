# desktopMCP

Desktop-control MCP server for **KDE Plasma, GNOME, Sway, Hyprland and COSMIC**
(Wayland) plus any **X11** session — with a **human-in-the-loop consent dialog
for every action**.

An AI agent (opencode, Claude Desktop, …) can screenshot your screens and individual
windows (even occluded/background ones), move the mouse, type, manage windows and
virtual desktops, and drive app widgets via accessibility — but **only after you
approve each permission** in a popup that shows *what* will be controlled and *why*,
and lets you choose how long the grant lives (once / 5 min / 10 min / …).

> **Tested end-to-end on Fedora 45:** KDE Plasma 6, GNOME 51 (via the bundled
> Shell extension), Sway, Hyprland, COSMIC (capture/monitors/input; cosmic-comp
> exposes no public window API) — plus any EWMH X11 session. Full window control
> and screenshots on real X servers; under a Wayland compositor's XWayland,
> window management works but capture does not (rootless XWayland).

## Features

| Area | Capabilities | How |
| --- | --- | --- |
| Screenshots | workspace / single screen / **single window (background OK)** / area, optional cursor, optional OCR (tesseract), optional save-to-file | KWin `org.kde.KWin.ScreenShot2` D-Bus (fd passing); spectacle CLI fallback |
| Mouse | move (absolute/relative), click, double/right/middle, drag, scroll | pure-Python `/dev/uinput` virtual device |
| Keyboard | type text, press keys/chords (`ctrl+alt+t`), release-all panic button; **layout-aware** (de/us via auto-detect) | `/dev/uinput` |
| Windows | list/info/activate/close/minimize/maximize/fullscreen/keep-above/move-resize/send-to-desktop/keys | KWin scripting (`org.kde.kwin.Scripting` throwaway JS) |
| Virtual desktops | list / switch | `org.kde.KWin.VirtualDesktopManager` |
| Monitors | geometry, scale, kscreen `priority`, `primary` = main monitor (lowest priority), plus KWin's focus-following `active_output` | kscreen-doctor + KWin |
| UI automation | find elements by name/role/text, read tree, click, focus, set text — **works on background windows** | AT-SPI2 (`pyatspi` via `gi`) |
| OCR | text recognition on any capture (`ocr=true`) | tesseract |

### Consent model

* Scopes are **per monitor** (kscreen output name), and one approval always
  covers everything below it:

  | scope | allows |
  |---|---|
  | `view:DP-2` | look at that monitor: screenshots (screen/area/window on it), reading accessibility trees |
  | `control:DP-2` | `view` **plus** mouse, keyboard and window management on that monitor |
  | `view:ALL` / `control:ALL` | the same across every monitor (asked when an action spans monitors) |
  | `lists:windows` | window enumeration — free once any grant exists (or always, in `standard` mode) |
  | `consent:policy` | changing the policy; never implied, always asks |

  A `control:DP-2` grant therefore answers **one dialog** for screenshots,
  clicks, typing and window ops targeting DP-2; keyboard injection physically
  goes through one virtual device, so the grant also permits delivering keys
  while a window on another monitor is focused — the monitor names what you
  approved the agent to *target*.
* A grant is a lifetime chosen in the dialog: **once**, minutes (default **10 min**),
  or *always (until revoked)*. Grants persist across calls until they expire
  (`~/.local/state/desktop-mcp/consents.json`).
* The MCP caller may propose options/default per call (`consent: {minutes, default_minutes,
  options}`); the human always has the final say.
* The dialog is `kdialog` (fallback `zenity`); no answer within
  `DESKTOPMCP_CONSENT_TIMEOUT` (default 120 s) = **deny**. Cancel/Esc = deny.
* Modes: `on` (default, ask), `auto` (silent grants — testing), `off` (no checks — dangerous).
  Change at runtime with the `set_consent_policy` tool; revoke with `consent_revoke`
  (omit `scope` to wipe every grant).
* Read-only tools (`desktop_info`, `list_monitors`, `window_info`, …) normally need no
  consent; `DESKTOPMCP_CONSENT_LISTS=strict` makes window enumeration ask too.

## Desktop environment support

The backend is chosen automatically from the session environment
(`get_backend()` in `desktop_mcp/backend.py`). Everything below was
end-to-end validated in Fedora 45 VMs (`tests_vm/vm_validate.py`).

| Session | Backend | Windows | Capture | Monitors | Input | Notes |
| --- | --- | --- | --- | --- | --- | --- |
| **KDE Plasma / Wayland** | `kwin` (native) | ✅ full | ✅ incl. occluded windows | ✅ kscreen | ✅ | reference backend |
| **Sway / wlroots** | `sway` (i3-IPC + grim) | ✅ full | ✅ grim | ✅ | ✅ | minimize=scratchpad; move_resize auto-floats |
| **Hyprland** | `hyprland` (hyprctl + grim) | ✅ full | ✅ grim | ✅ | ✅ | supports the 0.56+ Lua dispatcher API (`hl.dsp.*`) with legacy fallback |
| **GNOME / Wayland** | `gnome-shell` (+ companion ext.) | ✅ | ✅ | ✅ DisplayConfig | ✅ | needs the bundled Shell extension for windows + capture (see below) |
| **COSMIC / Wayland** | `cosmic` (grim + cosmic-randr) | ⚠️ none | ✅ grim | ✅ | ✅ | cosmic-comp exposes no public window API; window ops return a clear not-supported |
| **any X11 session** | `x11` (EWMH/Xlib) | ✅ full | ✅ (COMPOSITE overlay on a real X server) | ✅ | ✅ | XWayland is rootless → GetImage/capture not available there (window management via xwm still works) |

* Input (uinput) and AT-SPI accessibility are DE-agnostic and work everywhere.
* Under a Wayland **compositor's XWayland**, the `x11` backend manages X11
  windows fine but cannot screenshot (rootless XWayland has no root GetImage) —
  use the compositor's native backend for capture.

### GNOME companion extension

GNOME 49+ allow-lists the private screenshot D-Bus API and removed `Eval` and
every public window API, so on GNOME the window + capture features go through
a tiny bundled Shell extension (`gnome-extension/`, exports
`org.gnome.Shell.DesktopMCP`):

```bash
gnome-extensions install --force gnome-extension
gnome-extensions enable desktopmcp@local
```

On GNOME 51 the shell only rescans `~/.local/share/gnome-shell/extensions` at
session start, so a **fresh install needs one re-login** to appear.
Without the extension the GNOME backend still provides monitors + input and
returns actionable not-supported messages for window/capture ops.

## Requirements

* One of: KDE Plasma 6, GNOME (45+ incl. 49/50/51), Sway, Hyprland, COSMIC —
  Wayland session — **or** any EWMH X11 session.
* Python ≥ 3.12 with `python3-gi` + gir1.2-atspi-2.0 (system packages), `pip` available
* Consent dialog: `kdialog` (kde-cli-tools) or `zenity` (GTK, non-KDE DEs)
* Per backend: KDE → `kscreen-doctor`, KWin scripting D-Bus; Sway/Hyprland/COSMIC
  → `grim` (and `wl-clipboard`/`slurp` optional); GNOME → the companion Shell
  extension (see above); X11 → `python3-xlib`.
* optional: `tesseract` + eng traineddata (OCR), `spectacle` (KDE capture fallback)

## Install

```bash
./install.sh
```

This

1. creates `.venv` (`--system-site-packages` to reuse system PyGObject),
2. copies the interpreter to `.venv/bin/desktop-mcp-runner`,
3. installs `~/.local/share/applications/desktop-mcp.desktop` containing
   `X-KDE-DBUS-Restricted-Interfaces=org.kde.KWin.ScreenShot2` and refreshes
   `kbuildsycoca6`.

Step 2+3 matter: **KWin authorizes ScreenShot2 callers by matching the executable
(`/proc/<pid>/exe`) against a `.desktop` file's `Exec=`.** That's why the server must
run via `desktop-mcp-runner`, not plain `python` — otherwise window/screen capture is
refused (`NoAuthorized`) and only the spectacle fallback works (no background-window
capture). Also required: `/dev/uinput` writable by your user (install.sh sets up an
`udev` rule hint if it isn't; many distros already grant it via the `input` group).

Then run/test:

```bash
DESKTOPMCP_CONSENT_MODE=auto .venv/bin/desktop-mcp-runner test_smoke.py         # backend
DESKTOPMCP_CONSENT_MODE=auto .venv/bin/desktop-mcp-runner test_mcp_client.py    # MCP protocol
.venv/bin/python test_consent_scopes.py                                         # scope hierarchy unit test
.venv/bin/desktop-mcp-runner test_keyboard_roundtrip.py                         # live typing (opens Kate)
.venv/bin/desktop-mcp-runner server.py                                          # the server itself
```

## Integrate into opencode

`~/.config/opencode/opencode.json`:

```json
{
  "mcp": {
    "desktop": {
      "type": "local",
      "command": ["/path/to/desktopMCP/.venv/bin/desktop-mcp-runner",
                   "/path/to/desktopMCP/server.py"],
      "environment": { "DESKTOPMCP_CONSENT_MODE": "on" },
      "enabled": true
    }
  }
}
```

**Use the `desktop-mcp-runner` path** (not python) or capture authorization breaks.

## Secrets without chat (SafeApproval integration)

`keyboard_type` and `a11y_set_text` accept a SafeApproval **`secret_handle`**
instead of `text`. Another MCP server (e.g. a password-vault MCP) stores the
value in SafeApproval's RAM-only vault and passes only the opaque handle
(`"sec-…"`); this server fetches the value daemon-to-daemon over the local
SafeApproval socket and injects it. The value never appears in chat, tool
results, logs or the consent dialog (only the label does), and handles
created with `require_approval` trigger a human approval round before the
value is released.

```python
# in the vault MCP server:
h = SafeApproval().secret_store(pw, label="bitwarden: github",
                                require_approval=True)["handle"]
# the agent then only ever sees h:
#   keyboard_type(secret_handle=h, reason="login at github")
```

The client is vendored (`desktop_mcp/safeapproval.py`, stdlib-only); the
canonical copy ships with SafeApproval (`safeapproval_client.py`, deployed
to `/usr/local/lib/safeapproval/`). Socket discovery:
`$SAFEAPPROVAL_SOCKET` → `$SUDOMCP_SOCKET` → `/run/safeapproval/agent.sock`.
The server process user needs permission on that socket (SafeApproval's
`socket_group`). Without SafeApproval installed the tools behave exactly as
before — `secret_handle` simply errors as unreachable.

## Configuration (env)

| Variable | Default | Meaning |
| --- | --- | --- |
| `DESKTOPMCP_CONSENT_MODE` | `on` | `on` ask / `auto` silent grants / `off` no checks |
| `DESKTOPMCP_DEFAULT_MINUTES` | `10` | preselected grant lifetime (`0` = once) |
| `DESKTOPMCP_CONSENT_OPTIONS` | `once,5,10,30,60,1440` | offered lifetimes (`once`, `always`, `Nm`, `Nh`, `Nd` tokens ok) |
| `DESKTOPMCP_CONSENT_TIMEOUT` | `120` | dialog seconds before auto-deny |
| `DESKTOPMCP_PROVIDER` | `auto` | `auto`/`kdialog`/`zenity`/`sudo` (`sudo` = planned, see TODO.md) |
| `DESKTOPMCP_CONSENT_LISTS` | `standard` | `strict` = enumeration tools also ask |
| `DESKTOPMCP_STORE` | `~/.local/state/desktop-mcp` | grants + policy + log dir |
| `DESKTOPMCP_LOG` | `<store>/server.log` | log file |
| `SAFEAPPROVAL_SOCKET` | `/run/safeapproval/agent.sock` | daemon socket for `secret_handle` fetches |

A runtime `policy.json` (written via `set_consent_policy`) overrides the env until
`consent_revoke`/file removal.

## Notes & limitations (Wayland)

* There is **no per-window input injection** on Wayland. `window_send_keys` focuses the
  target first, injects via uinput, optionally restores focus (`restore_focus=true`).
  For background interaction use the `a11y_*` tools instead (AT-SPI actions go to the
  widget directly, no focus needed).
* Screenshots of *other* windows are authorized by KWin only through the `.desktop`
  mechanism above; the same trick is needed for any new entry point.
* Key injection uses a virtual keyboard device; XWayland and native apps treat it as a
  real keyboard (works globally). `keyboard_type` maps characters through the current
  keyboard layout (auto-detected; `de` and `us` modelled, unknown layouts fall back to
  US). Dead keys (`^ ° '` on de), AltGr-only characters (`@ [ { € µ`) and emoji are not
  typeable via simple taps and raise a clear error — clipboard-paste fallback is TODO.
  Every input action releases all keys on completion, so nothing can stick.
* **XWayland clients need ~100 ms after a modifier release** before the next
  keydown, or that key arrives *with* the stale modifier (KCalc: `9*9` -> the 9
  came in as `)` on de and vanished; `keyboard_type("9*9=")` then reads
  "Malformed expression"). Measured: 20/60 ms fail ~half of trials, 100 ms is
  clean. `type_text` and the `window_send_keys` wake-tap use this value.
  This is a KWin/XWayland-side quirk (events are delivered in order, yet the
  modifier state lags ~100 ms behind — a cliff, not a gradient); intentionally
  not reported upstream, worked around here.
  Cold-mapped windows additionally swallow the first key after activation —
  `window_send_keys` absorbs that with a harmless Shift wake tap.
* **QML-accelerated surfaces can be missing from ScreenShot2 captures** (e.g. KCalc's
  display area rendered black while visible on the real monitor). If a capture of a
  Qt Quick app looks empty, re-capture (window or screen mode) or read state via AT-SPI
  or the window title instead of trusting one frame.
* Kickoff (`Alt+F2` style) launcher popups shift position and close on stray clicks;
  drive them via `a11y_set_text` + `a11y_action` rather than guessed pixel coords. A
  first-class `run_app` tool would remove this entirely (see TODO).
* Virtual-desktop numbers (`AF_1`…) map to ids; `desktop_switch`/`window_set_desktop`
  accept number, name, or id.

## Layout

```
server.py              FastMCP stdio server, ~34 tools, consent guard on each
desktop_mcp/
  config.py            env + policy.json settings
  consent.py           grant store (JSON), ConsentManager, ConsentRequest
  dialogs.py           kdialog/zenity/[sudo] consent providers
  backend.py           backend interface, Monitor/WinInfo/CapResult, get_backend() DE dispatch
  kwin.py              KWin Wayland backend (ScreenShot2, scripting RPC, kscreen)
  sway.py              Sway backend (native i3-IPC over SWAYSOCK + grim)
  hyprland.py          Hyprland backend (hyprctl -j + grim; 0.56+ Lua dispatchers)
  gnome.py             GNOME backend (DisplayConfig, uinput, D-Bus capture, companion ext.)
  cosmic.py            COSMIC backend (grim capture + cosmic-randr monitors)
  grimcap.py           shared grim-based capture helper
  x11.py               X11 backend (python-xlib) — real X servers + XWayland window mgmt
  uinput.py            virtual keyboard+mouse injector (pure Python)
  keymap.py            char/keyname -> keycode mapping for uinput
  a11y.py              AT-SPI2 tree/actions
  ocr.py               tesseract wrapper
gnome-extension/       GNOME Shell companion extension (DesktopMCP D-Bus)
tests_vm/              in-guest capability validator (VM lab)
install.sh             venv + runner + .desktop ScreenShot2 auth + checks
test_smoke.py          backend smoke test (capture/windows/input)
test_mcp_client.py     spawns server.py over stdio and exercises MCP calls
```
