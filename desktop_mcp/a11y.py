"""UI automation via AT-SPI2 (accessibility bus; works on KDE/Qt/GTK/Electron).

Elements are addressed by a *path*: the application name plus the child-index
chain from the app root, e.g. app="Firefox", path="0/2/5". Paths are
re-resolved on every call; a stale path fails with a hint to re-dump the tree.

Atspi calls are synchronous and run in a worker thread so the MCP event loop
stays responsive.
"""

from __future__ import annotations

import asyncio
import logging
import re

log = logging.getLogger("desktop-mcp.a11y")

_ImportError: Exception | None = None
try:
    import gi
    gi.require_version("Atspi", "2.0")
    from gi.repository import Atspi
except Exception as e:  # pragma: no cover
    Atspi = None
    _ImportError = e

_MAX_NAME = 140
_MAX_TEXT = 200
_STATES = ["focused", "selected", "checked", "pressed", "showing", "visible",
           "enabled", "expandable", "expanded", "editable", "busy"]


class A11yError(RuntimeError):
    pass


def _ensure() -> None:
    if Atspi is None:
        raise A11yError(
            f"AT-SPI not available ({_ImportError}). Install python3-gi and "
            "gir1.2-atspi (Atspi-2.0 typelib). Target apps may also need "
            "QT_ACCESSIBILITY=1 / QT_LINUX_ACCESSIBILITY_ALWAYS_ON=1 or GTK a11y enabled.")
    Atspi.init()


# ---------------- node introspection helpers (sync) ----------------

def _name(acc) -> str:
    try:
        return (acc.get_name() or "")[:_MAX_NAME]
    except Exception:
        return ""


def _role(acc) -> str:
    try:
        return acc.get_role_name() or "?"
    except Exception:
        return "?"


def _text_of(acc) -> str:
    try:
        n = Atspi.Text.get_character_count(acc)
        if not n:
            return ""
        return (Atspi.Text.get_text(acc, 0, min(int(n), _MAX_TEXT)) or "")
    except Exception:
        return ""


def _states(acc) -> list[str]:
    out = []
    try:
        s = acc.get_state_set()
        for st in _STATES:
            val = getattr(Atspi.StateType, st.upper(), None)
            if val is not None and s.contains(val):
                out.append(st)
    except Exception:
        pass
    return out


def _actions(acc) -> list[str]:
    out = []
    try:
        n = int(Atspi.Action.get_n_actions(acc))
        for i in range(min(n, 8)):
            try:
                out.append(Atspi.Action.get_action_name(acc, i) or str(i))
            except Exception:
                out.append(str(i))
    except Exception:
        pass
    return out


def _extents(acc) -> list[int] | None:
    try:
        e = Atspi.Component.get_extents(acc, Atspi.CoordType.SCREEN)
        return [int(e.x), int(e.y), int(e.width), int(e.height)]
    except Exception:
        return None


def _n_children(acc) -> int:
    try:
        return int(acc.get_child_count())
    except Exception:
        return 0


def _child(acc, i: int):
    try:
        return acc.get_child_at_index(i)
    except Exception:
        return None


# ---------------- facade ----------------

