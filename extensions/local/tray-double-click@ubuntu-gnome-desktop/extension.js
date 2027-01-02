// SPDX-License-Identifier: MIT
// Tray Icon Double-Click Window Opener for GNOME Shell 50 (Wayland).
//
// Enhances Ubuntu AppIndicators / StatusNotifierItem tray icons so double-clicking
// reliably opens and focuses the corresponding application window:
// 1. If the app already has a NORMAL Meta.Window (visible, behind other windows,
//    on another workspace, or minimized), activate it directly via Main.activateWindow()
//    so it always stays open and focused (never accidentally hiding/toggling).
// 2. If the app is closed to tray (zero NORMAL windows), try SNI Activate with a fresh
//    xdg_activation token, and automatically fall back to its DBusMenu "Show / Open /
//    Dashboard / Home" action while waiting for global.window_manager::map to ensure
//    reliable Wayland focus.
// 3. Preserves single left-click menu, instant right-click menu, middle-click
//    SecondaryActivate, scroll, and touch gestures.

'use strict';

import Clutter from 'gi://Clutter';
import GLib from 'gi://GLib';
import Gio from 'gi://Gio';
import Meta from 'gi://Meta';
import Shell from 'gi://Shell';
import St from 'gi://St';

import * as Main from 'resource:///org/gnome/shell/ui/main.js';
import {Extension} from 'resource:///org/gnome/shell/extensions/extension.js';

import {
    DoubleClickTracker,
    clampDoubleClickTime,
    pickBestWindow,
    pickOpenMenuItem,
} from './matcher.js';

const APPINDICATOR_EXTENSION_UUID = 'ubuntu-appindicators@ubuntu.com';
const SNI_INTERFACE = 'org.kde.StatusNotifierItem';
const DBUSMENU_INTERFACE = 'com.canonical.dbusmenu';
const DEFAULT_SNI_OBJECT_PATH = '/StatusNotifierItem';

const DBUS_CALL_TIMEOUT_MS = 1500;
const ABOUT_TO_SHOW_TIMEOUT_MS = 400;
const ACTIVATE_FALLBACK_DELAY_MS = 280;
const WINDOW_WATCH_TIMEOUT_MS = 2500;

function safeDisconnect(obj, sigId) {
    if (!obj || !sigId)
        return;
    try {
        obj.disconnect(sigId);
    } catch (_e) {
        // Object already disposed during shell or extension teardown
    }
}

function safeSourceRemove(sourceId) {
    if (!sourceId)
        return;
    try {
        GLib.source_remove(sourceId);
    } catch (_e) {
        // Source already removed
    }
}

function isCancelledError(err) {
    return Boolean(
        err &&
        typeof err.matches === 'function' &&
        err.matches(Gio.IOErrorEnum, Gio.IOErrorEnum.CANCELLED)
    );
}

function unpackVariant(val) {
    let cur = val;
    while (cur instanceof GLib.Variant)
        cur = cur.deepUnpack();
    return cur;
}

function dbusCallAsync(
    busName,
    objectPath,
    interfaceName,
    methodName,
    parameters,
    replyType,
    timeoutMs,
    cancellable
) {
    return new Promise((resolve, reject) => {
        Gio.DBus.session.call(
            busName,
            objectPath,
            interfaceName,
            methodName,
            parameters,
            replyType,
            Gio.DBusCallFlags.NONE,
            timeoutMs,
            cancellable,
            (conn, res) => {
                try {
                    resolve(conn.call_finish(res));
                } catch (e) {
                    reject(e);
                }
            }
        );
    });
}

function readProcCmdlineAsync(pid, cancellable) {
    if (!Number.isInteger(pid) || pid <= 0)
        return Promise.resolve('');

    const file = Gio.File.new_for_path(`/proc/${pid}/cmdline`);
    return new Promise((resolve, reject) => {
        file.load_contents_async(cancellable, (src, res) => {
            try {
                const [ok, bytes] = src.load_contents_finish(res);
                if (!ok || !bytes) {
                    resolve('');
                    return;
                }
                resolve(new TextDecoder('utf-8').decode(bytes));
            } catch (e) {
                if (isCancelledError(e))
                    reject(e);
                else
                    resolve('');
            }
        });
    });
}

