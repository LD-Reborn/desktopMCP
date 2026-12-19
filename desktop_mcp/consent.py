"""Consent: scopes, grants, store, and the decision flow.

Scopes are per monitor ("output" name, e.g. DP-2 / HDMI-A-1), plus ALL:

    view:<output>       look at that monitor: screenshots of screen/area/
                        windows on it, reading app accessibility trees
    control:<output>    everything view:<output> allows *plus* mouse,
                        keyboard and window management on that monitor
    view:ALL            look at every monitor
    control:ALL         control everything everywhere
    lists:windows       enumerate windows (free once anything is granted)
    consent:policy      changing the consent policy itself (always asks)

Hierarchy: control:ALL > control:<output> > view:<output>; an action that
touches more than one monitor asks for :ALL. Injection cannot physically be
confined to one screen, so a control:<output> grant implies global keyboard
and mouse delivery - the monitor names the *target* the user approved.

If no unexpired grant covers the scope, a consent dialog is shown describing
target + action + caller reason, offering lifetimes ("once", minutes, ...).
Choices are remembered in a JSON store until they expire.

Providers
---------
The dialog itself is behind ConsentProvider so the interactiveSudo
(Matrix-based, password-approved) integration listed in TODO.md can be added
without touching the decision flow.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from dataclasses import dataclass, field
from pathlib import Path

from .config import Settings, option_label

log = logging.getLogger("desktop-mcp.consent")


class ConsentDenied(Exception):
    """Raised when the user (or policy) denied control."""


def scope_label(scope: str) -> str:
    """Human-readable description of a scope for dialogs and status output."""
    kind, _, target = scope.partition(":")
    where = "all monitors" if target in ("", "ALL") else target
    if kind == "view":
        return f"view {where} (screenshots and UI reads only)"
    if kind == "control":
        return f"control {where} (view + mouse + keyboard + windows)"
    if kind == "lists":
        return "list open windows"
    if kind == "consent":
        return "change the consent policy"
    return scope


@dataclass
class ConsentRequest:
    scope: str          # e.g. "control:DP-2" or "view:ALL"
    action: str         # human readable, e.g. "capture a screenshot of a window"
    reason: str         # why the MCP caller wants this
    details: list[str] = field(default_factory=list)  # display lines about the target
    requested_minutes: int | None = None   # lifetime the caller hopes for (0 = once)
    default_minutes: int | None = None     # override the server default for this dialog
    options: list[int] | None = None       # override offered lifetimes
    always_ask: bool = False               # ignore cached grants (e.g. policy changes)


@dataclass
class Grant:
    scope: str
    granted_at: float
    expires: float | None      # None = unlimited ("always")
    label: str
    one_shot: bool = False

    def valid(self) -> bool:
        return self.one_shot or self.expires is None or self.expires > time.time()

    def to_dict(self) -> dict:
        return {"scope": self.scope, "label": self.label,
                "granted_at": self.granted_at, "expires": self.expires,
                "remaining_s": None if self.expires is None else max(0, round(self.expires - time.time()))}


class ConsentStore:
    def __init__(self, path: Path):
        self.path = path
        self._grants: dict[str, dict] = {}
        self.load()

    def load(self) -> None:
        try:
            self._grants = json.loads(self.path.read_text()).get("grants", {})
        except (FileNotFoundError, json.JSONDecodeError):
            self._grants = {}

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"grants": self._grants}, indent=2))
        os.replace(tmp, self.path)

    def prune(self) -> None:
        now = time.time()
        for scope, g in list(self._grants.items()):
            exp = g.get("expires")
            if exp is not None and exp <= now:
                del self._grants[scope]

    def get(self, scope: str) -> Grant | None:
        g = self._grants.get(scope)
        if not g:
            return None
        grant = Grant(scope=scope, granted_at=g["granted_at"], expires=g.get("expires"),
                      label=g.get("label", ""))
        if not grant.valid():
            self._grants.pop(scope, None)
            return None
        return grant

    def first_with_prefix(self, prefixes: tuple[str, ...]) -> Grant | None:
        """First valid grant whose scope starts with any of the given prefixes."""
        for scope in sorted(self._grants, reverse=True):
            if scope.startswith(prefixes):
                g = self.get(scope)
                if g:
                    return g
        return None

    def put(self, grant: Grant) -> None:
        self._grants[grant.scope] = {"granted_at": grant.granted_at,
                                     "expires": grant.expires, "label": grant.label}
        self.save()

    def remove(self, scope: str | None) -> list[str]:
        if scope is None:
            removed = list(self._grants.keys())
            self._grants = {}
        else:
            removed = [s for s in self._grants if s == scope or s.startswith(scope + ":")]
            for s in removed:
                del self._grants[s]
        if removed:
            self.save()
        return removed

    def all(self) -> list[dict]:
        self.prune()
        return [Grant(scope=s, granted_at=g["granted_at"], expires=g.get("expires"),
                      label=g.get("label", "")).to_dict() for s, g in sorted(self._grants.items())]


class ConsentManager:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.store = ConsentStore(settings.store_dir / "consents.json")
        self._provider = None
        self._ask_lock = asyncio.Lock()

    # ---------------- provider ----------------

    def get_provider(self):
        if self._provider is None:
            from . import dialogs
            self._provider = dialogs.create_provider(self.settings.provider)
        return self._provider

    # ---------------- decision flow ----------------

    def _covering(self, scope: str) -> Grant | None:
        """Grant for the exact scope or for an umbrella scope that covers it.

        Hierarchy:  control:ALL  >  control:<output>  >  view:<output>
        A control grant on one monitor also implies global keyboard/mouse
        delivery (injection cannot be confined to one screen anyway) and
        covers screenshots, window operations and accessibility automation
        targeting that monitor. Listing windows (lists:windows) is free as
        soon as any view/control grant exists. consent:policy is never
        implied.
        """
        g = self.store.get(scope)
        if g:
            return g
        kind, _, target = scope.partition(":")
        if kind == "lists":
            return self.store.first_with_prefix(("view:", "control:"))
        if kind == "consent":
            return None  # policy changes always ask
        ups: list[str] = []
        if kind == "view" and target != "ALL":
            ups += [f"control:{target}", "view:ALL"]
        if scope != "control:ALL":
            ups.append("control:ALL")
        for up in ups:
            g = self.store.get(up)
            if g:
                return g
        return None

    def check(self, scope: str) -> Grant | None:
        return self._covering(scope)

    def active(self) -> list[dict]:
        out = self.store.all()
        for g in out:
            g["access"] = scope_label(g["scope"])
        return out

    def revoke(self, scope: str | None = None) -> list[str]:
        return self.store.remove(scope)

    async def require(self, req: ConsentRequest) -> Grant:
        """Return a Grant or raise ConsentDenied."""
        s = self.settings
        if s.mode == "off":
            return Grant(scope=req.scope, granted_at=time.time(), expires=None,
                         label="consent disabled", one_shot=True)
        if s.mode == "auto":
            minutes = req.requested_minutes if req.requested_minutes is not None else s.default_minutes
            log.warning("consent mode=auto: silently granting %r for %s",
                        req.scope, option_label(minutes))
            return self._record(req, minutes)

        if not req.always_ask:
            grant = self._covering(req.scope)
            if grant:
                return grant

        provider = self.get_provider()
        async with self._ask_lock:  # one dialog at a time
            # re-check: an earlier dialog may have covered this scope meanwhile
            if not req.always_ask:
                grant = self._covering(req.scope)
                if grant:
                    return grant
            decision = await provider.ask(req, s)
        if decision is None:
            raise ConsentDenied(f"user denied control ({req.scope})")
        return self._record(req, decision)

    def _record(self, req: ConsentRequest, minutes: int) -> Grant:
        now = time.time()
        if minutes == 0:  # once
            return Grant(scope=req.scope, granted_at=now, expires=None,
                         label="once", one_shot=True)
        grant = Grant(scope=req.scope, granted_at=now,
                      expires=self.settings.expiry_for(minutes),
                      label=option_label(minutes))
        self.store.put(grant)
        return grant
