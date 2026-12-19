"""Consent dialog providers (kdialog / zenity / [TODO sudo via Matrix]).

A provider maps a ConsentRequest to:
    int minutes  -> approved lifetime (0 = once, -1 = always)
    None         -> denied (cancel, timeout, or unavailable)
"""

from __future__ import annotations

import asyncio
import logging
import shutil
from .config import Settings, option_label
from .consent import ConsentRequest, scope_label

log = logging.getLogger("desktop-mcp.dialogs")

DENY = None


def build_text(req: ConsentRequest) -> str:
    """Plain text; shown in kdialog menu header and zenity question."""
    lines = [
        "desktopMCP asks for permission.",
        "",
        f"Action:   {req.action}",
        f"Access:   {scope_label(req.scope)}",
    ]
    for d in req.details:
        lines.append(f"          {d}")
    lines += ["", "Reason given by the MCP caller:", f"  {req.reason or '(none given)'}",
              "", "How long should this permission apply?"]
    return "\n".join(lines)


class ConsentProvider:
    name = "base"

    async def ask(self, req: ConsentRequest, settings: Settings) -> int | None:
        raise NotImplementedError


class NoProvider(ConsentProvider):
    name = "none"

    def __init__(self, why: str):
        self.why = why

    async def ask(self, req: ConsentRequest, settings: Settings) -> int | None:
        log.error("no consent provider available: %s", self.why)
        return DENY


class KdialogProvider(ConsentProvider):
    name = "kdialog"

    async def ask(self, req: ConsentRequest, settings: Settings) -> int | None:
        binary = shutil.which("kdialog")
        if not binary:
            return DENY
        default, options = _resolve_options(req, settings)

        args = [binary, "--title", "Desktop MCP - permission request",
                "--icon", "changes-prevent",
                "--menu", build_text(req)]
        # NOTE: KF6 kdialog has no --timeout; enforce it ourselves below.
        for m in options:
            args += [str(m), option_label(m, default)]

        proc = await asyncio.create_subprocess_exec(
            *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
        try:
            out, _ = await asyncio.wait_for(proc.communicate(), settings.dialog_timeout)
        except asyncio.TimeoutError:
            proc.kill()
            log.info("consent dialog timed out -> deny")
            return DENY
        if proc.returncode != 0:
            return DENY
        choice = out.decode(errors="replace").strip()
        try:
            return int(choice)
        except ValueError:
            return DENY


def _resolve_options(req, settings) -> tuple[int, list[int]]:
    """(preselect, options). The dialog preselects what the caller requested,
    if anything; the '(default)' label always marks the effective default."""
    default = settings.normalized_default(req.default_minutes)
    options = settings.effective_options(req.default_minutes)
    if req.options:
        options = list(req.options)
        if default not in options:
            default = options[0]
    preselect = default
    if req.requested_minutes is not None:
        preselect = req.requested_minutes
        if preselect not in options:
            options.append(preselect)
    # kdialog preselects the first row -> put the preselection first
    options.sort(key=lambda m: (m != preselect, m))
    return default, options


class ZenityProvider(ConsentProvider):
    name = "zenity"

    async def ask(self, req: ConsentRequest, settings: Settings) -> int | None:
        binary = shutil.which("zenity")
        if not binary:
            return DENY
        default, options = _resolve_options(req, settings)
        args = [binary, "--question", "--title", "Desktop MCP - permission request",
                "--text", build_text(req), "--timeout", str(settings.dialog_timeout),
                "--default-cancel"]
        labels: dict[str, int] = {}
        for m in options:
            label = option_label(m, default)
            labels[label] = m
            args += [f"--extra-button={label}"]
        proc = await asyncio.create_subprocess_exec(
            *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
        try:
            out, _ = await asyncio.wait_for(proc.communicate(), settings.dialog_timeout + 10)
        except asyncio.TimeoutError:
            proc.kill()
            return DENY
        # exit 0 only when an option button was pressed; Cancel/timeout => != 0
        if proc.returncode != 0:
            return DENY
        return labels.get(out.decode(errors="replace").strip(), DENY)


class SudoProvider(ConsentProvider):
    """Planned: route consent requests through interactiveSudo (Matrix approval).

    See TODO.md – not implemented yet.
    """

    name = "sudo"

    async def ask(self, req: ConsentRequest, settings: Settings) -> int | None:
        raise NotImplementedError(
            "the 'sudo' consent provider (interactiveSudo/Matrix approval) is not "
            "implemented yet – see TODO.md in the desktopMCP project")


def create_provider(kind: str) -> ConsentProvider:
    if kind == "kdialog":
        return KdialogProvider()
    if kind == "zenity":
        return ZenityProvider()
    if kind == "sudo":
        return SudoProvider()
    if kind == "auto":
        if shutil.which("kdialog"):
            return KdialogProvider()
        if shutil.which("zenity"):
            return ZenityProvider()
        return NoProvider("neither kdialog nor zenity found in PATH")
    return NoProvider(f"unknown provider {kind!r}")
