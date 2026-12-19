#!/usr/bin/env python3
"""Unit test for the per-monitor consent hierarchy (no session needed).

Run:  .venv/bin/python test_consent_scopes.py
"""
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from desktop_mcp.config import Settings
from desktop_mcp.consent import ConsentManager, Grant, scope_label


def mgr_with(**grants: float) -> ConsentManager:
    """grants: scope -> ttl seconds (None = unlimited); fresh store per call."""
    m = ConsentManager(Settings(store_dir=Path(tempfile.mkdtemp())))
    now = time.time()
    for scope, ttl in grants.items():
        m.store.put(Grant(scope=scope, granted_at=now,
                          expires=None if ttl is None else now + ttl,
                          label="test"))
    return m


def check(m, scope, expected):
    got = bool(m.check(scope))
    assert got == expected, f"{scope}: expected covered={expected}, got {got}"


def main():
    # empty store: nothing is covered
    m = mgr_with()
    for s in ("view:DP-2", "control:DP-2", "view:ALL", "control:ALL",
              "lists:windows", "consent:policy"):
        check(m, s, False)

    # control on ONE monitor
    m = mgr_with(**{"control:DP-2": 300})
    check(m, "control:DP-2", True)     # exact
    check(m, "view:DP-2", True)        # control implies view
    check(m, "lists:windows", True)    # any grant frees listing
    check(m, "view:HDMI-A-1", False)   # other monitor untouched
    check(m, "control:HDMI-A-1", False)
    check(m, "view:ALL", False)        # ALL needs an ALL-ish grant
    check(m, "consent:policy", False)  # policy never implied

    # expired grant covers nothing
    m = mgr_with(**{"control:DP-2": -5})
    check(m, "control:DP-2", False)
    check(m, "view:DP-2", False)
    check(m, "lists:windows", False)

    # control:ALL covers everything but the policy
    m = mgr_with(**{"control:ALL": None})
    for s in ("view:DP-2", "control:DP-2", "view:HDMI-A-1", "control:HDMI-A-1",
              "view:ALL", "lists:windows"):
        check(m, s, True)
    check(m, "consent:policy", False)

    # view-only grants
    m = mgr_with(**{"view:DP-2": 300})
    check(m, "view:DP-2", True)
    check(m, "lists:windows", True)
    check(m, "control:DP-2", False)    # view never implies control
    check(m, "view:ALL", False)

    m = mgr_with(**{"view:ALL": 300})
    check(m, "view:DP-2", True)        # ALL view covers per-monitor view
    check(m, "view:ALL", True)
    check(m, "control:DP-2", False)

    assert scope_label("view:DP-2").startswith("view DP-2")
    assert "mouse" in scope_label("control:DP-2")
    assert "all monitors" in scope_label("control:ALL")

    print("CONSENT SCOPES OK")


main()