function parseDBusMenuTopLevelItems(layoutVariant) {
    const unpacked = unpackVariant(layoutVariant);
    if (!Array.isArray(unpacked) || unpacked.length < 2)
        return [];

    const root = unpackVariant(unpacked[1]);
    if (!Array.isArray(root) || root.length < 3)
        return [];

    const children = unpackVariant(root[2]);
    if (!Array.isArray(children))
        return [];

    const items = [];
    for (const rawChild of children) {
        const child = unpackVariant(rawChild);
        if (!Array.isArray(child) || child.length < 2)
            continue;

        const id = Number(unpackVariant(child[0]));
        const rawProps = unpackVariant(child[1]) || {};
        if (!Number.isInteger(id))
            continue;

        const label = String(unpackVariant(rawProps.label) ?? '');
        const type = String(unpackVariant(rawProps.type) ?? 'standard');
        const toggleType = String(unpackVariant(rawProps['toggle-type']) ?? '');
        const enabled = rawProps.enabled === undefined
            ? true
            : Boolean(unpackVariant(rawProps.enabled));
        const visible = rawProps.visible === undefined
            ? true
            : Boolean(unpackVariant(rawProps.visible));
        const childrenDisplay = String(unpackVariant(rawProps['children-display']) ?? '');
        const grandChildren = child.length >= 3 ? unpackVariant(child[2]) : [];
        const hasSubChildren = Array.isArray(grandChildren) && grandChildren.length > 0;

        items.push({
            id,
            label,
            type,
            toggleType,
            enabled,
            visible,
            isSubmenu: childrenDisplay === 'submenu' || hasSubChildren,
        });
    }

    return items;
}

function isAppIndicatorIcon(actor) {
    if (!(actor instanceof St.Widget))
        return false;
    // Skip legacy XEmbed tray icons (they forward raw X11 events directly)
    if (actor.has_style_class_name('tray-icon'))
        return false;
    const indicator = actor._indicator;
    return Boolean(
        indicator &&
        typeof indicator.busName === 'string' &&
        indicator.busName.length > 0 &&
        typeof indicator.open === 'function'
    );
}

/**
 * Snapshot immutable metadata from an AppIndicator synchronously before any `await`,
 * because `AppIndicator.destroy()` deletes `indicator._proxy` and its getters throw
 * if accessed after teardown.
 */
function snapshotIndicator(indicator) {
    if (!indicator || typeof indicator.busName !== 'string' || !indicator.busName)
        return null;

    const proxy = indicator._proxy || null;
    let indicatorId = '';
    let indicatorTitle = '';
    let menuPath = null;

    if (proxy) {
        try {
            indicatorId = indicator.id || '';
        } catch (_e) {
            indicatorId = '';
        }
        try {
            indicatorTitle = indicator.title || '';
        } catch (_e) {
            indicatorTitle = '';
        }
        try {
            menuPath = indicator.menuPath || null;
        } catch (_e) {
            menuPath = null;
        }
    }

    return {
        busName: indicator.busName,
        objectPath: proxy?.gObjectPath || DEFAULT_SNI_OBJECT_PATH,
        menuPath,
        indicatorId,
        indicatorTitle,
        appId: indicator._appInfo?.get_id?.() || '',
        supportsActivation: indicator.supportsActivation,
        hasProvideXdgActivationToken: indicator._hasProvideXdgActivationToken,
    };
}

function getClutterDoubleClickSettings() {
    const settings = Clutter.Settings.get_default?.();
    const doubleClickTime = settings?.double_click_time ?? settings?.doubleClickTime ?? 400;
    const doubleClickDistance =
        settings?.double_click_distance ?? settings?.doubleClickDistance ?? 5;
    return {doubleClickTime, doubleClickDistance};
}

export default class TrayDoubleClickExtension extends Extension {
    enable() {
        this._enabled = true;
        this._panelBoxes = [
            Main.panel._leftBox,
            Main.panel._centerBox,
            Main.panel._rightBox,
        ].filter(Boolean);

        this._boxSigs = [];
        this._binWatches = new Map();
        this._trackedIcons = new Map();
        this._pendingSingleClickEntry = null;
        this._extMgrSigId = 0;
        this._rescanIdleId = 0;

        for (const box of this._panelBoxes)
            this._watchPanelBox(box);

        if (Main.extensionManager) {
            this._extMgrSigId = Main.extensionManager.connect(
                'extension-state-changed',
                (_mgr, ext) => {
                    if (!this._enabled || ext?.uuid !== APPINDICATOR_EXTENSION_UUID)
                        return;
                    this._queueRescan();
                }
            );
        }

        this._scanAllIndicators();
    }

