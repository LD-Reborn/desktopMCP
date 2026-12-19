# TODO / Roadmap

## 1. interactiveSudo consent provider (planned — NOT implemented)

Goal: consent requests can be routed through **interactiveSudo** (the Matrix
human-in-the-loop approval flow) instead of, or in addition to, local dialogs —
useful when nobody is at the screen but the user should still approve remotely.

Already in place:

* `desktop_mcp/dialogs.py::SudoProvider` (name `sudo`) — selected via
  `DESKTOPMCP_PROVIDER=sudo`; currently raises `NotImplementedError`.
* The provider interface is a single `async ask(req, settings) -> int | None`
  (`None` = deny), so the integration is self-contained.

Open design points:

* How the server reaches interactiveSudo: (a) its MCP/HTTP API as a client,
  (b) its CLI, or (c) direct Matrix send + sync on the approval reaction.
  Prefer (a)/(b) if interactiveSudo exposes them — do not duplicate its
  approval/timeout logic.
* Map approval results to lifetimes: thumbs-up = approve with the preselected
  (default) minutes; comment text could carry "grant 30m"; thumbs-down/timeout
  = deny. Alternatively present the lifetime choice as a numbered list reply.
* Audit trail: log Matrix message ids next to grants in `consents.json`.
* Decide interaction with local dialogs: sudo provider as *additional* channel
  (first responder wins) vs *replacement*.

## 2. Input backend alternatives

* **EIS / libei** (`libei`, Portal Screen Copy): the "blessed" Wayland input
  injection API; would replace the `/dev/uinput` hack and per-caller `.desktop`
  ScreenShot2 trick with proper portal permission prompts. Needs a portal
  implementation that grants to our app id; watch xdg-desktop-portal 6.
* **Clipboard paste** (`wl-copy` + Ctrl+V + restore) for characters that simple
  key taps cannot produce: dead keys (`^ ° '` on de), AltGr-only characters
  (`@ [ { € µ`) and emoji. `keyboard_type` currently rejects them explicitly.
* **More keyboard layouts**: `de` and `us` are modelled and auto-detected; other
  layouts fall back to US physical positions with a warning. Adding a layout =
  one table in `keymap.LAYOUT_OVERRIDES`; verify with
  `test_keyboard_roundtrip.py` (injects into Kate, reads back via AT-SPI).

## 3. Window/automation polish

* Optional refinement: one dialog bundling several scopes as a checklist (e.g.
  approve `view:DP-2` + `control:DP-3` in a single popup). The per-monitor
  `view`/`control` hierarchy already removed the dialog spam that motivated it.
* `run_app` tool: start applications via KWin scripting/QProcess — removes the
  whole Kickoff click/search/coordinate dance (flaky in practice: popups shift
  position, stray clicks launch favorites, fullscreen overlays distort consent
  scopes).
* `window_wait` tool: block until a window with title/class/geometry predicate
  appears/disappears (poll windowList) — makes agent flows much calmer. Also
  fixes a11y-find races against lazy-loaded views (empty wallpaper grid right
  after opening a KCM returned no items; had to retry by hand).
* Per-window consent revocation UI (a small `desktop-mcp-cli revoke` helper).
* a11y: table/list lazy loading flags, `a11y_text` bulk-dump of a subtree.
* OCR languages beyond `eng` (needs tesseract traineddata installs).

## 4. Packaging

* `pyproject.toml` + console scripts (`desktop-mcp-server`, `desktop-mcp-install`).
* Upstreamable consent dialog as reusable KF6 component (kdialog `--menu` is a
  compromise: no rich HTML, no per-option descriptions).
