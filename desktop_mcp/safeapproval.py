"""SafeApproval integration (vendored client, stdlib only).

desktop-mcp never sees secret VALUES through chat: another MCP server
(e.g. a Bitwarden MCP) stores a value in the SafeApproval daemon's
memory-only vault and passes only an opaque handle ("sec-…") to a
desktop-mcp tool. We fetch the value directly from the daemon over its
Unix socket and inject it — the value never appears in a tool result,
a log line or the consent dialog.

Socket path: $SAFEAPPROVAL_SOCKET (legacy $SUDOMCP_SOCKET) else
/run/safeapproval/agent.sock. The daemon optionally runs a full approval
round per fetch (require_approval) — this call then blocks until the
human decides, so run it in a worker thread.

Canonical copy: SafeApproval repo, safeapproval_client.py — keep in sync.
"""

from __future__ import annotations

import json
import os
import socket

DEFAULT_SOCKET_PATH = "/run/safeapproval/agent.sock"


class SafeApprovalError(RuntimeError):
    """The daemon is unreachable, refused, or has no such entry."""


def socket_path() -> str:
    return (os.environ.get("SAFEAPPROVAL_SOCKET", "").strip()
            or os.environ.get("SUDOMCP_SOCKET", "").strip()
            or DEFAULT_SOCKET_PATH)


def _call(msg: dict) -> dict:
    path = socket_path()
    try:
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.connect(path)
    except OSError as exc:
        raise SafeApprovalError(
            f"cannot reach the SafeApproval daemon at {path}: {exc}") from exc
    try:
        f = s.makefile("rw", encoding="utf-8")
        f.write(json.dumps(msg) + "\n")
        f.flush()
        while True:
            line = f.readline()
            if not line:
                raise SafeApprovalError("SafeApproval daemon closed the "
                                        "connection")
            try:
                obj = json.loads(line)
            except Exception:
                continue
            if "event" in obj:
                continue  # pending/reminding progress — we just wait
            return obj.get("result") or {"ok": False, "status": "error",
                                         "detail": "malformed reply"}
    finally:
        s.close()


def fetch_secret(handle: str, reason: str = "") -> tuple[str, str]:
    """Fetch one vault value by handle. Returns (value, label).

    Blocking: an entry that requires approval waits for the human (up to
    the approval TTL) — call via asyncio.to_thread. NEVER return the value
    to the MCP client; the label is the only printable part.
    """
    res = _call({"op": "secret_fetch", "handle": str(handle or ""),
                 "reason": str(reason or "")[:500]})
    if not res.get("ok"):
        status = str(res.get("status") or "error")
        detail = str(res.get("detail") or "")
        raise SafeApprovalError(f"{status}: {detail}"[:300])
    value = res.get("value")
    if not isinstance(value, str):
        raise SafeApprovalError("daemon returned no value")
    return value, str(res.get("label") or "secret")