    disable() {
        this._enabled = false;

        safeSourceRemove(this._rescanIdleId);
        this._rescanIdleId = 0;

        if (this._extMgrSigId) {
            safeDisconnect(Main.extensionManager, this._extMgrSigId);
            this._extMgrSigId = 0;
        }

        for (const [box, sigId] of this._boxSigs)
            safeDisconnect(box, sigId);
        this._boxSigs = [];

        for (const [bin, sigs] of this._binWatches.entries()) {
            for (const sigId of sigs)
                safeDisconnect(bin, sigId);
        }
        this._binWatches.clear();

        for (const [icon, entry] of [...this._trackedIcons.entries()])
            this._untrackIcon(icon, entry);
        this._trackedIcons.clear();

        this._pendingSingleClickEntry = null;
        this._panelBoxes = null;
    }

    _queueRescan() {
        if (!this._enabled || this._rescanIdleId)
            return;
        this._rescanIdleId = GLib.idle_add(GLib.PRIORITY_DEFAULT_IDLE, () => {
            this._rescanIdleId = 0;
            if (this._enabled)
                this._scanAllIndicators();
            return GLib.SOURCE_REMOVE;
        });
    }

    _scanAllIndicators() {
        if (!this._enabled)
            return;

        for (const box of this._panelBoxes || []) {
            for (const child of box.get_children())
                this._inspectPanelChild(child);
        }

        const statusArea = Main.panel?.statusArea;
        if (statusArea) {
            for (const icon of Object.values(statusArea)) {
                if (isAppIndicatorIcon(icon))
                    this._trackIcon(icon);
            }
        }
    }

    _watchPanelBox(box) {
        const addId = box.connect('child-added', (_parent, child) => {
            if (this._enabled)
                this._inspectPanelChild(child);
        });
        const remId = box.connect('child-removed', (_parent, child) => {
            if (!this._enabled)
                return;
            this._unwatchPanelChild(child);
        });
        this._boxSigs.push([box, addId], [box, remId]);
    }

    _inspectPanelChild(child) {
        if (!child)
            return;

        if (isAppIndicatorIcon(child)) {
            this._trackIcon(child);
            return;
        }

        if (child instanceof St.Bin) {
            if (!this._binWatches.has(child)) {
                const sigs = [
                    child.connect('notify::child', () => {
                        if (!this._enabled)
                            return;
                        if (isAppIndicatorIcon(child.child))
                            this._trackIcon(child.child);
                    }),
                    child.connect('destroy', () => {
                        this._binWatches.delete(child);
                    }),
                ];
                this._binWatches.set(child, sigs);
            }
            if (isAppIndicatorIcon(child.child))
                this._trackIcon(child.child);
        }
    }

    _unwatchPanelChild(child) {
        if (!child)
            return;

        if (this._trackedIcons.has(child))
            this._untrackIcon(child, this._trackedIcons.get(child));

        if (child instanceof St.Bin) {
            const sigs = this._binWatches.get(child);
            if (sigs) {
                this._binWatches.delete(child);
                for (const sigId of sigs)
                    safeDisconnect(child, sigId);
            }
            if (child.child && this._trackedIcons.has(child.child))
                this._untrackIcon(child.child, this._trackedIcons.get(child.child));
        }
    }

