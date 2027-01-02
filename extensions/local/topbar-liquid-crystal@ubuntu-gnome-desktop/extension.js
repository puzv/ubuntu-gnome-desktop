// SPDX-License-Identifier: MIT
// Top-Bar Liquid Crystal & Flowing Underline for GNOME Shell 50.
// Responsibilities:
// 1. 3-island Blur my Shell v81 Prism Liquid opt-in on Main.panel._leftBox/_centerBox/_rightBox.
// 2. Hardware-vsynced, unified pale-white flowing luminous underline overlay with 4-part fluid physics
//    and zero idle CPU/GPU wakeups.

'use strict';

import Cairo from 'cairo';
import Clutter from 'gi://Clutter';
import GObject from 'gi://GObject';
import Meta from 'gi://Meta';
import St from 'gi://St';

import * as Main from 'resource:///org/gnome/shell/ui/main.js';
import {Extension} from 'resource:///org/gnome/shell/extensions/extension.js';

const BMS_EXTENSION_UUID = 'blur-my-shell@aunetx';
const BMS_OPT_IN_CLASS = 'bms-popup-blur-target';
const BMS_INSTANT_REDRAW_CLASS = 'bms-redraw-blur-instant';
const PANEL_FLOW_READY_CLASS = 'topbar-flow-ready';
const ISLAND_EMPTY_CLASS = 'topbar-island-empty';

const EXCLUDED_BUTTON_CLASSES = [
    'screen-recording-indicator',
    'screen-sharing-indicator',
];

const ISLAND_KEYS = ['left', 'center', 'right'];

// Unified pale-white palette ONLY: rgb(248, 250, 252) -> rgb(255, 255, 255)
const PALE_R = 248 / 255;
const PALE_G = 250 / 255;
const PALE_B = 252 / 255;
const WHITE_R = 1.0;
const WHITE_G = 1.0;
const WHITE_B = 1.0;

// 4-part fluid underline physics constants
const TAU_UNFURL = 0.052;
const TAU_LEAD = 0.048;
const TAU_TRAIL = 0.082;
const TAU_CHECKED_MIX = 0.075;
const TAU_ALPHA_IN = 0.048;
const TAU_DISSOLVE = 0.048;
const TAU_ANCHOR = 0.055;
const SHIMMER_PERIOD_S = 2.25;
const SHIMMER_ACTIVE_FRAC = 0.82;
const SHIMMER_HALF_WIDTH = 0.28;
const ALPHA_EPSILON = 0.005;
const COLD_ENTRY_ALPHA = 0.02;
const GRADIENT_SEGMENTS = 16;

function clamp(value, min, max) {
    return Math.max(min, Math.min(max, value));
}

function smoothstep(edge0, edge1, x) {
    const t = clamp((x - edge0) / (edge1 - edge0), 0.0, 1.0);
    return t * t * (3.0 - 2.0 * t);
}

function damp(current, target, tau, dt) {
    if (tau <= 0)
        return target;
    const factor = 1.0 - Math.exp(-dt / tau);
    return current + (target - current) * factor;
}

function roundedPillPath(cr, x, y, w, h, radius) {
    if (w <= 0 || h <= 0)
        return;
    const r = Math.min(radius, w * 0.5, h * 0.5);
    cr.newSubPath();
    cr.arc(x + w - r, y + r, r, -Math.PI * 0.5, 0);
    cr.arc(x + w - r, y + h - r, r, 0, Math.PI * 0.5);
    cr.arc(x + r, y + h - r, r, Math.PI * 0.5, Math.PI);
    cr.arc(x + r, y + r, r, Math.PI, Math.PI * 1.5);
    cr.closePath();
}

function safeDisconnect(obj, sigId) {
    if (!obj || !sigId)
        return;
    try {
        obj.disconnect(sigId);
    } catch (_e) {
        // Object already disposed during shell or extension teardown
    }
}

function createIslandState() {
    return {
        beamLeft: 0,
        beamRight: 0,
        beamAlpha: 0,
        beamCheckedMix: 0,
        shimmerPhase: 0.08,
        glideVel: 0,
        unfurling: false,
        dissolveLeft: 0,
        dissolveRight: 0,
        wasActive: false,
        lastTargetBtn: null,
        anchorLeft: 0,
        anchorRight: 0,
        anchorAlpha: 0,
    };
}

