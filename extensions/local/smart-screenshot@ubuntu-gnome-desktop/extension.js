// SPDX-License-Identifier: MIT
// Minimal GNOME Shell 50 capture helper for SmartShot (Option B).
// Responsibilities: Alt+A keybinding, Shell.Screenshot physical-pixel capture to 0600 tmpfs,
// topmost-first window frame snapshot, zero-animation & focus activation for SmartShot overlay.
// Deliberately does NOT touch Main.screenshotUI internals or expose any public D-Bus capture API.

'use strict';

import Gio from 'gi://Gio';
import GLib from 'gi://GLib';
import Meta from 'gi://Meta';
import Shell from 'gi://Shell';

import * as Main from 'resource:///org/gnome/shell/ui/main.js';
import {Extension} from 'resource:///org/gnome/shell/extensions/extension.js';

const KEYBINDING_NAME = 'trigger-shortcut';
const OVERLAY_WM_CLASS = 'io.github.ubuntu_gnome_desktop.smartshot';
const RUNTIME_SUBDIR = 'desktopctl-shot';
const SOCKET_NAME = 'control.sock';
const ACTIVATE_WINDOW_US = 3_000_000; // 3s activation window

export default class SmartScreenshotExtension extends Extension {
    enable() {
        this._enabled = true;
        this._settings = this.getSettings();
        this._capturing = false;
        this._generation = 0;
        this._pendingActivateTime = 0;
        this._pendingActivateUntil = 0;
        this._retrySourceId = 0;
        this._retryFilePath = null;
        this._signalIds = [];

        this._cleanStaleCaptures();

        // 1. Suppress open/close animations ONLY for our overlay window (chain-safe with burn-my-windows)
        this._origShouldAnimateActor = Main.wm._shouldAnimateActor;
        const origFn = this._origShouldAnimateActor;
        this._wrappedShouldAnimateActor = (actor, types) => {
            if (this._enabled) {
                const wmClass = actor?.meta_window?.get_wm_class()?.toLowerCase() ?? '';
                if (wmClass === OVERLAY_WM_CLASS)
                    return false;
            }
            return origFn.call(Main.wm, actor, types);
        };
        Main.wm._shouldAnimateActor = this._wrappedShouldAnimateActor;

        // 2. Ensure instant keyboard focus & above-all stacking whenever SmartShot maps
        const mapId = global.window_manager.connect('map', (_wm, actor) => {
            const win = actor?.meta_window;
            if (!win)
                return;
            const wmClass = win.get_wm_class()?.toLowerCase() ?? '';
            if (wmClass !== OVERLAY_WM_CLASS)
                return;

            try {
                if (!win.is_fullscreen())
                    win.make_above();
            } catch (_e) {
                // Ignore if compositor restricts make_above on fullscreen
            }
            const nowUs = GLib.get_monotonic_time();
            const ts = (this._pendingActivateUntil > nowUs && this._pendingActivateTime > 0)
                ? this._pendingActivateTime
                : global.get_current_time();
            this._pendingActivateUntil = 0;
            Main.activateWindow(win, ts);
        });
        this._signalIds.push([global.window_manager, mapId]);

        // 3. Cancel active overlay on screen lock or display layout reconfiguration
        if (Main.screenShield) {
            const lockId = Main.screenShield.connect('active-changed', () => {
                if (Main.screenShield.active) {
                    this._generation++;
                    this._capturing = false;
                    this._cancelPendingRetry();
                    this._sendIpcPayload({version: 1, action: 'cancel'});
                }
            });
            this._signalIds.push([Main.screenShield, lockId]);
        }

        const monId = Main.layoutManager.connect('monitors-changed', () => {
            this._generation++;
            this._capturing = false;
            this._cancelPendingRetry();
            this._sendIpcPayload({version: 1, action: 'cancel'});
        });
        this._signalIds.push([Main.layoutManager, monId]);

        // 4. Register global trigger shortcut (default <Alt>a)
        Main.wm.addKeybinding(
            KEYBINDING_NAME,
            this._settings,
            Meta.KeyBindingFlags.IGNORE_AUTOREPEAT,
            Shell.ActionMode.NORMAL | Shell.ActionMode.OVERVIEW,
            () => {
                this._triggerCapture().catch(err => {
                    logError(err, 'smart-screenshot: capture failed');
                });
            }
        );
    }

    disable() {
        this._enabled = false;
        this._generation++;
        this._capturing = false;

        this._cancelPendingRetry();

        Main.wm.removeKeybinding(KEYBINDING_NAME);

        for (const [obj, id] of this._signalIds) {
            try {
                obj.disconnect(id);
            } catch (_e) {
                // Object already disposed
            }
        }
        this._signalIds = [];

        if (this._origShouldAnimateActor &&
            Main.wm._shouldAnimateActor === this._wrappedShouldAnimateActor) {
            Main.wm._shouldAnimateActor = this._origShouldAnimateActor;
        }
        this._origShouldAnimateActor = null;
        this._wrappedShouldAnimateActor = null;
        this._settings = null;

        this._sendIpcPayload({version: 1, action: 'cancel'});
        this._cleanStaleCaptures();
    }