class A11y:
    def __init__(self) -> None:
        _ensure()

    # ---- sync core ----

    def _apps(self):
        desktop = Atspi.get_desktop(0)
        return [desktop.get_child_at_index(i) for i in range(desktop.get_child_count())]

    def _sync_list_apps(self) -> list[dict]:
        out = []
        for app in self._apps():
            if app is None:
                continue
            try:
                name = app.get_name()
            except Exception:
                continue
            if not name:
                continue
            out.append({"name": name, "windows": _n_children(app)})
        return out

    def _resolve(self, app_name: str, path: str | None):
        hits = [a for a in self._apps() if (a.get_name() or "").lower() == app_name.lower()
                if a is not None]
        if not hits:
            partial = [a for a in self._apps()
                       if a is not None and app_name.lower() in (a.get_name() or "").lower()]
            if len(partial) == 1:
                hits = partial
            elif len(partial) > 1:
                raise A11yError(f"app name {app_name!r} matches {[(a.get_name(),) for a in partial][:6]}")
        if not hits:
            raise A11yError(f"no accessible app {app_name!r} (see a11y_list_apps)")
        node = hits[0]
        if path:
            for part in re.split(r"[/|]", path):
                if part == "":
                    continue
                try:
                    idx = int(part)
                except ValueError:
                    raise A11yError(f"bad path segment {part!r} (expected child index)") from None
                node = _child(node, idx)
                if node is None:
                    raise A11yError(f"path {app_name}:{path} is stale/invalid – re-run a11y_tree")
        return node

    def _sync_tree(self, app_name: str, path: str | None, depth: int,
                   max_nodes: int, include_offscreen: bool) -> list[dict]:
        root = self._resolve(app_name, path)
        out: list[dict] = []

        def walk(node, cur_path: str, d: int):
            if node is None or len(out) >= max_nodes:
                return
            ext = _extents(node)
            states = _states(node)
            if (not include_offscreen and d > 0 and ext is not None
                    and "showing" not in states and "visible" not in states):
                return
            item = {"path": cur_path, "role": _role(node), "name": _name(node)}
            t = _text_of(node)
            if t and t != item["name"]:
                item["text"] = t
            if states:
                item["states"] = states
            acts = _actions(node)
            if acts:
                item["actions"] = acts
            if ext:
                item["extents"] = ext
            out.append(item)
            n = _n_children(node)
            if d >= depth:
                if n:
                    item["children"] = n
                return
            for i in range(n):
                walk(_child(node, i), f"{cur_path}/{i}" if cur_path else str(i), d + 1)

        walk(root, path or "", 0)
        return out

    def _sync_find(self, app_name: str, name: str | None, role: str | None,
                   text: str | None, limit: int, max_depth: int) -> list[dict]:
        root = self._resolve(app_name, None)
        found: list[dict] = []

        def walk(node, cur_path: str, d: int):
            if node is None or len(found) >= limit or d > max_depth:
                return
            ok = True
            if name is not None and name.lower() not in _name(node).lower():
                ok = False
            if ok and role is not None and role.lower() not in _role(node).lower():
                ok = False
            if ok and text is not None and text.lower() not in _text_of(node).lower():
                ok = False
            if ok and cur_path != "":
                item = {"path": cur_path, "role": _role(node), "name": _name(node)}
                acts = _actions(node)
                if acts:
                    item["actions"] = acts
                ext = _extents(node)
                if ext:
                    item["extents"] = ext
                found.append(item)
            for i in range(_n_children(node)):
                walk(_child(node, i), f"{cur_path}/{i}" if cur_path else str(i), d + 1)

        walk(root, "", 0)
        return found

    def _sync_action(self, app_name: str, path: str, action: str | None) -> str:
        node = self._resolve(app_name, path)
        try:
            n = int(Atspi.Action.get_n_actions(node))
        except Exception:
            n = 0
        if n == 0:
            raise A11yError("element has no AT-SPI actions – use a11y_click for a "
                            "pointer click on its screen extents instead")
        idx = 0
        if action is not None:
            names = [Atspi.Action.get_action_name(node, i) or str(i) for i in range(n)]
            low = action.lower()
            matches = [i for i, nm in enumerate(names) if nm.lower() == low] \
                or [i for i, nm in enumerate(names) if low in nm.lower()]
            if not matches:
                raise A11yError(f"element offers actions {names}, not {action!r}")
            idx = matches[0]
        if not Atspi.Action.do_action(node, idx):
            raise A11yError(f"do_action({idx}) reported failure")
        return f"performed action {idx} ({Atspi.Action.get_action_name(node, idx)})"

    def _sync_click_extents(self, app_name: str, path: str) -> tuple[int, int]:
        node = self._resolve(app_name, path)
        ext = _extents(node)
        if not ext or ext[2] <= 0 or ext[3] <= 0:
            raise A11yError("element has no usable on-screen extents")
        return ext[0] + ext[2] // 2, ext[1] + ext[3] // 2

    def _sync_set_text(self, app_name: str, path: str, text: str) -> str:
        node = self._resolve(app_name, path)
        try:
            Atspi.EditableText.set_text_contents(node, text)
            return "text replaced"
        except Exception:
            pass
        try:
            pos = int(Atspi.Text.get_caret_offset(node))
            Atspi.EditableText.insert_text(node, pos, text, len(text))
            return "text inserted at caret"
        except Exception as e:
            raise A11yError(f"element is not editable via AT-SPI ({e})") from None

    def _sync_grab_focus(self, app_name: str, path: str) -> str:
        node = self._resolve(app_name, path)
        Atspi.Component.grab_focus(node)
        return "focus requested"

    # ---- async wrappers ----

    def _run(self, fn, *args):
        return asyncio.to_thread(fn, *args)

    def list_apps(self):
        return self._run(self._sync_list_apps)

    def tree(self, app_name, path, depth=6, max_nodes=800, include_offscreen=False):
        return self._run(self._sync_tree, app_name, path, depth, max_nodes, include_offscreen)

    def find(self, app_name, name=None, role=None, text=None, limit=30, max_depth=40):
        return self._run(self._sync_find, app_name, name, role, text, limit, max_depth)

    def action(self, app_name, path, action=None):
        return self._run(self._sync_action, app_name, path, action)

    def click_extents(self, app_name, path):
        return self._run(self._sync_click_extents, app_name, path)

    def set_text(self, app_name, path, text):
        return self._run(self._sync_set_text, app_name, path, text)

    def grab_focus(self, app_name, path):
        return self._run(self._sync_grab_focus, app_name, path)

    async def describe(self) -> dict:
        try:
            apps = await self.list_apps()
            return {"available": True, "apps": len(apps)}
        except Exception as e:
            return {"available": False, "error": str(e)}
