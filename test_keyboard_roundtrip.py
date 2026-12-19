"""Live round-trip keyboard test: injects a probe string via uinput into a fresh
Kate document and reads it back over AT-SPI (requires a running KDE session).
"""
import asyncio
import os
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import gi
gi.require_version("Atspi", "2.0")
from gi.repository import Atspi

from desktop_mcp.backend import get_backend
from desktop_mcp import keymap

PROBE = ('QWERTZ qwertz YXCV yxcv 1234567890 !"§$%&/()= ß? äöüÄÖÜ '
         '+*# ,.-;:_ <>= ')


def find_kate_doc(title_part):
    desktop = Atspi.get_desktop(0)
    for i in range(desktop.get_child_count()):
        app = desktop.get_child_at_index(i)
        try:
            if not app or app.get_name() != "kate":
                continue
        except Exception:
            continue
        stack = [app]
        while stack:
            el = stack.pop()
            try:
                for j in range(el.get_child_count()):
                    stack.append(el.get_child_at_index(j))
                role = el.get_role_name()
                if role in ("editable text", "text") and title_part in (
                        el.get_window_title() if hasattr(el, "get_window_title") else ""):
                    pass
                if role in ("editable text", "paragraph", "section"):
                    top = el
                    while top.get_parent():
                        top = top.get_parent()
                        if top.get_role_name() == "frame":
                            break
                    try:
                        if title_part in top.get_name():
                            return el
                    except Exception:
                        pass
            except Exception:
                continue
    return None


def find_edit_in_title(title_part):
    desktop = Atspi.get_desktop(0)
    for i in range(desktop.get_child_count()):
        app = desktop.get_child_at_index(i)
        try:
            if not app or app.get_name() != "kate":
                continue
        except Exception:
            continue
        stack = [app]
        best = None
        while stack:
            el = stack.pop()
            try:
                if el.get_role_name() in ("editable text", "paragraph", "text", "section"):
                    frame = el.get_index_in_parent()
                    anc = el
                    while anc.get_parent():
                        anc = anc.get_parent()
                        if anc.get_role_name() == "frame" and title_part in anc.get_name():
                            best = el
                            break
                for j in range(el.get_child_count()):
                    stack.append(el.get_child_at_index(j))
            except Exception:
                continue
        if best:
            return best
    return None


async def main():
    print("layout detected:", keymap.apply_layout())
    tmp = "/tmp/dmcp-keyboard-probe.txt"
    open(tmp, "w").close()
    subprocess.Popen(["kate", "--new", tmp], stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL)
    b = get_backend()
    win = None
    for _ in range(30):
        await asyncio.sleep(0.5)
        wins = await b.windows()
        hit = [w for w in wins if w.wm_class == "org.kde.kate"
               and "dmcp-keyboard-probe" in (w.title or "")]
        if hit:
            win = hit[0]
            break
    if not win:
        print("FAIL: kate window with probe file not found")
        return
    await b.activate(win.id)
    await asyncio.sleep(0.8)
    edit = find_edit_in_title("dmcp-keyboard-probe")
    if edit is None:
        print("FAIL: editor element not found via AT-SPI")
        return
    try:
        edit.grab_focus()
    except Exception as e:
        print("grab_focus failed (typing goes to window focus anyway):", e)
    await asyncio.sleep(0.3)
    await b.input_type_text(PROBE, char_delay=0.02)
    await asyncio.sleep(0.8)
    got = Atspi.Text.get_text(edit, 0, -1)
    ok = got.strip() == PROBE.strip()
    print("EQUALS" if ok else "MISMATCH")
    print("--- injected:", repr(PROBE))
    print("--- arrived :", repr(got))
    if not ok:
        import difflib
        for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(
                None, PROBE, got).get_opcodes():
            if tag != "equal":
                print(f"  {tag}: exp {PROBE[i1:i2]!r} @ {i1} -> got {got[j1:j2]!r} @ {j1}")
    # cleanup: select-all, delete, close (empty doc closes without prompt)
    await b.input_press("ctrl+a")
    await asyncio.sleep(0.2)
    await b.input_press("delete")
    await asyncio.sleep(0.2)
    await b.script({"op": "close", "window": win.id})
    import os
    os.unlink(tmp)
    print("cleanup done")

asyncio.run(main())
