// desktopMCP companion extension: exports a local D-Bus API on
// org.gnome.Shell /org/gnome/Shell/DesktopMCP so the desktopMCP server can
// enumerate and manage windows and capture the screen on GNOME 45+ (where
// the private Screenshot API is locked and Eval was removed).
//
// Single entry point to keep the surface tiny:
//   Call(s method, s json-params) -> (s json-result, ay binary)

import Gio from 'gi://Gio';
import GLib from 'gi://GLib';
import Meta from 'gi://Meta';
import Shell from 'gi://Shell';
import { Extension } from 'resource:///org/gnome/shell/extensions/extension.js';
import * as Main from 'resource:///org/gnome/shell/ui/main.js';

const IFACE = 'org.gnome.Shell.DesktopMCP';
const PATH = '/org/gnome/Shell/DesktopMCP';

const XML = `
<node>
  <interface name="org.gnome.Shell.DesktopMCP">
    <method name="Call">
      <arg type="s" name="method" direction="in"/>
      <arg type="s" name="params" direction="in"/>
      <arg type="s" name="result" direction="out"/>
      <arg type="ay" name="binary" direction="out"/>
    </method>
  </interface>
</node>`;

function winOrThrow(id) {
    const w = global.display.list_all_windows().find(
        w => (callOrProp(w, 'id') ?? w.get_id()) === id);
    if (!w)
        throw new Error(`unknown window id ${id}`);
    return w;
}

function callOrProp(obj, name) {
    const v = obj[name];
    return typeof v === 'function' ? v.call(obj) : v;
}

function winJson(w) {
    const rect = w.get_frame_rect();
    const buffer = w.get_buffer_rect();
    let ws = -1;
    try { ws = callOrProp(w.get_workspace(), 'index') ?? -1; } catch (e) { /* ignore */ }
    return {
        id: callOrProp(w, 'id') ?? w.get_id(),
        title: w.get_title() || '',
        app: w.get_wm_class() || '',
        x: rect.x, y: rect.y, width: rect.width, height: rect.height,
        buf_x: buffer.x, buf_y: buffer.y,
        minimized: !!w.minimized,
        fullscreen: !!callOrProp(w, 'is_fullscreen'),
        maximized: (w.maximized_horizontally && w.maximized_vertically),
        floating: !!callOrProp(w, 'is_always_on_top')
                  || w.get_window_type() !== Meta.WindowType.NORMAL,
        workspace: ws,
        focused: !!callOrProp(w, 'has_focus'),
        pid: w.get_pid() > 0 ? w.get_pid() : null,
    };
}

export default class DesktopMcpExtension extends Extension {
    enable() {
        this._node = Gio.DBusNodeInfo.new_for_xml(XML);
        this._ifaceInfo = this._node.interfaces[0];
        this._regId = Gio.DBus.session.register_object(
            PATH, this._ifaceInfo,
            (conn, sender, path, ifaceName, methodName, params, invocation) =>
                this._handleCall(methodName, params, invocation),
            null, null);
    }

    disable() {
        if (this._regId) {
            Gio.DBus.session.unregister_object(this._regId);
            this._regId = 0;
        }
        this._node = null;
    }

    _reply(invocation, result, binary = []) {
        invocation.return_value(new GLib.Variant('(say)',
            [JSON.stringify(result), binary]));
    }

    _replyErr(invocation, err) {
        invocation.return_error_literal(
            Gio.DBusError.quark(), Gio.DBusError.FAILED,
            String(err.message ?? err));
    }

    _handleCall(methodName, params, invocation) {
        if (methodName !== 'Call') {
            this._replyErr(invocation, new Error(`unknown method ${methodName}`));
            return;
        }
        try {
            const unpacked = params.deep_unpack();
            const name = unpacked[0];
            const p = unpacked[1] ? JSON.parse(unpacked[1]) : {};
            this._dispatch(name, p, invocation);
        } catch (e) {
            this._replyErr(invocation, e);
        }
    }