const LuminousUnderlineOverlay = GObject.registerClass(
class LuminousUnderlineOverlay extends St.DrawingArea {
    _init(islands) {
        super._init({
            name: 'topbar-luminous-underline-overlay',
            reactive: false,
            can_focus: false,
            visible: false,
        });

        this._destroyed = false;
        this._islands = islands;
        this._panelBox = Main.layoutManager.panelBox;
        this._externalSigs = [];
        this._states = {};
        this._tracked = {};

        for (const key of ISLAND_KEYS) {
            this._states[key] = createIslandState();
            this._tracked[key] = {
                containers: new Map(),
                buttons: new Map(),
            };
        }

        // Bind exact geometry to panelBox and sit immediately above panelBox (below popovers/dialogs)
        this._bindConstraint = new Clutter.BindConstraint({
            source: this._panelBox,
            coordinate: Clutter.BindCoordinate.ALL,
        });
        this.add_constraint(this._bindConstraint);
        Main.uiGroup.add_child(this);
        this.opacity = this._panelBox.opacity;
        this._restackAbovePanel();

        // Sync visibility, opacity, and geometry with Main.layoutManager.panelBox
        this._connectExternal(this._panelBox, 'notify::visible', () => this._onPanelBoxChanged());
        this._connectExternal(this._panelBox, 'notify::mapped', () => this._onPanelBoxChanged());
        this._connectExternal(this._panelBox, 'notify::opacity', () => {
            if (!this._destroyed)
                this.opacity = this._panelBox.opacity;
        });
        this._connectExternal(this._panelBox, 'notify::allocation', () => {
            if (!this._destroyed && this.visible)
                this.queue_repaint();
        });

        // Track Overview transitions for Activities button (#panelActivities)
        if (Main.overview) {
            this._connectExternal(Main.overview, 'showing', () => this._onStateChanged());
            this._connectExternal(Main.overview, 'hiding', () => this._onStateChanged());
            this._connectExternal(Main.overview, 'hidden', () => this._onStateChanged());
        }

        // Respect GNOME Reduce Motion / enable-animations setting live
        const stSettings = St.Settings.get();
        if (stSettings)
            this._connectExternal(stSettings, 'notify::enable-animations', () => this._onStateChanged());

        // Single compositor-vsynced timeline; stopped immediately when all 3 islands are idle
        this._timeline = new Clutter.Timeline({
            actor: this,
            duration: 5000,
            repeat_count: -1,
        });
        this._timelineSigId = this._timeline.connect('new-frame', timeline => {
            this._onFrame(timeline.get_delta());
        });

        // Ensure teardown runs on both JS destroy() and C-level clutter_actor_destroy()
        this.connect('destroy', () => this._cleanup());

        // Recursively discover and track all .panel-button widgets in all 3 islands
        for (const key of ISLAND_KEYS) {
            const box = this._islands[key];
            if (box)
                this._trackSubtree(key, box);
        }

        this._onStateChanged();
    }

    _connectExternal(obj, signal, callback) {
        if (!obj || typeof obj.connect !== 'function')
            return;
        const id = obj.connect(signal, callback);
        this._externalSigs.push([obj, id]);
    }

    _restackAbovePanel() {
        if (this._destroyed)
            return;
        if (this.get_parent() !== Main.uiGroup || this._panelBox.get_parent() !== Main.uiGroup)
            return;
        if (this._panelBox.get_next_sibling() !== this)
            Main.uiGroup.set_child_above_sibling(this, this._panelBox);
    }

    _isPanelButton(actor) {
        return actor instanceof St.Widget && actor.has_style_class_name('panel-button');
    }

    _isExcludedButton(actor) {
        if (!(actor instanceof St.Widget))
            return true;
        return EXCLUDED_BUTTON_CLASSES.some(cls => actor.has_style_class_name(cls));
    }

    _trackSubtree(islandKey, actor) {
        if (this._destroyed || !actor)
            return;

        const bucket = this._tracked[islandKey];
        if (!bucket)
            return;

        if (this._isPanelButton(actor)) {
            this._untrackContainerOnly(islandKey, actor);
            if (!this._isExcludedButton(actor))
                this._trackButton(islandKey, actor);
            else
                this._untrackButtonOnly(islandKey, actor);
            return;
        }

        this._untrackButtonOnly(islandKey, actor);
        this._trackContainer(islandKey, actor);

        const children = typeof actor.get_children === 'function' ? actor.get_children() : [];
        for (const child of children)
            this._trackSubtree(islandKey, child);
    }

    _untrackSubtree(islandKey, actor) {
        if (!actor)
            return;

        this._untrackButtonOnly(islandKey, actor);
        this._untrackContainerOnly(islandKey, actor);

        const children = typeof actor.get_children === 'function' ? actor.get_children() : [];
        for (const child of children)
            this._untrackSubtree(islandKey, child);
    }

    _trackContainer(islandKey, actor) {
        const bucket = this._tracked[islandKey];
        if (bucket.containers.has(actor))
            return;

        const sigs = [];
        sigs.push(actor.connect('child-added', (_parent, child) => {
            if (this._destroyed)
                return;
            this._trackSubtree(islandKey, child);
            this._onStateChanged();
        }));
        sigs.push(actor.connect('child-removed', (_parent, child) => {
            if (this._destroyed)
                return;
            this._untrackSubtree(islandKey, child);
            this._onStateChanged();
        }));
        if (actor instanceof St.Widget) {
            sigs.push(actor.connect('notify::style-class', () => {
                if (this._destroyed)
                    return;
                if (this._isPanelButton(actor)) {
                    this._trackSubtree(islandKey, actor);
                    this._onStateChanged();
                }
            }));
        }
        sigs.push(actor.connect('destroy', () => {
            bucket.containers.delete(actor);
            if (!this._destroyed)
                this._onStateChanged();
        }));

        bucket.containers.set(actor, sigs);
    }

    _untrackContainerOnly(islandKey, actor) {
        const bucket = this._tracked[islandKey];
        const sigs = bucket.containers.get(actor);
        if (!sigs)
            return;
        bucket.containers.delete(actor);
        for (const id of sigs)
            safeDisconnect(actor, id);
    }

    _trackButton(islandKey, btn) {
        const bucket = this._tracked[islandKey];
        if (bucket.buttons.has(btn)) {
            this._ensureMenuTracked(btn, bucket.buttons.get(btn));
            return;
        }

        const entry = {
            actorSigs: [],
            menu: null,
            menuSig: 0,
        };

        entry.actorSigs.push(btn.connect('notify::pseudo-class', () => this._onStateChanged()));
        entry.actorSigs.push(btn.connect('notify::visible', () => this._onStateChanged()));
        entry.actorSigs.push(btn.connect('notify::mapped', () => this._onStateChanged()));
        entry.actorSigs.push(btn.connect('notify::allocation', () => {
            if (!this._destroyed && (this.visible || this._isButtonActiveOrHovered(btn, islandKey)))
                this._onStateChanged();
        }));
        entry.actorSigs.push(btn.connect('notify::style-class', () => {
            if (this._destroyed)
                return;
            if (!this._isPanelButton(btn) || this._isExcludedButton(btn)) {
                this._trackSubtree(islandKey, btn);
                this._onStateChanged();
            }
        }));
        entry.actorSigs.push(btn.connect('destroy', () => {
            if (entry.menu && entry.menuSig)
                safeDisconnect(entry.menu, entry.menuSig);
            entry.menu = null;
            entry.menuSig = 0;
            bucket.buttons.delete(btn);
            const st = this._states[islandKey];
            if (st && st.lastTargetBtn === btn)
                st.lastTargetBtn = null;
            if (!this._destroyed)
                this._onStateChanged();
        }));

        bucket.buttons.set(btn, entry);
        this._ensureMenuTracked(btn, entry);
    }

    _ensureMenuTracked(btn, entry) {
        const menu = btn?.menu ?? null;
        if (entry.menu === menu)
            return;

        if (entry.menu && entry.menuSig)
            safeDisconnect(entry.menu, entry.menuSig);
        entry.menu = null;
        entry.menuSig = 0;

        if (menu && typeof menu.connect === 'function') {
            entry.menu = menu;
            entry.menuSig = menu.connect('open-state-changed', () => this._onStateChanged());
        }
    }

    _untrackButtonOnly(islandKey, btn) {
        const bucket = this._tracked[islandKey];
        const entry = bucket.buttons.get(btn);
        if (!entry)
            return;
        bucket.buttons.delete(btn);

        for (const id of entry.actorSigs)
            safeDisconnect(btn, id);
        if (entry.menu && entry.menuSig)
            safeDisconnect(entry.menu, entry.menuSig);

        const st = this._states[islandKey];
        if (st && st.lastTargetBtn === btn)
            st.lastTargetBtn = null;
    }

    _isSelected(btn, islandKey) {
        if (!btn || !btn.visible || !btn.mapped || this._isExcludedButton(btn))
            return false;
        return (
            btn.has_style_pseudo_class('active') ||
            btn.has_style_pseudo_class('checked') ||
            Boolean(btn.menu?.isOpen) ||
            (islandKey === 'left' && btn.name === 'panelActivities' && Boolean(Main.overview?.visible))
        );
    }

    _isHovered(btn) {
        if (!btn || !btn.visible || !btn.mapped || this._isExcludedButton(btn))
            return false;
        return btn.has_style_pseudo_class('hover');
    }

    _isButtonActiveOrHovered(btn, islandKey) {
        return this._isHovered(btn) || this._isSelected(btn, islandKey);
    }

    _resolveIslandTargets(islandKey) {
        const bucket = this._tracked[islandKey];
        let hoveredBtn = null;
        let selectedBtn = null;

        for (const [btn, entry] of bucket.buttons.entries()) {
            this._ensureMenuTracked(btn, entry);
            if (!btn.visible || !btn.mapped || this._isExcludedButton(btn))
                continue;
            if (!hoveredBtn && this._isHovered(btn))
                hoveredBtn = btn;
            if (this._isSelected(btn, islandKey)) {
                if (!selectedBtn || (btn.menu?.isOpen && !selectedBtn.menu?.isOpen))
                    selectedBtn = btn;
            }
        }

        const primaryBtn = hoveredBtn ?? selectedBtn;
        const primaryIsChecked = Boolean(primaryBtn && primaryBtn === selectedBtn);
        const anchorBtn = (hoveredBtn && selectedBtn && hoveredBtn !== selectedBtn)
            ? selectedBtn
            : null;

        return {primaryBtn, primaryIsChecked, anchorBtn};
    }

    _computeButtonSpan(islandKey, btn, isSelectedTarget, overlayX) {
        if (!btn || !btn.visible || !btn.mapped)
            return null;

        const island = this._islands[islandKey];
        if (!island || !island.visible || !island.mapped)
            return null;

        const [rawIx] = island.get_transformed_position();
        const [islandW, islandH] = island.get_transformed_size();
        const [rawBx] = btn.get_transformed_position();
        const [btnW, btnH] = btn.get_transformed_size();

        if (islandW <= 2 || islandH <= 2 || btnW <= 1 || btnH <= 1)
            return null;

        const islandX = rawIx - overlayX;
        const btnX = rawBx - overlayX;

        const pillRadius = islandH * 0.5;
        const rimSafe = Math.max(8, pillRadius * 0.54);
        const btnInset = btnW > 36 ? (isSelectedTarget ? 4 : 5.5) : 2.5;
        const minW = Math.min(btnW, 12);

        let tLeft = btnX + btnInset;
        let tRight = btnX + btnW - btnInset;
        if (tRight - tLeft < minW) {
            const mid = btnX + btnW * 0.5;
            tLeft = mid - minW * 0.5;
            tRight = mid + minW * 0.5;
        }

        const safeLeft = islandX + rimSafe;
        const safeRight = islandX + islandW - rimSafe;
        const safeSpan = safeRight - safeLeft;

        if (safeSpan >= 4) {
            tLeft = clamp(tLeft, safeLeft, safeRight);
            tRight = clamp(tRight, safeLeft, safeRight);
            const targetMin = Math.min(minW, safeSpan);
            if (tRight - tLeft < targetMin) {
                const half = targetMin * 0.5;
                const mid = clamp(btnX + btnW * 0.5, safeLeft + half, safeRight - half);
                tLeft = mid - half;
                tRight = mid + half;
            }
        } else {
            const pad = Math.min(2, islandW * 0.25);
            const fallbackLeft = islandX + pad;
            const fallbackRight = islandX + islandW - pad;
            tLeft = clamp(tLeft, fallbackLeft, fallbackRight);
            tRight = clamp(tRight, tLeft + 1, fallbackRight);
        }

        if (tRight <= tLeft)
            return null;

        return {left: tLeft, right: tRight};
    }

    _onPanelBoxChanged() {
        if (this._destroyed)
            return;

        if (!this._panelBox.visible || !this._panelBox.mapped) {
            if (this._timeline.is_playing())
                this._timeline.stop();
            if (this.visible)
                this.hide();
            return;
        }

        this.opacity = this._panelBox.opacity;
        this._restackAbovePanel();
        this._onStateChanged();
    }

    _onStateChanged() {
        if (this._destroyed)
            return;

        if (!this._panelBox.visible || !this._panelBox.mapped) {
            if (this._timeline.is_playing())
                this._timeline.stop();
            if (this.visible)
                this.hide();
            return;
        }

        const animEnabled = Boolean(St.Settings.get()?.enable_animations ?? true);
        const [overlayX] = this._panelBox.get_transformed_position();

        if (!animEnabled) {
            if (this._timeline.is_playing())
                this._timeline.stop();

            let anyVisible = false;
            for (const key of ISLAND_KEYS) {
                const st = this._states[key];
                const {primaryBtn, primaryIsChecked, anchorBtn} = this._resolveIslandTargets(key);
                const targetSpan = this._computeButtonSpan(key, primaryBtn, primaryIsChecked, overlayX);
                const anchorSpan = this._computeButtonSpan(key, anchorBtn, true, overlayX);

                if (targetSpan) {
                    st.beamLeft = targetSpan.left;
                    st.beamRight = targetSpan.right;
                    st.beamAlpha = 1.0;
                    st.beamCheckedMix = primaryIsChecked ? 1.0 : 0.0;
                    st.shimmerPhase = 0.90;
                    st.glideVel = 0;
                    st.unfurling = false;
                    st.wasActive = true;
                    st.lastTargetBtn = primaryBtn;
                    anyVisible = true;
                } else {
                    st.beamAlpha = 0;
                    st.glideVel = 0;
                    st.unfurling = false;
                    st.wasActive = false;
                    st.lastTargetBtn = null;
                }

                if (anchorSpan) {
                    st.anchorLeft = anchorSpan.left;
                    st.anchorRight = anchorSpan.right;
                    st.anchorAlpha = 1.0;
                    anyVisible = true;
                } else {
                    st.anchorAlpha = 0;
                }
            }

            if (anyVisible) {
                this._restackAbovePanel();
                if (!this.visible)
                    this.show();
                this.queue_repaint();
            } else if (this.visible) {
                this.hide();
            }
            return;
        }

        let needsRunning = false;
        for (const key of ISLAND_KEYS) {
            const st = this._states[key];
            const {primaryBtn, anchorBtn} = this._resolveIslandTargets(key);
            if (primaryBtn || anchorBtn || st.beamAlpha > ALPHA_EPSILON || st.anchorAlpha > ALPHA_EPSILON) {
                needsRunning = true;
                break;
            }
        }

        if (needsRunning) {
            this._restackAbovePanel();
            if (!this.visible)
                this.show();
            if (!this._timeline.is_playing())
                this._timeline.start();
            this.queue_repaint();
        } else {
            if (this._timeline.is_playing())
                this._timeline.stop();
            if (this.visible)
                this.hide();
        }
    }

    _onFrame(deltaMs) {
        if (this._destroyed)
            return;

        if (!this._panelBox.visible || !this._panelBox.mapped) {
            if (this._timeline.is_playing())
                this._timeline.stop();
            if (this.visible)
                this.hide();
            return;
        }

        if (!St.Settings.get()?.enable_animations) {
            this._onStateChanged();
            return;
        }

        const dt = clamp(deltaMs, 1, 50) / 1000;
        const [overlayX] = this._panelBox.get_transformed_position();
        let anyActiveOrVisible = false;

        for (const key of ISLAND_KEYS) {
            const st = this._states[key];
            const {primaryBtn, primaryIsChecked, anchorBtn} = this._resolveIslandTargets(key);
            const targetSpan = this._computeButtonSpan(key, primaryBtn, primaryIsChecked, overlayX);
            const anchorSpan = this._computeButtonSpan(key, anchorBtn, true, overlayX);

            if (targetSpan) {
                const targetMid = (targetSpan.left + targetSpan.right) * 0.5;
                const targetWidth = targetSpan.right - targetSpan.left;

                if (st.beamAlpha < COLD_ENTRY_ALPHA) {
                    // 1) Center-Out Unfurl from 22% midpoint seed with fresh shimmer sweep
                    st.beamLeft = targetMid - targetWidth * 0.11;
                    st.beamRight = targetMid + targetWidth * 0.11;
                    st.beamCheckedMix = primaryIsChecked ? 1.0 : 0.0;
                    st.shimmerPhase = 0.08;
                    st.glideVel = 0;
                    st.unfurling = true;
                } else if (st.lastTargetBtn !== primaryBtn) {
                    // Switching buttons mid-flight enters asymmetric liquid glide immediately
                    st.unfurling = false;
                }

                const prevMid = (st.beamLeft + st.beamRight) * 0.5;

                if (st.unfurling) {
                    st.beamLeft = damp(st.beamLeft, targetSpan.left, TAU_UNFURL, dt);
                    st.beamRight = damp(st.beamRight, targetSpan.right, TAU_UNFURL, dt);
                    if (Math.abs(st.beamLeft - targetSpan.left) < 0.5 &&
                        Math.abs(st.beamRight - targetSpan.right) < 0.5)
                        st.unfurling = false;
                } else {
                    // 2) Asymmetric Liquid Cross-Item Glide & Stretch (lead 48ms, trail 82ms)
                    const deltaMid = targetMid - prevMid;
                    let tauLeft = TAU_UNFURL;
                    let tauRight = TAU_UNFURL;

                    if (deltaMid > 0.5 || (Math.abs(deltaMid) <= 0.5 && targetSpan.right > st.beamRight + 0.5)) {
                        tauRight = TAU_LEAD;
                        tauLeft = TAU_TRAIL;
                    } else if (deltaMid < -0.5 || (Math.abs(deltaMid) <= 0.5 && targetSpan.left < st.beamLeft - 0.5)) {
                        tauLeft = TAU_LEAD;
                        tauRight = TAU_TRAIL;
                    }

                    st.beamLeft = damp(st.beamLeft, targetSpan.left, tauLeft, dt);
                    st.beamRight = damp(st.beamRight, targetSpan.right, tauRight, dt);
                }

                if (Math.abs(st.beamLeft - targetSpan.left) < 0.05)
                    st.beamLeft = targetSpan.left;
                if (Math.abs(st.beamRight - targetSpan.right) < 0.05)
                    st.beamRight = targetSpan.right;

                const newMid = (st.beamLeft + st.beamRight) * 0.5;
                const instVel = (newMid - prevMid) / dt;
                st.glideVel = damp(st.glideVel, instVel, 0.06, dt);

                st.beamAlpha = damp(st.beamAlpha, 1.0, TAU_ALPHA_IN, dt);
                if (st.beamAlpha > 0.998)
                    st.beamAlpha = 1.0;

                st.beamCheckedMix = damp(st.beamCheckedMix, primaryIsChecked ? 1.0 : 0.0, TAU_CHECKED_MIX, dt);

                // 3) Traveling Pearlescent Silk Shimmer
                st.shimmerPhase = (st.shimmerPhase + dt / SHIMMER_PERIOD_S) % 1.0;
                st.wasActive = true;
                st.lastTargetBtn = primaryBtn;
                anyActiveOrVisible = true;
            } else {
                // 4) Center-In Dissolve (25% inward toward midpoint while damping alpha -> 0)
                if (st.wasActive) {
                    const mid = (st.beamLeft + st.beamRight) * 0.5;
                    const halfSpan = (st.beamRight - st.beamLeft) * 0.5;
                    st.dissolveLeft = mid - halfSpan * 0.75;
                    st.dissolveRight = mid + halfSpan * 0.75;
                    st.wasActive = false;
                }

                st.unfurling = false;
                st.lastTargetBtn = null;
                st.glideVel = damp(st.glideVel, 0, 0.05, dt);

                if (st.beamAlpha > ALPHA_EPSILON) {
                    st.beamLeft = damp(st.beamLeft, st.dissolveLeft, TAU_DISSOLVE, dt);
                    st.beamRight = damp(st.beamRight, st.dissolveRight, TAU_DISSOLVE, dt);
                    st.beamAlpha = damp(st.beamAlpha, 0.0, TAU_DISSOLVE, dt);
                    if (st.beamAlpha <= ALPHA_EPSILON)
                        st.beamAlpha = 0;
                    else
                        anyActiveOrVisible = true;
                } else {
                    st.beamAlpha = 0;
                }
            }

            // Secondary calm resting anchor (when checked button differs from hovered button)
            if (anchorSpan) {
                if (st.anchorAlpha < 0.01) {
                    st.anchorLeft = anchorSpan.left;
                    st.anchorRight = anchorSpan.right;
                } else {
                    st.anchorLeft = damp(st.anchorLeft, anchorSpan.left, TAU_ANCHOR, dt);
                    st.anchorRight = damp(st.anchorRight, anchorSpan.right, TAU_ANCHOR, dt);
                }
                st.anchorAlpha = damp(st.anchorAlpha, 1.0, TAU_ANCHOR, dt);
                if (st.anchorAlpha > 0.998)
                    st.anchorAlpha = 1.0;
                anyActiveOrVisible = true;
            } else if (st.anchorAlpha > ALPHA_EPSILON) {
                st.anchorAlpha = damp(st.anchorAlpha, 0.0, TAU_DISSOLVE, dt);
                if (st.anchorAlpha <= ALPHA_EPSILON)
                    st.anchorAlpha = 0;
                else
                    anyActiveOrVisible = true;
            } else {
                st.anchorAlpha = 0;
            }
        }

        if (!anyActiveOrVisible) {
            if (this._timeline.is_playing())
                this._timeline.stop();
            if (this.visible)
                this.hide();
            return;
        }

        this.queue_repaint();
    }

    _paintRestingAnchor(cr, left, right, iy, ih, sy, alpha) {
        const width = right - left;
        if (width <= 1.0 || alpha <= ALPHA_EPSILON)
            return;

        const lineH = 1.8 * sy;
        const lineY = iy + ih - 2.15 * sy;
        const peakAlpha = 0.34 * alpha;

        const grad = new Cairo.LinearGradient(left, 0, right, 0);
        grad.addColorStopRGBA(0.0, PALE_R, PALE_G, PALE_B, 0.0);
        grad.addColorStopRGBA(0.16, PALE_R, PALE_G, PALE_B, peakAlpha);
        grad.addColorStopRGBA(0.84, PALE_R, PALE_G, PALE_B, peakAlpha);
        grad.addColorStopRGBA(1.0, PALE_R, PALE_G, PALE_B, 0.0);

        roundedPillPath(cr, left, lineY, width, lineH, lineH * 0.5);
        cr.setSource(grad);
        cr.fill();
    }

    _paintFlowingBeam(cr, left, right, iy, ih, sx, sy, st) {
        const width = right - left;
        if (width <= 1.0 || st.beamAlpha <= ALPHA_EPSILON)
            return;

        const mix = clamp(st.beamCheckedMix, 0.0, 1.0);
        const baseAlpha = 0.46 + (0.64 - 0.46) * mix;
        const crestAlpha = 0.86 + (0.98 - 0.86) * mix;
        const hazeAlpha = 0.12 + (0.18 - 0.12) * mix;
        const lineH = (2.0 + (2.25 - 2.0) * mix) * sy;
        const lineY = iy + ih - 2.3 * sy;

        // Layer 1: Upward bottom-rim crystal haze (4.5px vertical fade + feathered horizontal mask)
        const hazePad = 4.0 * sx;
        const hazeLeft = left - hazePad;
        const hazeRight = right + hazePad;
        const hazeH = 4.5 * sy;
        const hazeBottom = iy + ih;
        const hazeTop = hazeBottom - hazeH;

        cr.save();
        cr.rectangle(hazeLeft, hazeTop, hazeRight - hazeLeft, hazeH);
        cr.clip();

        const vGrad = new Cairo.LinearGradient(0, hazeTop, 0, hazeBottom);
        vGrad.addColorStopRGBA(0.0, PALE_R, PALE_G, PALE_B, 0.0);
        vGrad.addColorStopRGBA(0.45, PALE_R, PALE_G, PALE_B, hazeAlpha * st.beamAlpha * 0.36);
        vGrad.addColorStopRGBA(1.0, PALE_R, PALE_G, PALE_B, hazeAlpha * st.beamAlpha);

        const hMask = new Cairo.LinearGradient(hazeLeft, 0, hazeRight, 0);
        hMask.addColorStopRGBA(0.0, WHITE_R, WHITE_G, WHITE_B, 0.0);
        hMask.addColorStopRGBA(0.20, WHITE_R, WHITE_G, WHITE_B, 1.0);
        hMask.addColorStopRGBA(0.80, WHITE_R, WHITE_G, WHITE_B, 1.0);
        hMask.addColorStopRGBA(1.0, WHITE_R, WHITE_G, WHITE_B, 0.0);

        cr.setSource(vGrad);
        cr.mask(hMask);
        cr.restore();

        // Layer 2: Tapered pale-white beam + traveling pearlescent silk crest + 1px specular core
        const inActiveTravel = st.shimmerPhase <= SHIMMER_ACTIVE_FRAC;
        const velNudge = clamp(st.glideVel / 900, -0.18, 0.18);
        const waveCenter = inActiveTravel
            ? (-0.30 + 1.60 * (st.shimmerPhase / SHIMMER_ACTIVE_FRAC) + velNudge)
            : 2.0;

        const glideMag = clamp(Math.abs(st.glideVel) / 600, 0.0, 1.0);
        const leadCenter = st.glideVel >= 0 ? 0.78 : 0.22;

        const beamGrad = new Cairo.LinearGradient(left, 0, right, 0);
        const coreGrad = new Cairo.LinearGradient(left, 0, right, 0);

        for (let i = 0; i <= GRADIENT_SEGMENTS; i++) {
            const s = i / GRADIENT_SEGMENTS;
            const taper = smoothstep(0.0, 0.15, s) * smoothstep(0.0, 0.15, 1.0 - s);

            let bell = 0.0;
            if (inActiveTravel) {
                const dist = Math.min(1.0, Math.abs(s - waveCenter) / SHIMMER_HALF_WIDTH);
                bell = 0.5 + 0.5 * Math.cos(Math.PI * dist);
            }

            if (glideMag > 0.04) {
                const leadDist = Math.min(1.0, Math.abs(s - leadCenter) / 0.34);
                const leadBell = (0.5 + 0.5 * Math.cos(Math.PI * leadDist)) * glideMag * 0.55;
                if (leadBell > bell)
                    bell = leadBell;
            }

            const r = PALE_R + (WHITE_R - PALE_R) * bell;
            const g = PALE_G + (WHITE_G - PALE_G) * bell;
            const b = PALE_B + (WHITE_B - PALE_B) * bell;
            const alpha = (baseAlpha + (crestAlpha - baseAlpha) * bell) * taper * st.beamAlpha;
            beamGrad.addColorStopRGBA(s, r, g, b, alpha);

            const coreAlpha = (0.14 + 0.74 * bell * bell) * taper * st.beamAlpha;
            coreGrad.addColorStopRGBA(s, WHITE_R, WHITE_G, WHITE_B, coreAlpha);
        }

        roundedPillPath(cr, left, lineY, width, lineH, lineH * 0.5);
        cr.setSource(beamGrad);
        cr.fill();

        const coreH = 1.0 * sy;
        const coreY = lineY + (lineH - coreH) * 0.45;
        roundedPillPath(cr, left, coreY, width, coreH, coreH * 0.5);
        cr.setSource(coreGrad);
        cr.fill();
    }

    vfunc_repaint() {
        const cr = this.get_context();
        try {
            const [surfW, surfH] = this.get_surface_size();
            const [ow, oh] = this.get_transformed_size();
            if (surfW <= 0 || surfH <= 0 || ow <= 0 || oh <= 0)
                return;

            const sx = surfW / ow;
            const sy = surfH / oh;
            const [overlayX, overlayY] = this._panelBox.get_transformed_position();

            cr.setOperator(Cairo.Operator.CLEAR);
            cr.paint();
            cr.setOperator(Cairo.Operator.OVER);

            for (const key of ISLAND_KEYS) {
                const st = this._states[key];
                if (st.beamAlpha <= ALPHA_EPSILON && st.anchorAlpha <= ALPHA_EPSILON)
                    continue;

                const island = this._islands[key];
                if (!island || !island.visible || !island.mapped)
                    continue;

                const [rawIx, rawIy] = island.get_transformed_position();
                const [rawIw, rawIh] = island.get_transformed_size();
                if (rawIw <= 2 || rawIh <= 2)
                    continue;

                const ix = (rawIx - overlayX) * sx;
                const iy = (rawIy - overlayY) * sy;
                const iw = rawIw * sx;
                const ih = rawIh * sy;

                cr.save();
                roundedPillPath(cr, ix, iy, iw, ih, ih * 0.5);
                cr.clip();

                if (st.anchorAlpha > ALPHA_EPSILON && st.anchorRight > st.anchorLeft + 0.5) {
                    this._paintRestingAnchor(
                        cr,
                        st.anchorLeft * sx,
                        st.anchorRight * sx,
                        iy,
                        ih,
                        sy,
                        st.anchorAlpha
                    );
                }

                if (st.beamAlpha > ALPHA_EPSILON && st.beamRight > st.beamLeft + 0.5) {
                    this._paintFlowingBeam(
                        cr,
                        st.beamLeft * sx,
                        st.beamRight * sx,
                        iy,
                        ih,
                        sx,
                        sy,
                        st
                    );
                }

                cr.restore();
            }
        } finally {
            cr.$dispose();
        }
    }

    _cleanup() {
        if (this._destroyed)
            return;
        this._destroyed = true;

        if (this._timeline) {
            this._timeline.stop();
            safeDisconnect(this._timeline, this._timelineSigId);
            this._timelineSigId = 0;
            this._timeline = null;
        }

        for (const [obj, id] of this._externalSigs)
            safeDisconnect(obj, id);
        this._externalSigs = [];

        for (const key of ISLAND_KEYS) {
            const bucket = this._tracked[key];
            if (!bucket)
                continue;

            for (const [btn, entry] of bucket.buttons.entries()) {
                for (const id of entry.actorSigs)
                    safeDisconnect(btn, id);
                if (entry.menu && entry.menuSig)
                    safeDisconnect(entry.menu, entry.menuSig);
            }
            bucket.buttons.clear();

            for (const [actor, sigs] of bucket.containers.entries()) {
                for (const id of sigs)
                    safeDisconnect(actor, id);
            }
            bucket.containers.clear();
        }

        if (this._bindConstraint) {
            try {
                this.remove_constraint(this._bindConstraint);
            } catch (_e) {
                // Constraint already removed
            }
            this._bindConstraint = null;
        }
    }

    destroy() {
        this._cleanup();

        const parent = this.get_parent();
        if (parent)
            parent.remove_child(this);

        super.destroy();
    }
});

