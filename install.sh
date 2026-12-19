#!/usr/bin/env bash
# desktop-mcp installer (KDE Plasma / Wayland focus)
# - creates .venv with deps
# - creates a named interpreter copy + .desktop entry so KWin authorizes
#   ScreenShot2 (background-window capture) for THIS binary only
# - verifies prerequisites and prints remaining manual steps
set -euo pipefail
cd "$(dirname "$0")"

VENV=.venv
RUNNER="$VENV/bin/desktop-mcp-runner"
DESKTOP_APP="${XDG_DATA_HOME:-$HOME/.local/share}/applications/desktop-mcp.desktop"

echo "== desktop-mcp install =="

# 1. venv
if [ ! -x "$VENV/bin/python" ]; then
  echo "--> creating venv"
  python3 -m venv --system-site-packages "$VENV"
fi
"$VENV/bin/pip" install -q -r requirements.txt
echo "--> venv ok ($("$VENV/bin/python" --version))"

# 2. named interpreter copy: KWin matches /proc/PID/exe against the
#    desktop file's Exec=, so the server must run from this copy.
REAL_PY="$(readlink -f "$VENV/bin/python")"
echo "--> creating runner $RUNNER (copy of $REAL_PY)"
cp -f "$REAL_PY" "$RUNNER"
# pyvenv.cfg keeps it a working venv interpreter

# 3. desktop entry declaring the restricted interface (the official,
#    documented Plasma mechanism - same one spectacle uses)
mkdir -p "$(dirname "$DESKTOP_APP")"
cat > "$DESKTOP_APP" <<EOF
[Desktop Entry]
Type=Application
Name=desktop-mcp
Comment=Consent-guarded desktop automation MCP server
Exec=$(realpath "$RUNNER")
NoDisplay=true
X-KDE-DBUS-Restricted-Interfaces=org.kde.KWin.ScreenShot2
EOF
echo "--> wrote $DESKTOP_APP"
command -v kbuildsycoca6 >/dev/null && kbuildsycoca6 --noincremental 2>/dev/null || true
echo "--> sycoca refreshed"

# 4. checks
echo
echo "== prerequisites =="
ok() { echo "  [ok]   $1"; }
bad() { echo "  [MISS] $1"; }

command -v kdialog >/dev/null && ok "kdialog (consent dialogs)" \
  || (command -v zenity >/dev/null && ok "zenity (consent dialogs)" \
  || bad "kdialog or zenity needed for consent popups")

[ -w /dev/uinput ] && ok "/dev/uinput writable (input injection)" \
  || bad "/dev/uinput not writable. Options:
      a) udev rule (root):  echo 'KERNEL==\"uinput\", MODE=\"0666\"' | sudo tee /etc/udev/rules.d/99-uinput.rules
         then reload: sudo udevadm control --reload && sudo udevadm trigger
         (plus 'sudo modprobe uinput' / kmod config if the module is absent)
      b) ACL (until next boot): sudo setfacl -m u:$USER:rw /dev/uinput"

"$VENV/bin/python" - <<'EOF' && ok "python3-gi + Atspi (UI automation)" || bad "python3-gi/gir1.2-atspi missing (UI automation unavailable)"
import gi; gi.require_version("Atspi","2.0")
from gi.repository import Atspi
EOF

"$VENV/bin/python" - <<'EOF' && ok "python3-xlib (X11 backend)" || bad "python3-xlib missing (only needed on X11 sessions)"
import Xlib
EOF

command -v spectacle >/dev/null && ok "spectacle (screenshot fallback)" || bad "spectacle not found (no screenshot fallback if ScreenShot2 auth fails)"
command -v tesseract >/dev/null && ok "tesseract (optional OCR)" || echo "  [opt]  tesseract not installed (screenshot ocr:true unavailable)"

echo
echo "--> smoke test (will take a workspace screenshot; expect a consent popup)"
echo "    run manually with:  DESKTOPMCP_CONSENT_MODE=auto .venv/bin/desktop-mcp-runner test_smoke.py"
