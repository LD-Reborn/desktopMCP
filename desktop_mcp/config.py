"""Configuration: environment defaults + a runtime-editable policy overlay.

Environment variables
---------------------
DESKTOPMCP_CONSENT_MODE       on | off | auto            (default: on)
                              on   = ask the user via consent dialog
                              auto = grant silently with the default duration
                                     (headless/testing only)
                              off  = no consent checks at all (dangerous)
DESKTOPMCP_DEFAULT_MINUTES    default grant lifetime, 0 = "once" (default: 10)
DESKTOPMCP_CONSENT_OPTIONS    comma list of lifetimes offered in the dialog,
                              minutes; token "once" means one-shot,
                              "always" means until revoked
                              (default: once,5,10,30,60,1440)
DESKTOPMCP_CONSENT_TIMEOUT    seconds a consent dialog waits before denying
                              (default: 120)
DESKTOPMCP_PROVIDER           consent provider: auto | kdialog | zenity | sudo
                              ("sudo" is a planned integration, see TODO.md)
DESKTOPMCP_CONSENT_LISTS      standard | strict (default: standard)
                              strict = read-only enumeration tools also need
                              consent
DESKTOPMCP_STORE              state dir (default: $XDG_STATE_HOME/desktop-mcp)
DESKTOPMCP_LOG                log file (default: <store>/server.log)

A JSON policy file in the store dir (written by the set_consent_policy tool)
overrides the environment until it is removed.
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass, field
from pathlib import Path

VALID_MODES = ("on", "auto", "off")


def _parse_options(raw: str) -> list[int]:
    """Parse 'once,5,10,always' -> [0, 5, 10, -1] (0=once, -1=always)."""
    out: list[int] = []
    for tok in raw.split(","):
        tok = tok.strip().lower()
        if not tok:
            continue
        if tok in ("once", "1x"):
            out.append(0)
        elif tok in ("always", "∞", "inf"):
            out.append(-1)
        elif tok.endswith("h") and tok[:-1].isdigit():
            out.append(int(tok[:-1]) * 60)
        elif tok.endswith("d") and tok[:-1].isdigit():
            out.append(int(tok[:-1]) * 1440)
        elif tok.isdigit():
            out.append(int(tok))
        else:
            raise ValueError(f"bad consent option token: {tok!r}")
    if not out:
        raise ValueError("empty consent options")
    return out


def option_label(minutes: int, default: int | None = None) -> str:
    """Human label for a lifetime option, optionally marked as default."""
    if minutes == 0:
        label = "once"
    elif minutes == -1:
        label = "always (until revoked)"
    elif minutes % 1440 == 0:
        label = f"{minutes // 1440} day(s)"
    elif minutes % 60 == 0:
        label = f"{minutes // 60} hour(s)"
    else:
        label = f"{minutes} minutes"
    if default is not None and minutes == default:
        label += " (default)"
    return label


@dataclass
class Settings:
    mode: str = "on"
    default_minutes: int = 10
    options: list[int] = field(default_factory=lambda: [0, 5, 10, 30, 60, 1440])
    dialog_timeout: int = 120
    provider: str = "auto"
    list_consent: str = "standard"  # standard | strict
    store_dir: Path = field(default_factory=Path)
    log_path: Path | None = None

    # ---------------- construction ----------------

    @classmethod
    def from_env(cls) -> "Settings":
        store = Path(
            os.environ.get("DESKTOPMCP_STORE")
            or (Path(os.environ.get("XDG_STATE_HOME", "~/.local/state")).expanduser() / "desktop-mcp")
        )
        s = cls(
            mode=os.environ.get("DESKTOPMCP_CONSENT_MODE", "on").strip().lower(),
            default_minutes=int(os.environ.get("DESKTOPMCP_DEFAULT_MINUTES", "10")),
            options=_parse_options(os.environ.get("DESKTOPMCP_CONSENT_OPTIONS", "once,5,10,30,60,1440")),
            dialog_timeout=int(os.environ.get("DESKTOPMCP_CONSENT_TIMEOUT", "120")),
            provider=os.environ.get("DESKTOPMCP_PROVIDER", "auto").strip().lower(),
            list_consent=os.environ.get("DESKTOPMCP_CONSENT_LISTS", "standard").strip().lower(),
            store_dir=store,
        )
        s.log_path = Path(os.environ.get("DESKTOPMCP_LOG", store / "server.log"))
        s._apply_policy_file()
        if s.mode not in VALID_MODES:
            raise ValueError(f"DESKTOPMCP_CONSENT_MODE must be one of {VALID_MODES}")
        return s

    @property
    def policy_path(self) -> Path:
        return self.store_dir / "policy.json"

    def _apply_policy_file(self) -> None:
        try:
            pol = json.loads(self.policy_path.read_text())
        except (FileNotFoundError, json.JSONDecodeError):
            return
        for key in ("mode", "default_minutes", "provider", "list_consent", "dialog_timeout"):
            if key in pol and pol[key] is not None:
                setattr(self, key, pol[key])
        if pol.get("options"):
            self.options = list(pol["options"])

    def save_policy(self) -> None:
        self.store_dir.mkdir(parents=True, exist_ok=True)
        pol = {
            "mode": self.mode,
            "default_minutes": self.default_minutes,
            "options": self.options,
            "provider": self.provider,
            "list_consent": self.list_consent,
            "dialog_timeout": self.dialog_timeout,
            "saved_at": time.time(),
        }
        tmp = self.policy_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(pol, indent=2))
        tmp.replace(self.policy_path)

    # ---------------- helpers ----------------

    def effective_options(self, requested_default: int | None) -> list[int]:
        """Option list with the default guaranteed to be present."""
        opts = list(self.options)
        if requested_default is not None and requested_default not in opts:
            opts.append(requested_default)
            opts.sort(key=lambda m: (m <= 0, m))
        return opts

    def normalized_default(self, requested: int | None) -> int:
        """Pick the default lifetime, preferring explicitly requested values."""
        d = requested if requested is not None else self.default_minutes
        if d not in self.options:
            # snap to the offered option with the closest value
            d = min(self.options, key=lambda o: abs(o if o >= 0 else 10**9))
        return d

    def expiry_for(self, minutes: int) -> float | None:
        """Absolute expiry timestamp; None = unlimited. 'once' is handled
        by the caller (not stored at all)."""
        if minutes == -1:
            return None
        return time.time() + minutes * 60