export default class TopbarLiquidCrystalExtension extends Extension {
    enable() {
        this._enabled = true;
        this._bmsLaterId = 0;
        this._extMgrSigId = 0;
        this._blurBoxSigs = [];
        this._blurChildSigs = new Map();

        this._islands = {
            left: Main.panel._leftBox,
            center: Main.panel._centerBox,
            right: Main.panel._rightBox,
        };

        // Feature 1: 3-island GPU Prism Liquid opt-in for Blur my Shell v81
        for (const key of ISLAND_KEYS) {
            const box = this._islands[key];
            if (!box)
                continue;
            this._watchIslandBlurBox(box);
        }
        this._syncAllIslandBlurs(true);

        if (Main.extensionManager) {
            this._extMgrSigId = Main.extensionManager.connect(
                'extension-state-changed',
                (_mgr, ext) => {
                    if (!this._enabled || ext?.uuid !== BMS_EXTENSION_UUID)
                        return;
                    this._queueBmsRescanLater();
                }
            );
        }
        this._queueBmsRescanLater();

        // Feature 2: Compositor-vsynced pale-white flowing luminous underline
        Main.panel.add_style_class_name(PANEL_FLOW_READY_CLASS);
        this._overlay = new LuminousUnderlineOverlay(this._islands);
    }