    _cancelPendingRetry() {
        if (this._retrySourceId) {
            GLib.source_remove(this._retrySourceId);
            this._retrySourceId = 0;
        }
        if (this._retryFilePath) {
            try {
                Gio.File.new_for_path(this._retryFilePath).delete(null);
            } catch (_e) {
                // Already consumed or deleted
            }
            this._retryFilePath = null;
        }
    }

    _getRuntimeDir() {
        const base = GLib.get_user_runtime_dir();
        const dirPath = GLib.build_filenamev([base, RUNTIME_SUBDIR]);
        GLib.mkdir_with_parents(dirPath, 0o700);
        return dirPath;
    }

    _cleanStaleCaptures() {
        try {
            const dirPath = this._getRuntimeDir();
            const dir = Gio.File.new_for_path(dirPath);
            const iter = dir.enumerate_children(
                'standard::name,standard::type',
                Gio.FileQueryInfoFlags.NOFOLLOW_SYMLINKS,
                null
            );
            let info;
            while ((info = iter.next_file(null)) !== null) {
                const name = info.get_name();
                if (name.startsWith('shot-') && name.endsWith('.png')) {
                    try {
                        dir.get_child(name).delete(null);
                    } catch (_e) {
                        // Ignore race
                    }
                }
            }
            iter.close(null);
        } catch (_e) {
            // Runtime dir may not exist yet
        }
    }

    _isOverlayMapped() {
        for (const win of global.display.list_all_windows()) {
            if (!win || win.minimized)
                continue;
            const wmClass = win.get_wm_class()?.toLowerCase() ?? '';
            if (wmClass === OVERLAY_WM_CLASS)
                return true;
        }
        return false;
    }

    _collectWindowFrames(mon) {
        const ws = global.workspace_manager.get_active_workspace();
        const candidates = global.display.list_all_windows().filter(win => {
            if (!win || win.minimized || win.is_override_redirect())
                return false;
            const wt = win.get_window_type();
            if (wt !== Meta.WindowType.NORMAL &&
                wt !== Meta.WindowType.DIALOG &&
                wt !== Meta.WindowType.MODAL_DIALOG)
                return false;
            const wmClass = win.get_wm_class()?.toLowerCase() ?? '';
            if (wmClass === OVERLAY_WM_CLASS)
                return false;
            if (!win.located_on_workspace(ws))
                return false;
            if (win.get_monitor() !== mon.index)
                return false;
            return true;
        });

        // sort_windows_by_stacking returns bottom-to-top; reverse for topmost-first
        const sorted = global.display.sort_windows_by_stacking(candidates).reverse();
        const frames = [];
        for (const win of sorted) {
            const r = win.get_frame_rect();
            const x0 = Math.max(0, r.x - mon.x);
            const y0 = Math.max(0, r.y - mon.y);
            const x1 = Math.min(mon.width, (r.x + r.width) - mon.x);
            const y1 = Math.min(mon.height, (r.y + r.height) - mon.y);
            if (x1 - x0 >= 8 && y1 - y0 >= 8) {
                frames.push({
                    rect: [x0, y0, x1 - x0, y1 - y0],
                    wm_class: win.get_wm_class() ?? '',
                });
            }
        }
        return frames;
    }

    _generateSessionId() {
        const ts = GLib.get_monotonic_time().toString(36);
        const r1 = GLib.random_int().toString(36);
        const r2 = GLib.random_int().toString(36);
        return `${ts}_${r1}_${r2}`.replace(/[^A-Za-z0-9_-]/g, '');
    }

    _sendIpcPayload(payload) {
        const sockPath = GLib.build_filenamev([this._getRuntimeDir(), SOCKET_NAME]);
        const sockFile = Gio.File.new_for_path(sockPath);
        if (!sockFile.query_exists(null))
            return false;

        let socket = null;
        try {
            const addr = Gio.UnixSocketAddress.new(sockPath);
            socket = Gio.Socket.new(
                Gio.SocketFamily.UNIX,
                Gio.SocketType.STREAM,
                Gio.SocketProtocol.DEFAULT
            );
            socket.set_timeout(1);
            socket.connect(addr, null);

            const data = new TextEncoder().encode(`${JSON.stringify(payload)}\n`);
            let offset = 0;
            while (offset < data.length) {
                const chunk = offset === 0 ? data : data.subarray(offset);
                const written = socket.send(chunk, null);
                if (written <= 0)
                    break;
                offset += written;
            }
            return offset === data.length;
        } catch (_e) {
            return false;
        } finally {
            if (socket) {
                try {
                    socket.close();
                } catch (_e) {
                    // Ignore
                }
            }
        }
    }