    _trackIcon(icon) {
        if (!this._enabled || !isAppIndicatorIcon(icon) || this._trackedIcons.has(icon))
            return;

        const entry = {
            icon,
            tracker: new DoubleClickTracker(),
            singleClickTimerId: 0,
            activeOp: null,
            capturedSigId: 0,
            visibleSigId: 0,
            mappedSigId: 0,
            menuSetSigId: 0,
            destroySigId: 0,
            menu: null,
            menuOpenSigId: 0,
        };

        entry.capturedSigId = icon.connect('captured-event', (_actor, event) =>
            this._onIconCapturedEvent(entry, event));

        entry.visibleSigId = icon.connect('notify::visible', () => {
            if (!icon.visible) {
                this._cancelSingleClick(entry);
                entry.tracker.reset();
            }
        });

        entry.mappedSigId = icon.connect('notify::mapped', () => {
            if (!icon.mapped) {
                this._cancelSingleClick(entry);
                entry.tracker.reset();
            }
        });

        entry.menuSetSigId = icon.connect('menu-set', () => {
            this._bindMenuSignals(entry);
        });

        entry.destroySigId = icon.connect('destroy', () => {
            this._untrackIcon(icon, entry);
        });

        this._bindMenuSignals(entry);
        this._trackedIcons.set(icon, entry);
    }

    _bindMenuSignals(entry) {
        if (entry.menu && entry.menuOpenSigId) {
            safeDisconnect(entry.menu, entry.menuOpenSigId);
            entry.menuOpenSigId = 0;
        }
        entry.menu = entry.icon.menu || null;
        if (entry.menu && typeof entry.menu.connect === 'function') {
            entry.menuOpenSigId = entry.menu.connect('open-state-changed', (_menu, isOpen) => {
                if (isOpen) {
                    this._cancelSingleClick(entry);
                    entry.tracker.reset();
                }
            });
        }
    }

    _untrackIcon(icon, entry) {
        if (!entry)
            return;

        this._trackedIcons.delete(icon);
        this._cancelSingleClick(entry);

        if (entry.activeOp) {
            entry.activeOp.cancel();
            entry.activeOp = null;
        }

        safeDisconnect(icon, entry.capturedSigId);
        safeDisconnect(icon, entry.visibleSigId);
        safeDisconnect(icon, entry.mappedSigId);
        safeDisconnect(icon, entry.menuSetSigId);
        safeDisconnect(icon, entry.destroySigId);
        safeDisconnect(entry.menu, entry.menuOpenSigId);

        entry.capturedSigId = 0;
        entry.visibleSigId = 0;
        entry.mappedSigId = 0;
        entry.menuSetSigId = 0;
        entry.destroySigId = 0;
        entry.menuOpenSigId = 0;
        entry.menu = null;
        entry.tracker.reset();
    }

    _cancelSingleClick(entry) {
        if (!entry)
            return;
        if (entry.singleClickTimerId) {
            safeSourceRemove(entry.singleClickTimerId);
            entry.singleClickTimerId = 0;
        }
        if (this._pendingSingleClickEntry === entry)
            this._pendingSingleClickEntry = null;
    }

    _cancelAnyPendingSingleClick() {
        if (this._pendingSingleClickEntry)
            this._cancelSingleClick(this._pendingSingleClickEntry);
    }