    disable() {
        this._enabled = false;

        if (this._bmsLaterId) {
            global.compositor?.get_laters?.()?.remove(this._bmsLaterId);
            this._bmsLaterId = 0;
        }

        if (this._extMgrSigId) {
            safeDisconnect(Main.extensionManager, this._extMgrSigId);
            this._extMgrSigId = 0;
        }

        if (this._overlay) {
            this._overlay.destroy();
            this._overlay = null;
        }

        Main.panel.remove_style_class_name(PANEL_FLOW_READY_CLASS);

        for (const [box, sigId] of this._blurBoxSigs)
            safeDisconnect(box, sigId);
        this._blurBoxSigs = [];

        for (const [child, entry] of this._blurChildSigs.entries()) {
            for (const sigId of entry.childSigs)
                safeDisconnect(child, sigId);
            if (entry.inner) {
                for (const sigId of entry.innerSigs)
                    safeDisconnect(entry.inner, sigId);
            }
        }
        this._blurChildSigs.clear();

        for (const key of ISLAND_KEYS) {
            const box = this._islands?.[key];
            if (!box)
                continue;
            box.remove_style_class_name(BMS_OPT_IN_CLASS);
            box.remove_style_class_name(BMS_INSTANT_REDRAW_CLASS);
            box.remove_style_class_name(ISLAND_EMPTY_CLASS);
        }

        this._triggerBmsBlur();
        this._islands = null;
    }