    _dispatch(name, p, invocation) {
        const display = global.display;
        const wm = global.workspace_manager;
        switch (name) {
        case 'ping':
            this._reply(invocation, { ok: true, version: 1 });
            break;
        case 'get_state': {
            const monitors = Main.layoutManager.monitors.map(m => ({
                x: m.x, y: m.y, width: m.width, height: m.height,
                scale: m.scale, primary: m.is_primary,
                name: m.connector || `m${m.index}`,
            }));
            const [cx, cy] = global.get_pointer();
            const focus = display.get_focus_window();
            this._reply(invocation, {
                ok: true, monitors, cursor: [cx, cy],
                active_id: focus ? (callOrProp(focus, 'id') ?? focus.get_id()) : null,
            });
            break;
        }
        case 'windows': {
            const out = [];
            for (const w of display.list_all_windows()) {
                const t = w.get_window_type();
                if (t !== Meta.WindowType.NORMAL && t !== Meta.WindowType.DIALOG)
                    continue;
                out.push(winJson(w));
            }
            this._reply(invocation, { ok: true, windows: out });
            break;
        }
        case 'window_info':
            this._reply(invocation, { ok: true, window: winJson(winOrThrow(p.id)) });
            break;
        case 'activate':
            winOrThrow(p.id).activate(display.get_current_time());
            this._reply(invocation, { ok: true });
            break;
        case 'close': {
            const w = winOrThrow(p.id);
            const ok = w.delete(display.get_current_time());
            this._reply(invocation, { ok: true, closed: ok });
            break;
        }
        case 'minimize': {
            const w = winOrThrow(p.id);
            if (p.minimize) w.minimize(); else w.unminimize();
            this._reply(invocation, { ok: true });
            break;
        }
        case 'maximize': {
            const w = winOrThrow(p.id);
            const both = Meta.MaximizeFlags.HORIZONTAL | Meta.MaximizeFlags.VERTICAL;
            if (p.mode === 'none')
                w.unmaximize(both);
            else
                w.maximize(p.mode === 'horizontal' ? Meta.MaximizeFlags.HORIZONTAL
                      : p.mode === 'vertical' ? Meta.MaximizeFlags.VERTICAL : both);
            this._reply(invocation, { ok: true });
            break;
        }
        case 'fullscreen': {
            const w = winOrThrow(p.id);
            if (p.on) w.make_fullscreen(true); else w.unmake_fullscreen();
            this._reply(invocation, { ok: true });
            break;
        }
        case 'move_resize': {
            const w = winOrThrow(p.id);
            const r = w.get_frame_rect();
            const x = p.x ?? r.x, y = p.y ?? r.y;
            const width = p.width ?? r.width, height = p.height ?? r.height;
            w.move_resize_frame(false, x, y, width, height);
            this._reply(invocation, { ok: true });
            break;
        }
        case 'workspaces': {
            const n = wm.get_n_workspaces();
            const cur = wm.get_active_workspace_index();
            const out = [];
            for (let i = 0; i < n; i++) {
                const ws = wm.get_workspace_by_index(i);
                out.push({ num: i + 1, id: String(i),
                           name: callOrProp(ws, 'name') || String(i + 1),
                           current: i === cur });
            }
            this._reply(invocation, { ok: true, workspaces: out });
            break;
        }
        case 'switch_workspace': {
            const idx = this._workspaceIndex(p.desktop, wm);
            wm.get_workspace_by_index(idx).activate(display.get_current_time());
            this._reply(invocation, { ok: true });
            break;
        }
        case 'move_to_workspace': {
            const idx = this._workspaceIndex(p.desktop, wm);
            winOrThrow(p.id).change_workspace_by_index(idx, false);
            this._reply(invocation, { ok: true });
            break;
        }
        case 'capture': {
            (async () => {
                const stream = Gio.MemoryOutputStream.new_resizable();
                const shooter = new Shell.Screenshot();
                const [content, cursor] = await shooter.screenshot_stage_to_content();
                if (!content)
                    throw new Error('screenshot_stage_to_content failed (locked?)');
                const texture = content.get_texture();
                const c = p.include_cursor && cursor ? cursor : null;
                await Shell.Screenshot.composite_to_stream(
                    texture, 0, 0, -1, -1, 1,
                    c ? c.texture : null, c ? c.x : 0, c ? c.y : 0,
                    c ? c.scale : 1, stream);
                stream.close(null);
                this._reply(invocation, { ok: true },
                            stream.steal_as_bytes().get_data());
            })().catch(e => this._replyErr(invocation, e));
            break;
        }
        default:
            this._replyErr(invocation, new Error(`unknown method ${name}`));
        }
    }

    _workspaceIndex(desktop, wm) {
        const s = String(desktop);
        if (/^\d+$/.test(s)) {
            const i = parseInt(s, 10);
            if (i >= 0 && i < wm.get_n_workspaces())
                return i;
        }
        const n = wm.get_n_workspaces();
        for (let i = 0; i < n; i++) {
            const ws = wm.get_workspace_by_index(i);
            if ((callOrProp(ws, 'name') || String(i + 1)) === s)
                return i;
        }
        throw new Error(`unknown workspace ${s}`);
    }
}