    _onIconCapturedEvent(entry, event) {
        if (!this._enabled || !event)
            return Clutter.EVENT_PROPAGATE;

        if (event.type() !== Clutter.EventType.BUTTON_PRESS)
            return Clutter.EVENT_PROPAGATE;

        const icon = entry.icon;
        const button = event.get_button();

        if (button !== Clutter.BUTTON_PRIMARY) {
            this._cancelAnyPendingSingleClick();
            entry.tracker.reset();
            return Clutter.EVENT_PROPAGATE;
        }

        // If this icon's popup menu is already open, let GNOME Shell close it cleanly.
        if (icon.menu?.isOpen) {
            this._cancelAnyPendingSingleClick();
            entry.tracker.reset();
            return Clutter.EVENT_PROPAGATE;
        }

        // Cancel any pending single-click menu timer from another tray icon.
        if (this._pendingSingleClickEntry && this._pendingSingleClickEntry !== entry) {
            this._pendingSingleClickEntry.tracker.reset();
            this._cancelSingleClick(this._pendingSingleClickEntry);
        }

        // Also cancel any competing upstream double-click timer if present.
        try {
            icon._waitDoubleClickPromise?.cancel?.();
        } catch (_e) {
            // Ignore
        }

        const [x, y] = event.get_coords();
        const timestamp = event.get_time();
        const {doubleClickTime, doubleClickDistance} = getClutterDoubleClickSettings();
        const clickCount = entry.tracker.recordPress(
            timestamp,
            x,
            y,
            doubleClickTime,
            doubleClickDistance
        );

        if (clickCount === 1) {
            this._cancelSingleClick(entry);
            const delayMs = clampDoubleClickTime(doubleClickTime);
            this._pendingSingleClickEntry = entry;
            entry.singleClickTimerId = GLib.timeout_add(GLib.PRIORITY_DEFAULT, delayMs, () => {
                entry.singleClickTimerId = 0;
                if (this._pendingSingleClickEntry === entry)
                    this._pendingSingleClickEntry = null;
                entry.tracker.reset();

                const allowedMode = (Main.actionMode &
                    (Shell.ActionMode.NORMAL | Shell.ActionMode.OVERVIEW)) !== 0;
                if (
                    this._enabled &&
                    allowedMode &&
                    icon.visible &&
                    icon.mapped &&
                    !Main.panel?.menuManager?.activeMenu &&
                    icon.menu?.numMenuItems > 0 &&
                    !icon.menu.isOpen
                ) {
                    icon.menu.toggle();
                }
                return GLib.SOURCE_REMOVE;
            });
            return Clutter.EVENT_STOP;
        }

        // Double-click recognized!
        this._cancelSingleClick(entry);

        const activeMenu = Main.panel?.menuManager?.activeMenu;
        if (activeMenu)
            activeMenu.close(false);

        const snap = snapshotIndicator(icon._indicator);
        if (!snap)
            return Clutter.EVENT_STOP;

        this._activateIndicatorWindow(entry, snap, x, y, timestamp).catch(err => {
            if (!isCancelledError(err)) {
                logError(
                    err,
                    `tray-double-click: failed to activate ${snap.indicatorId || snap.busName}`
                );
            }
        });

        return Clutter.EVENT_STOP;
    }

    _createActivationOp(entry) {
        if (entry.activeOp)
            entry.activeOp.cancel();

        const cancellable = new Gio.Cancellable();
        const timeoutIds = new Set();
        const displaySigIds = [];
        const wmSigIds = [];
        const trackedObjSigs = [];
        let pendingToken = null;
        let cancelled = false;

        const failPendingToken = () => {
            if (!pendingToken)
                return;
            const {launchContext, token} = pendingToken;
            pendingToken = null;
            try {
                launchContext.launch_failed(token);
            } catch (_e) {
                // Ignore
            }
        };

        const cleanup = ({consumedToken = false} = {}) => {
            if (consumedToken)
                pendingToken = null;
            else
                failPendingToken();

            for (const id of timeoutIds)
                safeSourceRemove(id);
            timeoutIds.clear();

            for (const sigId of displaySigIds)
                safeDisconnect(global.display, sigId);
            displaySigIds.length = 0;

            for (const sigId of wmSigIds)
                safeDisconnect(global.window_manager, sigId);
            wmSigIds.length = 0;

            for (const [obj, sigId] of trackedObjSigs)
                safeDisconnect(obj, sigId);
            trackedObjSigs.length = 0;

            if (entry.activeOp === op)
                entry.activeOp = null;
        };

        const op = {
            cancellable,
            get cancelled() {
                return cancelled;
            },
            setPendingToken(launchContext, token) {
                failPendingToken();
                if (!cancelled && launchContext && token)
                    pendingToken = {launchContext, token};
            },
            clearPendingToken(consumed = false) {
                if (consumed)
                    pendingToken = null;
                else
                    failPendingToken();
            },
            addTimeout(ms, cb) {
                if (cancelled)
                    return 0;
                const id = GLib.timeout_add(GLib.PRIORITY_DEFAULT, ms, () => {
                    timeoutIds.delete(id);
                    if (!cancelled)
                        cb();
                    return GLib.SOURCE_REMOVE;
                });
                timeoutIds.add(id);
                return id;
            },
            addIdle(cb) {
                if (cancelled)
                    return 0;
                const id = GLib.idle_add(GLib.PRIORITY_DEFAULT_IDLE, () => {
                    timeoutIds.delete(id);
                    if (!cancelled)
                        cb();
                    return GLib.SOURCE_REMOVE;
                });
                timeoutIds.add(id);
                return id;
            },
            removeTimeout(id) {
                if (!id || !timeoutIds.has(id))
                    return;
                timeoutIds.delete(id);
                safeSourceRemove(id);
            },
            connectDisplay(signal, cb) {
                if (cancelled)
                    return 0;
                const id = global.display.connect(signal, cb);
                displaySigIds.push(id);
                return id;
            },
            connectWindowManager(signal, cb) {
                if (cancelled || !global.window_manager)
                    return 0;
                const id = global.window_manager.connect(signal, cb);
                wmSigIds.push(id);
                return id;
            },
            connectObject(obj, signal, cb) {
                if (cancelled || !obj)
                    return 0;
                const id = obj.connect(signal, cb);
                trackedObjSigs.push([obj, id]);
                return id;
            },
            finish(opts) {
                if (cancelled)
                    return;
                cancelled = true;
                cleanup(opts);
            },
            cancel() {
                if (cancelled)
                    return;
                cancelled = true;
                cancellable.cancel();
                cleanup({consumedToken: false});
            },
        };

        entry.activeOp = op;
        return op;
    }