    _watchIslandBlurBox(box) {
        for (const child of box.get_children())
            this._watchBlurDirectChild(box, child);

        const addId = box.connect('child-added', (_parent, child) => {
            if (!this._enabled)
                return;
            this._watchBlurDirectChild(box, child);
            this._syncIslandBlur(box, false);
        });
        const remId = box.connect('child-removed', (_parent, child) => {
            if (!this._enabled)
                return;
            this._unwatchBlurDirectChild(child);
            this._syncIslandBlur(box, false);
        });
        this._blurBoxSigs.push([box, addId], [box, remId]);
    }

    _watchBlurDirectChild(box, child) {
        if (!child || this._blurChildSigs.has(child))
            return;

        const entry = {
            childSigs: [],
            inner: null,
            innerSigs: [],
        };

        const syncInner = () => {
            if (entry.inner) {
                for (const sigId of entry.innerSigs)
                    safeDisconnect(entry.inner, sigId);
                entry.inner = null;
                entry.innerSigs = [];
            }
            if (!(child instanceof St.Bin))
                return;
            const inner = child.child;
            if (!inner)
                return;
            entry.inner = inner;
            entry.innerSigs.push(
                inner.connect('notify::visible', () => {
                    if (this._enabled)
                        this._syncIslandBlur(box, false);
                }),
                inner.connect('destroy', () => {
                    if (entry.inner === inner) {
                        entry.inner = null;
                        entry.innerSigs = [];
                    }
                    if (this._enabled)
                        this._syncIslandBlur(box, false);
                })
            );
        };

        entry.childSigs.push(
            child.connect('notify::visible', () => {
                if (this._enabled)
                    this._syncIslandBlur(box, false);
            }),
            child.connect('destroy', () => {
                if (entry.inner) {
                    for (const sigId of entry.innerSigs)
                        safeDisconnect(entry.inner, sigId);
                    entry.inner = null;
                    entry.innerSigs = [];
                }
                this._blurChildSigs.delete(child);
                if (this._enabled)
                    this._syncIslandBlur(box, false);
            })
        );

        if (child instanceof St.Bin) {
            entry.childSigs.push(
                child.connect('notify::child', () => {
                    if (!this._enabled)
                        return;
                    syncInner();
                    this._syncIslandBlur(box, false);
                })
            );
            syncInner();
        }

        this._blurChildSigs.set(child, entry);
    }