    _ensureDaemonStarted() {
        try {
            const launcher = new Gio.SubprocessLauncher({
                flags: Gio.SubprocessFlags.NONE,
            });
            launcher.spawnv(['systemctl', '--user', 'start', 'smart-shot.service']);
        } catch (_e) {
            try {
                const fallbackBin = GLib.build_filenamev([
                    GLib.get_home_dir(), '.local', 'bin', 'smart-shot',
                ]);
                Gio.Subprocess.new([fallbackBin, '--daemon'], Gio.SubprocessFlags.NONE);
            } catch (err) {
                logError(err, 'smart-screenshot: failed to start smart-shot daemon');
            }
        }
    }

    async _triggerCapture() {
        if (!this._enabled || this._capturing || this._isOverlayMapped())
            return;

        this._cancelPendingRetry();
        this._capturing = true;
        const myGen = ++this._generation;
        const triggerTime = global.get_current_time();
        let filePath = null;

        try {
            const monIndex = global.display.get_current_monitor();
            const mon = Main.layoutManager.monitors[monIndex] ?? Main.layoutManager.primaryMonitor;
            if (!mon)
                return;

            const windows = this._collectWindowFrames(mon);
            const shooter = new Shell.Screenshot();
            const [content, stageScale] = await shooter.screenshot_stage_to_content();
            if (!this._enabled || myGen !== this._generation)
                return;

            const texture = content.get_texture();
            const texW = texture.get_width();
            const texH = texture.get_height();
            const scale = (stageScale && stageScale > 0) ? stageScale : (mon.geometry_scale || 1);

            let cropX = 0;
            let cropY = 0;
            let cropW = -1;
            let cropH = -1;
            let pixelW = texW;
            let pixelH = texH;

            if (Main.layoutManager.monitors.length > 1) {
                cropX = Math.max(0, Math.round(mon.x * scale));
                cropY = Math.max(0, Math.round(mon.y * scale));
                cropW = Math.min(texW - cropX, Math.round(mon.width * scale));
                cropH = Math.min(texH - cropY, Math.round(mon.height * scale));
                if (cropW <= 0 || cropH <= 0)
                    return;
                pixelW = cropW;
                pixelH = cropH;
            }

            const sessionId = this._generateSessionId();
            const dirPath = this._getRuntimeDir();
            filePath = GLib.build_filenamev([dirPath, `shot-${sessionId}.png`]);
            const file = Gio.File.new_for_path(filePath);
            const stream = file.create(Gio.FileCreateFlags.PRIVATE, null);

            try {
                await Shell.Screenshot.composite_to_stream(
                    texture,
                    cropX, cropY, cropW, cropH,
                    1,
                    null, 0, 0, 1,
                    stream
                );
            } finally {
                stream.close(null);
            }

            if (!this._enabled || myGen !== this._generation) {
                try {
                    file.delete(null);
                } catch (_e) {
                    // Ignore
                }
                return;
            }

            const payload = {
                version: 1,
                action: 'capture',
                session: sessionId,
                monitor_index: mon.index,
                logical_bounds: [mon.x, mon.y, mon.width, mon.height],
                pixel_size: [pixelW, pixelH],
                scale,
                windows_topmost_first: windows,
            };

            this._pendingActivateTime = triggerTime;
            this._pendingActivateUntil = GLib.get_monotonic_time() + ACTIVATE_WINDOW_US;

            if (this._sendIpcPayload(payload)) {
                filePath = null; // Ownership transferred to daemon
                return;
            }

            // Daemon not listening yet: trigger systemd start and retry briefly
            this._ensureDaemonStarted();
            let attempts = 0;
            const retryFilePath = filePath;
            filePath = null; // Ownership transferred to retry timer
            this._retryFilePath = retryFilePath;
            this._retrySourceId = GLib.timeout_add(GLib.PRIORITY_DEFAULT, 120, () => {
                attempts++;
                if (!this._enabled || myGen !== this._generation) {
                    try {
                        Gio.File.new_for_path(retryFilePath).delete(null);
                    } catch (_e) {
                        // Ignore
                    }
                    if (myGen === this._generation) {
                        this._retrySourceId = 0;
                        this._retryFilePath = null;
                    }
                    return GLib.SOURCE_REMOVE;
                }
                if (this._sendIpcPayload(payload)) {
                    this._retrySourceId = 0;
                    this._retryFilePath = null;
                    return GLib.SOURCE_REMOVE;
                }
                if (attempts >= 15) {
                    try {
                        Gio.File.new_for_path(retryFilePath).delete(null);
                    } catch (_e) {
                        // Ignore
                    }
                    this._retrySourceId = 0;
                    this._retryFilePath = null;
                    return GLib.SOURCE_REMOVE;
                }
                return GLib.SOURCE_CONTINUE;
            });
        } finally {
            if (filePath) {
                try {
                    Gio.File.new_for_path(filePath).delete(null);
                } catch (_e) {
                    // Ignore
                }
            }
            this._capturing = false;
        }
    }
}