    _describeMetaWindow(win, tracker) {
        if (!win)
            return null;
        let appId = '';
        try {
            appId = tracker.get_window_app(win)?.get_id?.() || '';
        } catch (_e) {
            appId = '';
        }
        return {
            window: win,
            pid: typeof win.get_pid === 'function' ? win.get_pid() : 0,
            wmClass: typeof win.get_wm_class === 'function' ? win.get_wm_class() || '' : '',
            wmClassInstance:
                typeof win.get_wm_class_instance === 'function'
                    ? win.get_wm_class_instance() || ''
                    : '',
            appId,
            windowTypeIsNormal: win.get_window_type?.() === Meta.WindowType.NORMAL,
            isOverrideRedirect: Boolean(win.is_override_redirect?.()),
            isSkipTaskbar: Boolean(win.is_skip_taskbar?.()),
            minimized: Boolean(win.minimized),
            userTime: typeof win.get_user_time === 'function' ? win.get_user_time() : 0,
        };
    }

    _findMatchingWindow(context) {
        const tracker = Shell.WindowTracker.get_default();
        const descriptors = [];
        for (const win of global.display.list_all_windows()) {
            const desc = this._describeMetaWindow(win, tracker);
            if (desc)
                descriptors.push(desc);
        }
        const match = pickBestWindow(descriptors, context);
        return match ? match.window : null;
    }

    _activateMetaWindow(win, timestamp) {
        if (!this._enabled || !win)
            return false;
        if (!global.display.list_all_windows().includes(win))
            return false;

        const ws = typeof win.get_workspace === 'function' ? win.get_workspace() : null;
        const wsIndex = ws
            ? ws.index()
            : global.workspace_manager.get_active_workspace_index();
        const ts = timestamp || global.get_current_time();
        Main.activateWindow(win, ts, wsIndex);
        return true;
    }

    async _resolveIndicatorContext(snap, cancellable) {
        let indicatorPid = 0;
        try {
            const res = await dbusCallAsync(
                'org.freedesktop.DBus',
                '/org/freedesktop/DBus',
                'org.freedesktop.DBus',
                'GetConnectionUnixProcessID',
                new GLib.Variant('(s)', [snap.busName]),
                new GLib.VariantType('(u)'),
                DBUS_CALL_TIMEOUT_MS,
                cancellable
            );
            const unpacked = unpackVariant(res);
            indicatorPid = Number(Array.isArray(unpacked) ? unpacked[0] : unpacked) || 0;
        } catch (err) {
            if (isCancelledError(err))
                throw err;
        }

        const rawCmdline = indicatorPid > 0
            ? await readProcCmdlineAsync(indicatorPid, cancellable)
            : '';

        let indicatorAppId = snap.appId || '';
        if (!indicatorAppId && indicatorPid > 0) {
            try {
                indicatorAppId =
                    Shell.WindowTracker.get_default().get_app_from_pid(indicatorPid)?.get_id?.() ||
                    '';
            } catch (_e) {
                indicatorAppId = '';
            }
        }

        return {
            indicatorPid,
            indicatorAppId,
            indicatorId: snap.indicatorId,
            indicatorTitle: snap.indicatorTitle,
            rawCmdline,
        };
    }