    _unwatchBlurDirectChild(child) {
        const entry = this._blurChildSigs.get(child);
        if (!entry)
            return;
        this._blurChildSigs.delete(child);
        for (const sigId of entry.childSigs)
            safeDisconnect(child, sigId);
        if (entry.inner) {
            for (const sigId of entry.innerSigs)
                safeDisconnect(entry.inner, sigId);
            entry.inner = null;
            entry.innerSigs = [];
        }
    }

    _isVisibleIslandChild(child) {
        if (!child || !child.visible)
            return false;
        if (child instanceof St.Bin) {
            const inner = child.child;
            return Boolean(inner && inner.visible);
        }
        return true;
    }

    _syncIslandBlur(box, forceTrigger) {
        if (!box)
            return false;

        const nonEmpty = box.get_children().some(child => this._isVisibleIslandChild(child));
        const hasOptIn = box.has_style_class_name(BMS_OPT_IN_CLASS);
        const hasInstant = box.has_style_class_name(BMS_INSTANT_REDRAW_CLASS);
        const hasEmpty = box.has_style_class_name(ISLAND_EMPTY_CLASS);
        let changed = false;

        if (nonEmpty) {
            if (!hasOptIn) {
                box.add_style_class_name(BMS_OPT_IN_CLASS);
                changed = true;
            }
            if (!hasInstant) {
                box.add_style_class_name(BMS_INSTANT_REDRAW_CLASS);
                changed = true;
            }
            if (hasEmpty)
                box.remove_style_class_name(ISLAND_EMPTY_CLASS);
        } else {
            if (hasOptIn) {
                box.remove_style_class_name(BMS_OPT_IN_CLASS);
                changed = true;
            }
            if (hasInstant) {
                box.remove_style_class_name(BMS_INSTANT_REDRAW_CLASS);
                changed = true;
            }
            if (!hasEmpty)
                box.add_style_class_name(ISLAND_EMPTY_CLASS);
        }

        if (changed || forceTrigger)
            this._triggerBmsBlur();

        return changed;
    }

    _syncAllIslandBlurs(forceTrigger) {
        let anyChanged = false;
        for (const key of ISLAND_KEYS) {
            const box = this._islands?.[key];
            if (box && this._syncIslandBlur(box, false))
                anyChanged = true;
        }
        if (anyChanged || forceTrigger)
            this._triggerBmsBlur();
    }

    _triggerBmsBlur() {
        const popup = global.blur_my_shell?._popup;
        if (!popup?.enabled)
            return;
        popup.queue_try_blur?.(Main.layoutManager.panelBox);
    }

    _queueBmsRescanLater() {
        if (!this._enabled || this._bmsLaterId)
            return;

        const laters = global.compositor?.get_laters?.();
        if (!laters) {
            this._syncAllIslandBlurs(true);
            return;
        }

        this._bmsLaterId = laters.add(Meta.LaterType.BEFORE_REDRAW, () => {
            this._bmsLaterId = 0;
            if (!this._enabled)
                return false;
            this._syncAllIslandBlurs(true);
            return false;
        });
    }
}