    async _provideActivationToken(snap, op, timestamp) {
        if (snap.hasProvideXdgActivationToken === false)
            return;

        const ts = timestamp || global.get_current_time();
        let launchContext = null;
        let token = null;

        try {
            // Pass `null` appInfo (matching GNOME Shell's own shellDBus.js) to mint a pure
            // xdg_activation_v1 token without starting a 15-second spinning wait-cursor sequence.
            launchContext = global.create_app_launch_context(ts, -1);
            token = launchContext.get_startup_notify_id(null, []);
        } catch (_e) {
            return;
        }

        if (!token)
            return;

        op.setPendingToken(launchContext, token);

        try {
            await dbusCallAsync(
                snap.busName,
                snap.objectPath,
                SNI_INTERFACE,
                'ProvideXdgActivationToken',
                new GLib.Variant('(s)', [token]),
                null,
                DBUS_CALL_TIMEOUT_MS,
                op.cancellable
            );
        } catch (err) {
            op.clearPendingToken(false);
            if (isCancelledError(err))
                throw err;
        }
    }

    async _invokeSniActivate(snap, op, x, y, timestamp) {
        await this._provideActivationToken(snap, op, timestamp);
        await dbusCallAsync(
            snap.busName,
            snap.objectPath,
            SNI_INTERFACE,
            'Activate',
            new GLib.Variant('(ii)', [Math.round(x), Math.round(y)]),
            null,
            DBUS_CALL_TIMEOUT_MS,
            op.cancellable
        );
    }

    async _invokeDBusMenuOpen(snap, op, context, timestamp) {
        const {menuPath} = snap;
        if (!menuPath || menuPath === '/NO_DBUSMENU')
            return false;

        // Best-effort AboutToShow so dynamic menus (e.g. Qt/Tauri) refresh current item IDs.
        try {
            await dbusCallAsync(
                snap.busName,
                menuPath,
                DBUSMENU_INTERFACE,
                'AboutToShow',
                new GLib.Variant('(i)', [0]),
                null,
                ABOUT_TO_SHOW_TIMEOUT_MS,
                op.cancellable
            );
        } catch (err) {
            if (isCancelledError(err))
                throw err;
        }

        let layoutVariant;
        try {
            // recursionDepth = 2 populates child[2] so submenus lacking children-display='submenu'
            // are still accurately detected and skipped.
            layoutVariant = await dbusCallAsync(
                snap.busName,
                menuPath,
                DBUSMENU_INTERFACE,
                'GetLayout',
                new GLib.Variant('(iias)', [0, 2, []]),
                null,
                DBUS_CALL_TIMEOUT_MS,
                op.cancellable
            );
        } catch (err) {
            if (isCancelledError(err))
                throw err;
            return false;
        }

        const items = parseDBusMenuTopLevelItems(layoutVariant);
        const chosen = pickOpenMenuItem(items, context);
        if (!chosen)
            return false;

        await this._provideActivationToken(snap, op, timestamp);

        const uintTs = typeof timestamp === 'number' && timestamp > 0 ? (timestamp >>> 0) : 0;
        await dbusCallAsync(
            snap.busName,
            menuPath,
            DBUSMENU_INTERFACE,
            'Event',
            new GLib.Variant('(isvu)', [
                chosen.id,
                'clicked',
                new GLib.Variant('i', 0),
                uintTs,
            ]),
            null,
            DBUS_CALL_TIMEOUT_MS,
            op.cancellable
        );
        return true;
    }

    async _activateIndicatorWindow(entry, snap, x, y, timestamp) {
        if (!this._enabled || !snap?.busName)
            return;

        const label = snap.indicatorId || snap.busName;
        const op = this._createActivationOp(entry);
        const {cancellable} = op;

        const context = await this._resolveIndicatorContext(snap, cancellable);
        if (!this._enabled || op.cancelled)
            return;

        // Stage 1: Existing NORMAL window -> compositor activates immediately, never hiding it.
        const existingWin = this._findMatchingWindow(context);
        if (existingWin) {
            this._activateMetaWindow(existingWin, timestamp);
            op.finish({consumedToken: true});
            return;
        }

        // Stage 2: Closed to tray (0 NORMAL windows) -> watch window-created + map and wake via D-Bus.
        const tracker = Shell.WindowTracker.get_default();
        let claimedWindow = null;
        let windowOpened = false;
        let windowMapped = false;
        let fallbackTimerId = 0;

        const activateMappedWindow = win => {
            if (windowMapped || op.cancelled || !this._enabled || !win)
                return;
            windowMapped = true;
            windowOpened = true;
            op.removeTimeout(fallbackTimerId);
            fallbackTimerId = 0;
            op.clearPendingToken(true);

            op.addIdle(() => {
                this._activateMetaWindow(win, global.get_current_time());
                op.finish({consumedToken: true});
            });
        };

        const tryClaimWindow = (win, alreadyMapped) => {
            if (windowMapped || op.cancelled || !this._enabled || !win)
                return false;
            if (claimedWindow && claimedWindow !== win)
                return false;

            const desc = this._describeMetaWindow(win, tracker);
            if (!desc || !pickBestWindow([desc], context))
                return false;

            claimedWindow = win;
            windowOpened = true;
            op.removeTimeout(fallbackTimerId);
            fallbackTimerId = 0;

            op.connectObject(win, 'unmanaged', () => {
                if (claimedWindow === win)
                    claimedWindow = null;
            });

            const isMapped = alreadyMapped || Boolean(
                win.get_compositor_private?.() &&
                win.showing_on_its_workspace?.() &&
                win.get_workspace?.()
            );
            if (isMapped)
                activateMappedWindow(win);

            return true;
        };

        op.connectDisplay('window-created', (_display, win) => {
            if (tryClaimWindow(win, false))
                return;
            // Some clients set wm_class slightly after initial window-created emission.
            if (win?.get_window_type?.() === Meta.WindowType.NORMAL) {
                op.connectObject(win, 'notify::wm-class', () => {
                    tryClaimWindow(win, false);
                });
            }
        });

        op.connectWindowManager('map', (_wm, actor) => {
            const win = actor?.meta_window;
            if (!win)
                return;
            if (claimedWindow === win) {
                activateMappedWindow(win);
                return;
            }
            tryClaimWindow(win, true);
        });

        // Hard upper bound for the window-created/map watcher so signals never linger.
        op.addTimeout(WINDOW_WATCH_TIMEOUT_MS, () => {
            if (!windowMapped && claimedWindow && claimedWindow.get_workspace?.())
                this._activateMetaWindow(claimedWindow, global.get_current_time());
            op.finish({consumedToken: windowMapped});
        });

        const runMenuFallback = async () => {
            if (windowOpened || windowMapped || op.cancelled || !this._enabled)
                return;

            // Re-check all windows once before sending a fallback DBusMenu click.
            const appeared = this._findMatchingWindow(context);
            if (appeared) {
                tryClaimWindow(appeared, Boolean(appeared.get_compositor_private?.()));
                return;
            }

            try {
                const triggered = await this._invokeDBusMenuOpen(
                    snap,
                    op,
                    context,
                    global.get_current_time()
                );
                if (!triggered && !windowOpened && !windowMapped && !op.cancelled)
                    op.finish({consumedToken: false});
            } catch (err) {
                if (!isCancelledError(err))
                    logError(err, `tray-double-click: DBusMenu fallback failed for ${label}`);
                if (!windowOpened && !windowMapped && !op.cancelled)
                    op.finish({consumedToken: false});
            }
        };

        if (snap.supportsActivation === false) {
            await runMenuFallback();
            return;
        }

        let activateFailed = false;
        try {
            await this._invokeSniActivate(snap, op, x, y, timestamp);
        } catch (err) {
            if (isCancelledError(err))
                return;
            activateFailed = true;
        }

        if (windowOpened || windowMapped || op.cancelled || !this._enabled)
            return;

        if (activateFailed) {
            await runMenuFallback();
            return;
        }

        // Wait briefly for SNI Activate to spawn/map a window; if the app ignores Activate
        // (e.g. Clash Verge with tray_event: null, or Linux WeChat), fall back to DBusMenu.
        fallbackTimerId = op.addTimeout(ACTIVATE_FALLBACK_DELAY_MS, () => {
            fallbackTimerId = 0;
            runMenuFallback().catch(err => {
                if (!isCancelledError(err))
                    logError(err, `tray-double-click: fallback error for ${label}`);
            });
        });
    }
}
