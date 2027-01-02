"""Resident GTK4 + Libadwaita fullscreen screenshot & annotation overlay.

Architecture contracts:
- Pure GTK4 GSK GPU rendering (`append_texture`, `append_color`, `append_border`,
  `append_layout`) on `GSK_RENDERER=opengl` with zero dependency on `python3-gi-cairo`.
- Renders all physical-pixel textures (`display_texture`, `live_patch_texture`, and
  pre-scaled physical loupe) exclusively via `GskTextureNode` (`snapshot.append_texture`)
  inside physical pixel space (`snapshot.scale(1 / sx, 1 / sy)`), avoiding
  `GskTextureScaleNode`'s fractional-scale 1.0x offscreen downsample/upscale blur.
- Capture-phase right-click anywhere immediately dismisses the overlay.
- Native `Gtk.TextView` with normal IM routing for crisp Fcitx5 Chinese/CJK text annotation.
- Resident `Adw.Application` retains `Gdk.Clipboard` PNG bytes after hiding (`wl-copy` fallback).
"""

from __future__ import annotations

from collections.abc import MutableMapping
import datetime
import gc
import io
import json
import math
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path


def ensure_gsk_env(environ: MutableMapping[str, str] | None = None) -> None:
    """Configure GTK4 GSK env for crisp, flicker-free OpenGL rendering on Wayland.

    - `GSK_RENDERER=opengl` avoids NVIDIA Vulkan fractional-scale VK_SUBOPTIMAL_KHR blur.
    - `GSK_DEBUG=full-redraw` bypasses partial-damage `EGL_EXT_buffer_age` /
      `eglSwapBuffersWithDamageKHR` backbuffer corruption during 1px handle resizes.
    """
    env = os.environ if environ is None else environ
    if not env.get("GSK_RENDERER", "").strip():
        env["GSK_RENDERER"] = "opengl"
    raw = env.get("GSK_DEBUG", "").strip()
    if not raw:
        env["GSK_DEBUG"] = "full-redraw"
        return
    tokens = [t for t in re.split(r"[:;,\s]+", raw) if t]
    lower_tokens = {t.lower() for t in tokens}
    if "all" in lower_tokens:
        # In GLib g_parse_debug_string (case-insensitive, delim ":;, \t"),
        # tokens paired with `all` are subtracted.
        env["GSK_DEBUG"] = ":".join(t for t in tokens if t.lower() != "full-redraw")
    elif "full-redraw" not in lower_tokens:
        env["GSK_DEBUG"] = ":".join([*tokens, "full-redraw"])


ensure_gsk_env()

import cairo
import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
gi.require_version("Gsk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("Graphene", "1.0")
gi.require_version("Pango", "1.0")

from gi.repository import Adw, Gdk, Gio, GLib, Graphene, Gsk, Gtk, Pango
from PIL import Image

try:
    gi.require_version("GdkWayland", "4.0")
    from gi.repository import GdkWayland
except (ImportError, ValueError):
    GdkWayland = None

from smart_shot.ipc import (
    CapturePayload,
    ControlSocketServer,
    cleanup_stale_captures,
    get_runtime_dir,
)
from smart_shot.model import (
    HANDLES,
    MIN_SELECTION_PX,
    PALETTE,
    STROKE_PRESETS_PX,
    AnnotationDocument,
    AnnotationOp,
    ArrowOp,
    BrushOp,
    CoordinateMapper,
    MosaicOp,
    PixelBox,
    RectOp,
    RedactOp,
    TextOp,
    WindowSnapper,
    clamp,
    is_valid_annotation_op,
    render_live_vector_op_patch,
    resolve_font_file,
)

APP_ID = "io.github.ubuntu_gnome_desktop.SmartShot"
_APP_NAME_SET = False


def ensure_app_identity() -> None:
    """Bind Wayland xdg_toplevel app_id / prgname to APP_ID instead of `python3`."""
    global _APP_NAME_SET
    if GLib.get_prgname() != APP_ID:
        GLib.set_prgname(APP_ID)
    if not _APP_NAME_SET and GLib.get_application_name() != "SmartShot":
        GLib.set_application_name("SmartShot")
        _APP_NAME_SET = True
PREFS_PATH = Path.home() / ".config" / "smart-shot" / "preferences.json"
DRAG_THRESHOLD_LOGICAL = 6.0
HANDLE_HIT_RADIUS_LOGICAL = 9.0
HANDLE_DRAW_HALF_LOGICAL = 4.5
LOUPE_SIZE_LOGICAL = 132.0
LOUPE_ZOOM_SAMPLES = 15  # odd number of source pixels across loupe

def _make_cairo_icon_image(icon_key: str) -> Gtk.Image:
    """Render crisp 2x Retina (36x36 -> 18px logical) toolbar icon in-process via pycairo."""
    size = 36
    surf = cairo.ImageSurface(cairo.FORMAT_ARGB32, size, size)
    cr = cairo.Context(surf)
    cr.scale(size / 24.0, size / 24.0)
    cr.set_source_rgba(0.886, 0.910, 0.941, 1.0)  # #e2e8f0
    cr.set_line_width(2.1)
    cr.set_line_cap(cairo.LINE_CAP_ROUND)
    cr.set_line_join(cairo.LINE_JOIN_ROUND)

    if icon_key == "rect":
        cr.rectangle(3.5, 4.5, 17.0, 15.0)
        cr.stroke()
    elif icon_key == "arrow":
        cr.move_to(5.0, 19.0)
        cr.line_to(19.0, 5.0)
        cr.stroke()
        cr.move_to(9.5, 5.0)
        cr.line_to(19.0, 5.0)
        cr.line_to(19.0, 14.5)
        cr.stroke()
    elif icon_key == "brush":
        cr.move_to(4.0, 20.0)
        cr.line_to(8.5, 19.0)
        cr.line_to(19.5, 8.0)
        cr.line_to(16.0, 4.5)
        cr.line_to(5.0, 15.5)
        cr.close_path()
        cr.stroke()
        cr.move_to(13.5, 7.0)
        cr.line_to(17.0, 10.5)
        cr.stroke()
    elif icon_key == "mosaic":
        for bx, by in ((3.5, 3.5), (14.5, 3.5), (9.0, 9.0), (3.5, 14.5), (14.5, 14.5)):
            cr.rectangle(bx, by, 5.5, 5.5)
        cr.fill()
    elif icon_key == "redact":
        cr.rectangle(3.5, 5.0, 17.0, 14.0)
        cr.fill()
    elif icon_key == "text":
        cr.move_to(5.0, 7.0)
        cr.line_to(5.0, 4.5)
        cr.line_to(19.0, 4.5)
        cr.line_to(19.0, 7.0)
        cr.stroke()
        cr.move_to(12.0, 4.5)
        cr.line_to(12.0, 19.5)
        cr.stroke()
        cr.move_to(8.5, 19.5)
        cr.line_to(15.5, 19.5)
        cr.stroke()
    elif icon_key == "undo":
        cr.move_to(9.0, 14.0)
        cr.line_to(4.0, 9.0)
        cr.line_to(9.0, 4.0)
        cr.stroke()
        cr.move_to(4.0, 9.0)
        cr.line_to(15.0, 9.0)
        cr.arc(15.0, 13.5, 4.5, -math.pi / 2.0, math.pi / 2.0)
        cr.line_to(11.0, 18.0)
        cr.stroke()
    elif icon_key == "redo":
        cr.move_to(15.0, 14.0)
        cr.line_to(20.0, 9.0)
        cr.line_to(15.0, 4.0)
        cr.stroke()
        cr.move_to(20.0, 9.0)
        cr.line_to(9.0, 9.0)
        cr.arc_negative(9.0, 13.5, 4.5, -math.pi / 2.0, math.pi / 2.0)
        cr.line_to(13.0, 18.0)
        cr.stroke()
    elif icon_key == "save":
        cr.move_to(12.0, 3.5)
        cr.line_to(12.0, 15.0)
        cr.stroke()
        cr.move_to(7.5, 10.5)
        cr.line_to(12.0, 15.0)
        cr.line_to(16.5, 10.5)
        cr.stroke()
        cr.move_to(4.0, 15.5)
        cr.line_to(4.0, 19.5)
        cr.line_to(20.0, 19.5)
        cr.line_to(20.0, 15.5)
        cr.stroke()

    surf.flush()
    tex = _bgra_premult_to_gdk_texture(size, size, bytes(surf.get_data()))
    img = Gtk.Image.new_from_paintable(tex)
    img.set_pixel_size(18)
    return img

def _load_export_scale_pref(prefs_path: Path = PREFS_PATH) -> int:
    try:
        if prefs_path.is_file() and not prefs_path.is_symlink():
            data = json.loads(prefs_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                raw_val = data.get("export_scale", 2)
                if not isinstance(raw_val, bool) and isinstance(raw_val, int) and raw_val in (1, 2):
                    return raw_val
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        pass
    return 2


def _save_export_scale_pref(scale: int, prefs_path: Path = PREFS_PATH) -> None:
    if isinstance(scale, bool) or scale not in (1, 2):
        return
    try:
        if prefs_path.exists() and prefs_path.is_symlink():
            return
        parent = prefs_path.parent
        if parent.is_symlink():
            return
        parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=".preferences.", suffix=".tmp", dir=str(parent))
        tmp_path = Path(tmp_name)
        try:
            os.fchmod(fd, 0o600)
            payload = (json.dumps({"export_scale": scale}) + "\n").encode("utf-8")
            with os.fdopen(fd, "wb") as fh:
                fd = -1
                fh.write(payload)
                fh.flush()
                os.fsync(fh.fileno())
            if prefs_path.exists() and prefs_path.is_symlink():
                tmp_path.unlink(missing_ok=True)
                return
            os.replace(tmp_path, prefs_path)
        finally:
            if fd >= 0:
                os.close(fd)
            tmp_path.unlink(missing_ok=True)
    except OSError:
        pass


OVERLAY_CSS = (
    """
window.smart-shot-window,
window.smart-shot-window.background {
    background-color: transparent;
    background-image: none;
}

box.smart-shot-toolbar {
    background-color: rgba(18, 22, 32, 0.90);
    border: 1px solid rgba(255, 255, 255, 0.16);
    border-radius: 12px;
    padding: 4px 7px;
    box-shadow: 0 8px 26px rgba(0, 0, 0, 0.45);
}

box.smart-shot-toolbar button.smart-shot-btn {
    min-width: 28px;
    min-height: 28px;
    padding: 3px 7px;
    border-radius: 8px;
    background: transparent;
    color: #e2e8f0;
    font-size: 12.5px;
    font-weight: 600;
    border: 1px solid transparent;
    box-shadow: none;
}

box.smart-shot-toolbar button.smart-shot-btn.hd-active {
    background-color: rgba(56, 189, 248, 0.20);
    border-color: rgba(56, 189, 248, 0.62);
    color: #7dd3fc;
}

box.smart-shot-toolbar button.smart-shot-btn:hover {
    background-color: rgba(255, 255, 255, 0.12);
}

box.smart-shot-toolbar button.smart-shot-btn.active-tool {
    background-color: rgba(56, 189, 248, 0.28);
    border-color: rgba(56, 189, 248, 0.78);
    color: #f8fafc;
}

box.smart-shot-toolbar button.smart-shot-btn.confirm-btn {
    background-color: #22c55e;
    color: #052e16;
    font-weight: 700;
    padding: 3px 10px;
}

box.smart-shot-toolbar button.smart-shot-btn.confirm-btn:hover {
    background-color: #4ade80;
}

box.smart-shot-toolbar button.smart-shot-btn.cancel-btn {
    color: #fca5a5;
}

box.smart-shot-toolbar button.smart-shot-swatch {
    min-width: 18px;
    min-height: 18px;
    padding: 0;
    margin: 5px 1px;
    border-radius: 999px;
    border: 2px solid rgba(255, 255, 255, 0.35);
    box-shadow: none;
}

box.smart-shot-toolbar button.smart-shot-swatch.active-swatch {
    border-color: #38bdf8;
    border-width: 2px;
}

separator.smart-shot-sep {
    background-color: rgba(255, 255, 255, 0.15);
    min-width: 1px;
    margin: 4px 3px;
}

textview.smart-shot-text-editor {
    background-color: rgba(15, 23, 42, 0.72);
    border: 1.5px dashed #38bdf8;
    border-radius: 6px;
    padding: 4px 6px;
    caret-color: #38bdf8;
}

textview.smart-shot-text-editor text {
    background-color: transparent;
}
"""
    + "\n"
    + "\n\n".join(
        f"box.smart-shot-toolbar button.smart-shot-swatch.swatch-{idx} {{\n"
        f"    background-color: {hex_col};\n"
        f"    background-image: none;\n"
        f"}}"
        for idx, (hex_col, _rgba) in enumerate(PALETTE)
    )
    + "\n"
)


def _make_rgba(r: float, g: float, b: float, a: float) -> Gdk.RGBA:
    col = Gdk.RGBA()
    col.red = r
    col.green = g
    col.blue = b
    col.alpha = a
    return col


def _make_rect(x: float, y: float, w: float, h: float) -> Graphene.Rect:
    """Allocate an owning Graphene.Rect without chaining transfer-none `.init()`."""
    rect = Graphene.Rect()
    rect.init(x, y, w, h)
    return rect


def _make_rounded_rect(
    x: float, y: float, w: float, h: float, radius: float
) -> Gsk.RoundedRect:
    """Allocate an owning Gsk.RoundedRect (plain GIR struct: never chain `.init_from_rect()`)."""
    rect = _make_rect(x, y, w, h)
    rr = Gsk.RoundedRect()
    rr.init_from_rect(rect, radius)
    return rr


COLOR_SCRIM = _make_rgba(0.0, 0.0, 0.0, 0.42)
COLOR_SCRIM_IDLE = _make_rgba(0.0, 0.0, 0.0, 0.35)
COLOR_ACCENT = _make_rgba(0.22, 0.74, 0.97, 0.96)
COLOR_CROSSHAIR = _make_rgba(0.22, 0.74, 0.97, 0.85)
COLOR_WHITE = _make_rgba(1.0, 1.0, 1.0, 0.98)
COLOR_HANDLE_BORDER = _make_rgba(0.05, 0.45, 0.72, 1.0)
COLOR_PILL_BG = _make_rgba(0.07, 0.09, 0.14, 0.88)
COLOR_LOUPE_BG = _make_rgba(0.07, 0.09, 0.14, 0.94)
COLOR_LOUPE_BORDER = _make_rgba(1.0, 1.0, 1.0, 0.65)
COLOR_TEXT_LIGHT = _make_rgba(0.95, 0.97, 1.0, 0.98)
FONT_DESC_PILL = Pango.FontDescription.from_string("Consolas 10")
FONT_DESC_LOUPE = Pango.FontDescription.from_string("Microsoft YaHei UI 8")


def _pil_to_gdk_texture(img: Image.Image) -> Gdk.Texture:
    """Convert PIL RGBA image directly into a Gdk.MemoryTexture (no PNG re-encode)."""
    rgba = img if img.mode == "RGBA" else img.convert("RGBA")
    w, h = rgba.size
    gbytes = GLib.Bytes.new(rgba.tobytes())
    return Gdk.MemoryTexture.new(w, h, Gdk.MemoryFormat.R8G8B8A8, gbytes, w * 4)


def _png_bytes_to_rgba_texture(png_bytes: bytes) -> Gdk.Texture:
    """Decode PNG bytes in C into an R8G8B8A8 Gdk.Texture (preserving opaque_rect=False)."""
    tex = Gdk.Texture.new_from_bytes(GLib.Bytes.new(png_bytes))
    if tex.get_format() != Gdk.MemoryFormat.R8G8B8A8:
        dl = Gdk.TextureDownloader.new(tex)
        dl.set_format(Gdk.MemoryFormat.R8G8B8A8)
        rgba_bytes, stride = dl.download_bytes()
        tex = Gdk.MemoryTexture.new(
            tex.get_width(),
            tex.get_height(),
            Gdk.MemoryFormat.R8G8B8A8,
            rgba_bytes,
            stride,
        )
    return tex


def _gdk_texture_to_pil_rgba(tex: Gdk.Texture) -> Image.Image:
    """Materialize a tightly packed PIL RGBA image from a Gdk.Texture (stride-safe)."""
    dl = Gdk.TextureDownloader.new(tex)
    dl.set_format(Gdk.MemoryFormat.R8G8B8A8)
    gbytes, stride = dl.download_bytes()
    raw = gbytes.get_data()
    if raw is None:
        raise RuntimeError("Gdk.TextureDownloader returned empty pixel buffer")
    w, h = tex.get_width(), tex.get_height()
    return Image.frombuffer("RGBA", (w, h), raw, "raw", "RGBA", stride, 1).copy()


def _bgra_premult_to_gdk_texture(w: int, h: int, raw: bytes) -> Gdk.Texture:
    """Convert Cairo FORMAT_ARGB32 (little-endian BGRA premultiplied) buffer into Gdk.Texture."""
    gbytes = GLib.Bytes.new(raw)
    return Gdk.MemoryTexture.new(w, h, Gdk.MemoryFormat.B8G8R8A8_PREMULTIPLIED, gbytes, w * 4)


def _handle_positions_logical(
    lx: float, ly: float, lw: float, lh: float
) -> dict[str, tuple[float, float]]:
    mx = lx + lw * 0.5
    my = ly + lh * 0.5
    rx = lx + lw
    by = ly + lh
    return {
        "nw": (lx, ly),
        "n": (mx, ly),
        "ne": (rx, ly),
        "e": (rx, my),
        "se": (rx, by),
        "s": (mx, by),
        "sw": (lx, by),
        "w": (lx, my),
    }


HANDLE_CURSORS: dict[str, str] = {
    "nw": "nwse-resize",
    "se": "nwse-resize",
    "ne": "nesw-resize",
    "sw": "nesw-resize",
    "n": "ns-resize",
    "s": "ns-resize",
    "e": "ew-resize",
    "w": "ew-resize",
}


class PassThroughFixed(Gtk.Fixed):
    """Overlay container that passes pointer hits in empty regions down to canvas."""

    def do_contains(self, x: float, y: float) -> bool:
        pt = Graphene.Point()
        pt.init(x, y)
        child = self.get_first_child()
        while child is not None:
            if child.get_visible() and child.get_can_target():
                ok, bounds = child.compute_bounds(self)
                if ok and bounds.contains_point(pt):
                    return True
            child = child.get_next_sibling()
        return False


class SmartShotCanvas(Gtk.Widget):
    """Hardware-accelerated GSK texture canvas + vector/selection chrome."""

    def __init__(self, owner: SmartShotWindow) -> None:
        super().__init__()
        self.owner = owner
        self.set_hexpand(True)
        self.set_vexpand(True)
        self.set_focusable(True)

    def do_snapshot(self, snapshot: Gtk.Snapshot) -> None:
        w = float(self.get_width())
        h = float(self.get_height())
        if w <= 0 or h <= 0:
            return
        self.owner.on_snapshot(snapshot, w, h)


class SmartShotWindow(Gtk.Window):
    """Fullscreen overlay supporting hover-snap, drag selection, and inline annotations."""

    def __init__(self, app: SmartShotApplication) -> None:
        super().__init__(application=app)
        self.app = app
        self.set_decorated(False)
        self.set_resizable(True)
        self.set_title("SmartShot")
        self.add_css_class("smart-shot-window")

        # Session state (cleared on dismiss)
        self.state: str = "IDLE"  # IDLE | HOVER | DRAGGING | SELECTED | ANNOTATING | TEXT_EDITING
        self.monitor_scale: float = 1.25
        self.export_scale: int = _load_export_scale_pref()
        self.mapper: CoordinateMapper | None = None
        self.snapper: WindowSnapper | None = None
        self.doc: AnnotationDocument | None = None
        self.display_texture: Gdk.Texture | None = None
        self.live_patch_texture: Gdk.Texture | None = None
        self.live_patch_box: PixelBox | None = None
        self._cached_loupe_key: tuple[int, int, int] | None = None
        self._cached_loupe_tex: Gdk.Texture | None = None
        self._cached_loupe_rgb: tuple[int, int, int] = (0, 0, 0)
        self._scroll_accum: float = 0.0
        self._graphics_warmed: bool = False
        self._lazy_source_idle_id: int = 0
        self._gc_idle_id: int = 0

        self.hovered_box: PixelBox | None = None
        self.selection: PixelBox | None = None
        self.pointer_logical: tuple[float, float] = (0.0, 0.0)
        self.pointer_inside: bool = False
        self._cursor_name: str = ""

        # Active pointer interaction
        self.drag_mode: str = ""  # "" | "hover_pending" | "new_rect" | "move" | "resize" | "draw"
        self.drag_handle: str = ""
        self.drag_start_logical: tuple[float, float] = (0.0, 0.0)
        self.drag_start_box: PixelBox | None = None
        self.active_draw_op: AnnotationOp | None = None
        self.brush_points: list[tuple[float, float]] = []

        # Tool settings
        self.active_tool: str | None = None  # None | rect | arrow | brush | mosaic | redact | text
        self.color_index: int = 0
        self.stroke_index: int = 1
        self.text_font_family: str = "Microsoft YaHei UI"
        self.text_anchor_px: tuple[float, float] = (0.0, 0.0)
        self.text_max_width_px: float = 0.0

        # Layout containers
        self.root_overlay = Gtk.Overlay()
        self.set_child(self.root_overlay)

        self.canvas = SmartShotCanvas(self)
        self.root_overlay.set_child(self.canvas)

        self.fixed = PassThroughFixed()
        self.fixed.set_can_target(True)
        self.root_overlay.add_overlay(self.fixed)

        self.toolbar = self._build_toolbar()
        self.toolbar.set_visible(False)
        self.fixed.put(self.toolbar, 0, 0)

        self.text_view = Gtk.TextView()
        self.text_view.add_css_class("smart-shot-text-editor")
        self._text_view_scope_class = f"smart-shot-text-editor-{id(self)}"
        self.text_view.add_css_class(self._text_view_scope_class)
        self.text_view.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
        self.text_view.set_accepts_tab(False)
        self.text_view.set_visible(False)
        self.text_view_css = Gtk.CssProvider()
        self._text_view_css_display: Gdk.Display | None = Gdk.Display.get_default()
        if self._text_view_css_display is not None:
            Gtk.StyleContext.add_provider_for_display(
                self._text_view_css_display,
                self.text_view_css,
                Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION + 2,
            )
        self.connect("realize", lambda *_args: self._apply_wayland_app_id())
        self.connect("destroy", lambda *_args: self.cleanup_providers())
        self.fixed.put(self.text_view, 0, 0)

        self._install_controllers()

    def _apply_wayland_app_id(self) -> None:
        surf = self.get_surface()
        if surf is None:
            return
        if GdkWayland is not None and isinstance(surf, GdkWayland.WaylandToplevel):
            surf.set_application_id(APP_ID)
        elif hasattr(surf, "set_application_id"):
            surf.set_application_id(APP_ID)

    def _cancel_idle_tasks(self) -> None:
        if self._lazy_source_idle_id:
            GLib.source_remove(self._lazy_source_idle_id)
            self._lazy_source_idle_id = 0
        if self._gc_idle_id:
            GLib.source_remove(self._gc_idle_id)
            self._gc_idle_id = 0

    def warmup_graphics(self) -> bool:
        """Pre-realize GskGLRenderer, compile GSK shaders, and warm Pango/fontconfig offscreen."""
        if self._graphics_warmed or self.state != "IDLE" or Gdk.Display.get_default() is None:
            return False
        self._graphics_warmed = True
        try:
            if not self.get_realized():
                self.realize()
            self._apply_wayland_app_id()
            native = self.get_native()
            ren = native.get_renderer() if native is not None else None
            if ren is not None:
                dummy_bytes = GLib.Bytes.new(b"\x20\x24\x30\xff" * (16 * 16))
                dummy_tex = Gdk.MemoryTexture.new(
                    16, 16, Gdk.MemoryFormat.R8G8B8A8, dummy_bytes, 16 * 4
                )
                snap = Gtk.Snapshot.new()
                snap.save()
                snap.scale(0.8, 0.8)
                snap.append_texture(dummy_tex, _make_rect(0.0, 0.0, 16.0, 16.0))
                snap.restore()
                snap.append_color(COLOR_SCRIM, _make_rect(0.0, 0.0, 16.0, 4.0))
                rr = _make_rounded_rect(1.0, 1.0, 12.0, 10.0, 3.0)
                snap.append_border(
                    rr,
                    [1.5, 1.5, 1.5, 1.5],
                    [COLOR_ACCENT, COLOR_ACCENT, COLOR_ACCENT, COLOR_ACCENT],
                )
                snap.push_rounded_clip(rr)
                snap.append_color(COLOR_PILL_BG, _make_rect(1.0, 1.0, 12.0, 10.0))
                snap.pop()
                for desc in (FONT_DESC_PILL, FONT_DESC_LOUPE):
                    layout = self.canvas.create_pango_layout("2560 × 1440 px · 左键选定")
                    layout.set_font_description(desc)
                    snap.append_layout(layout, COLOR_TEXT_LIGHT)
                node = snap.to_node()
                if node is not None:
                    _ = ren.render_texture(node, _make_rect(0.0, 0.0, 16.0, 16.0))
            resolve_font_file(self.text_font_family)
        except Exception as exc:
            print(f"[smart-shot] Background graphics warmup warning: {exc}", file=sys.stderr)
        return False

    def cleanup_providers(self) -> None:
        """Idempotently unregister per-window display CSS providers and idle callbacks."""
        self._cancel_idle_tasks()
        display = self._text_view_css_display
        if display is not None:
            self._text_view_css_display = None
            Gtk.StyleContext.remove_provider_for_display(display, self.text_view_css)

    def destroy(self) -> None:
        self.cleanup_providers()
        super().destroy()

    # ------------------------------------------------------------------
    # Toolbar & Controllers
    # ------------------------------------------------------------------

    def _build_toolbar(self) -> Gtk.Box:
        bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
        bar.add_css_class("smart-shot-toolbar")

        self.tool_buttons: dict[str, Gtk.Button] = {}
        tools = (
            ("rect", "矩形 (R)"),
            ("arrow", "箭头 (A)"),
            ("brush", "画笔 (B)"),
            ("mosaic", "马赛克 (M)"),
            ("redact", "纯色遮挡 (X)"),
            ("text", "文字标注 (T)"),
        )
        for tid, tip in tools:
            btn = Gtk.Button()
            btn.set_child(_make_cairo_icon_image(tid))
            btn.add_css_class("smart-shot-btn")
            btn.set_tooltip_text(tip)
            btn.set_focusable(False)
            btn.connect("clicked", self._on_tool_clicked, tid)
            bar.append(btn)
            self.tool_buttons[tid] = btn

        bar.append(self._make_sep())

        self.swatch_buttons: list[Gtk.Button] = []
        for idx, (hex_col, _rgba) in enumerate(PALETTE):
            sw = Gtk.Button()
            sw.add_css_class("smart-shot-swatch")
            sw.add_css_class(f"swatch-{idx}")
            sw.set_focusable(False)
            sw.set_tooltip_text(hex_col)
            sw.connect("clicked", self._on_color_clicked, idx)
            bar.append(sw)
            self.swatch_buttons.append(sw)

        bar.append(self._make_sep())

        self.stroke_btn = Gtk.Button(label="M")
        self.stroke_btn.add_css_class("smart-shot-btn")
        self.stroke_btn.set_tooltip_text("粗细 / 字号 (滚轮或点击切换 S/M/L)")
        self.stroke_btn.set_focusable(False)
        self.stroke_btn.connect("clicked", self._on_stroke_cycle)
        bar.append(self.stroke_btn)

        self.hd_btn = Gtk.Button(label="2×超清")
        self.hd_btn.add_css_class("smart-shot-btn")
        self.hd_btn.set_tooltip_text("切换 2× 超清重采样 / 1× 原始像素输出 (H)")
        self.hd_btn.set_focusable(False)
        self.hd_btn.connect("clicked", self._on_hd_toggle)
        bar.append(self.hd_btn)

        bar.append(self._make_sep())

        self.undo_btn = Gtk.Button()
        self.undo_btn.set_child(_make_cairo_icon_image("undo"))
        self.undo_btn.add_css_class("smart-shot-btn")
        self.undo_btn.set_tooltip_text("撤销 (Ctrl+Z)")
        self.undo_btn.set_focusable(False)
        self.undo_btn.connect("clicked", lambda _b: self._do_undo())
        bar.append(self.undo_btn)

        self.redo_btn = Gtk.Button()
        self.redo_btn.set_child(_make_cairo_icon_image("redo"))
        self.redo_btn.add_css_class("smart-shot-btn")
        self.redo_btn.set_tooltip_text("重做 (Ctrl+Shift+Z)")
        self.redo_btn.set_focusable(False)
        self.redo_btn.connect("clicked", lambda _b: self._do_redo())
        bar.append(self.redo_btn)

        save_btn = Gtk.Button()
        save_btn.set_child(_make_cairo_icon_image("save"))
        save_btn.add_css_class("smart-shot-btn")
        save_btn.set_tooltip_text("保存到 ~/Pictures/Screenshots (Ctrl+S)")
        save_btn.set_focusable(False)
        save_btn.connect("clicked", lambda _b: self._commit_and_save())
        bar.append(save_btn)

        cancel_btn = Gtk.Button(label="✕")
        cancel_btn.add_css_class("smart-shot-btn")
        cancel_btn.add_css_class("cancel-btn")
        cancel_btn.set_tooltip_text("取消 (右键 / Esc)")
        cancel_btn.set_focusable(False)
        cancel_btn.connect("clicked", lambda _b: self.dismiss())
        bar.append(cancel_btn)

        copy_btn = Gtk.Button(label="✓ 复制")
        copy_btn.add_css_class("smart-shot-btn")
        copy_btn.add_css_class("confirm-btn")
        copy_btn.set_tooltip_text("复制到剪贴板 (Enter / Ctrl+C / 双击选区)")
        copy_btn.set_focusable(False)
        copy_btn.connect("clicked", lambda _b: self._commit_and_copy())
        bar.append(copy_btn)

        self._sync_toolbar_state()
        return bar

    @staticmethod
    def _make_sep() -> Gtk.Separator:
        sep = Gtk.Separator(orientation=Gtk.Orientation.VERTICAL)
        sep.add_css_class("smart-shot-sep")
        return sep

    def _install_controllers(self) -> None:
        # 1. Capture-phase right-click anywhere immediately dismisses (no context menu)
        right_click = Gtk.GestureClick()
        right_click.set_button(3)
        right_click.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        right_click.connect("pressed", self._on_right_click_capture)
        self.root_overlay.add_controller(right_click)

        # 2. Left-click / drag on canvas
        left_click = Gtk.GestureClick()
        left_click.set_button(1)
        left_click.connect("pressed", self._on_left_pressed)
        left_click.connect("released", self._on_left_released)
        self.canvas.add_controller(left_click)

        motion = Gtk.EventControllerMotion()
        motion.connect("motion", self._on_motion)
        motion.connect("leave", self._on_motion_leave)
        self.canvas.add_controller(motion)

        # Attach scroll to root_overlay (BUBBLE) so wheel resizing works over both canvas & toolbar,
        # using a 1.0-detent accumulator so hi-res wheels / touchpads never overshoot S <-> L.
        scroll = Gtk.EventControllerScroll(
            flags=Gtk.EventControllerScrollFlags.VERTICAL | Gtk.EventControllerScrollFlags.DISCRETE
        )
        scroll.set_propagation_phase(Gtk.PropagationPhase.BUBBLE)
        scroll.connect("scroll", self._on_scroll)
        scroll.connect("scroll-end", self._on_scroll_end)
        self.root_overlay.add_controller(scroll)

        # 3. TextView-local key controller (BUBBLE phase so Fcitx5 IM handles composition first)
        tv_key = Gtk.EventControllerKey()
        tv_key.set_propagation_phase(Gtk.PropagationPhase.BUBBLE)
        tv_key.connect("key-pressed", self._on_text_view_key_pressed)
        self.text_view.add_controller(tv_key)

        # 4. Window-level keyboard shortcuts (BUBBLE phase)
        win_key = Gtk.EventControllerKey()
        win_key.set_propagation_phase(Gtk.PropagationPhase.BUBBLE)
        win_key.connect("key-pressed", self._on_window_key_pressed)
        self.add_controller(win_key)

    # ------------------------------------------------------------------
    # Session Lifecycle
    # ------------------------------------------------------------------

    def begin_session(self, payload: CapturePayload, png_bytes: bytes) -> None:
        self._cancel_idle_tasks()
        source_img: Image.Image | None = None
        tex: Gdk.Texture | None = None
        try:
            tex = _png_bytes_to_rgba_texture(png_bytes)
            pixel_w = tex.get_width()
            pixel_h = tex.get_height()
        except Exception:
            try:
                source_img = Image.open(io.BytesIO(png_bytes)).convert("RGBA")
                pixel_w, pixel_h = source_img.size
                tex = _pil_to_gdk_texture(source_img)
            except Exception as exc:
                print(f"[smart-shot] Failed to decode capture PNG: {exc}", file=sys.stderr)
                return

        lb_x, lb_y, lb_w, lb_h = payload.logical_bounds
        self.monitor_scale = payload.scale if payload.scale > 0 else 1.0
        if lb_w <= 0 or lb_h <= 0:
            lb_w = pixel_w / self.monitor_scale
            lb_h = pixel_h / self.monitor_scale

        self.mapper = CoordinateMapper(lb_w, lb_h, pixel_w, pixel_h)
        self.snapper = WindowSnapper(self.mapper, payload.windows_topmost_first)
        if source_img is not None:
            self.doc = AnnotationDocument(source_img)
        else:
            assert tex is not None
            self.doc = AnnotationDocument(
                pixel_size=(pixel_w, pixel_h),
                source_loader=lambda t=tex: _gdk_texture_to_pil_rgba(t),
            )
        self.display_texture = tex
        self._cached_loupe_key = None
        self._cached_loupe_tex = None
        self._scroll_accum = 0.0
        self._clear_live_patch()

        self.state = "HOVER"
        self.hovered_box = self.snapper.full_box
        self.selection = None
        self.active_tool = None
        self.drag_mode = ""
        self.drag_handle = ""
        self.active_draw_op = None
        self.brush_points = []
        self.pointer_inside = False

        self._cancel_text_editor()
        self.toolbar.set_visible(False)
        self._sync_toolbar_state()
        self._cursor_name = ""
        self._set_canvas_cursor("crosshair")

        target_mon = self._find_target_monitor(lb_x, lb_y, lb_w, lb_h, payload.monitor_index)
        if target_mon is not None:
            self.fullscreen_on_monitor(target_mon)
        else:
            self.fullscreen()

        self.set_visible(True)
        self._apply_wayland_app_id()
        self.present()
        self.canvas.grab_focus()
        self.canvas.queue_draw()

        if source_img is None:
            self._lazy_source_idle_id = GLib.idle_add(
                self._prewarm_doc_source_idle, priority=GLib.PRIORITY_LOW
            )

    def _prewarm_doc_source_idle(self) -> bool:
        self._lazy_source_idle_id = 0
        if self.state != "IDLE" and self.doc is not None:
            try:
                _ = self.doc.source
            except Exception as exc:
                print(
                    f"[smart-shot] Deferred PIL source materialization failed: {exc}",
                    file=sys.stderr,
                )
        return False

    def _run_idle_gc(self) -> bool:
        self._gc_idle_id = 0
        if self.state == "IDLE":
            gc.collect()
        return False

    def _schedule_idle_gc(self) -> None:
        if not self._gc_idle_id:
            self._gc_idle_id = GLib.idle_add(self._run_idle_gc, priority=GLib.PRIORITY_LOW)

    def _find_target_monitor(
        self, lb_x: float, lb_y: float, lb_w: float, lb_h: float, mon_idx: int
    ) -> Gdk.Monitor | None:
        display = Gdk.Display.get_default()
        if display is None:
            return None
        monitors = display.get_monitors()
        n = monitors.get_n_items()
        if n == 0:
            return None
        for i in range(n):
            mon = monitors.get_item(i)
            geom = mon.get_geometry()
            if (
                abs(geom.x - lb_x) <= 2
                and abs(geom.y - lb_y) <= 2
                and abs(geom.width - lb_w) <= 2
                and abs(geom.height - lb_h) <= 2
            ):
                return mon
        if 0 <= mon_idx < n:
            return monitors.get_item(mon_idx)
        return monitors.get_item(0)

    def _clear_live_patch(self) -> None:
        self.live_patch_texture = None
        self.live_patch_box = None

    def _set_canvas_cursor(self, name: str) -> None:
        if name != self._cursor_name:
            self._cursor_name = name
            self.canvas.set_cursor_from_name(name)

    def dismiss(self) -> None:
        if self.state == "IDLE" and not self.get_visible():
            return
        if self._lazy_source_idle_id:
            GLib.source_remove(self._lazy_source_idle_id)
            self._lazy_source_idle_id = 0
        self._cancel_text_editor()
        self.toolbar.set_visible(False)
        self.state = "IDLE"
        self.drag_mode = ""
        self.active_draw_op = None
        self.brush_points = []
        self._clear_live_patch()
        self.set_visible(False)
        # Release heavyweight screenshot buffers immediately
        self.doc = None
        self.display_texture = None
        self._cached_loupe_key = None
        self._cached_loupe_tex = None
        self.snapper = None
        self.mapper = None
        self.selection = None
        self.hovered_box = None
        if self.app.daemon_mode:
            self._schedule_idle_gc()
        else:
            self.app.quit()

    # ------------------------------------------------------------------
    # Coordinate Mapping Against Actual Widget Allocation
    # ------------------------------------------------------------------

    def _sync_mapper_to_allocation(self, alloc_w: float, alloc_h: float) -> CoordinateMapper | None:
        if self.doc is None:
            return None
        if alloc_w > 0 and alloc_h > 0:
            if (
                self.mapper is None
                or abs(self.mapper.logical_width - alloc_w) > 0.5
                or abs(self.mapper.logical_height - alloc_h) > 0.5
            ):
                self.mapper = CoordinateMapper(alloc_w, alloc_h, self.doc.width, self.doc.height)
        return self.mapper

    def _current_mapper(self) -> CoordinateMapper | None:
        return self._sync_mapper_to_allocation(
            float(self.canvas.get_width()), float(self.canvas.get_height())
        )

    # ------------------------------------------------------------------
    # Toolbar & Annotation Controls
    # ------------------------------------------------------------------

    def _sync_toolbar_state(self) -> None:
        for tid, btn in self.tool_buttons.items():
            if self.active_tool == tid:
                btn.add_css_class("active-tool")
            else:
                btn.remove_css_class("active-tool")
        for idx, btn in enumerate(self.swatch_buttons):
            if idx == self.color_index:
                btn.add_css_class("active-swatch")
            else:
                btn.remove_css_class("active-swatch")
        self.stroke_btn.set_label(STROKE_PRESETS_PX[self.stroke_index][0])
        if hasattr(self, "hd_btn"):
            if self.export_scale == 2:
                self.hd_btn.set_label("2×超清")
                self.hd_btn.add_css_class("hd-active")
            else:
                self.hd_btn.set_label("1×原生")
                self.hd_btn.remove_css_class("hd-active")
        has_ops = bool(self.doc and self.doc.ops)
        has_redo = bool(self.doc and self.doc.redo_stack)
        self.undo_btn.set_sensitive(has_ops)
        self.redo_btn.set_sensitive(has_redo)

    def _on_tool_clicked(self, _btn: Gtk.Button, tool_id: str) -> None:
        self._commit_text_editor()
        if self.active_tool == tool_id:
            self.active_tool = None
            if self.selection is not None:
                self.state = "SELECTED"
        else:
            self.active_tool = tool_id
            if self.selection is not None:
                self.state = "ANNOTATING"
        self._sync_toolbar_state()
        self.canvas.grab_focus()
        self.canvas.queue_draw()

    def _on_color_clicked(self, _btn: Gtk.Button, idx: int) -> None:
        self.color_index = idx
        self._sync_toolbar_state()
        if self.state == "TEXT_EDITING":
            self._apply_text_view_style()
        else:
            self.canvas.grab_focus()

    def _on_stroke_cycle(self, _btn: Gtk.Button) -> None:
        self.stroke_index = (self.stroke_index + 1) % len(STROKE_PRESETS_PX)
        self._sync_toolbar_state()
        if self.state == "TEXT_EDITING":
            self._apply_text_view_style()
        else:
            self.canvas.grab_focus()

    def _on_hd_toggle(self, _btn: Gtk.Button | None = None) -> None:
        self.export_scale = 1 if self.export_scale == 2 else 2
        _save_export_scale_pref(self.export_scale)
        self._sync_toolbar_state()
        if self.toolbar.get_visible():
            self._position_toolbar()
        if self.state != "TEXT_EDITING":
            self.canvas.grab_focus()
        self.canvas.queue_draw()

    def _on_scroll_end(self, _ctrl: Gtk.EventControllerScroll) -> None:
        self._scroll_accum = 0.0

    def _on_scroll(self, _ctrl: Gtk.EventControllerScroll, _dx: float, dy: float) -> bool:
        if self.selection is None or not math.isfinite(dy) or abs(dy) < 1e-4:
            return False
        # Reset accumulator on direction reversal so direction changes feel immediate
        if (self._scroll_accum > 0 and dy < 0) or (self._scroll_accum < 0 and dy > 0):
            self._scroll_accum = 0.0
        self._scroll_accum += dy
        if abs(self._scroll_accum) < 1.0:
            return True

        # Positive dy = scroll down (smaller); negative dy = scroll up (larger)
        steps = int(self._scroll_accum)
        self._scroll_accum -= float(steps)
        delta_idx = -1 if steps > 0 else 1
        new_idx = int(clamp(self.stroke_index + delta_idx, 0, len(STROKE_PRESETS_PX) - 1))
        if new_idx != self.stroke_index:
            self.stroke_index = new_idx
            self._sync_toolbar_state()
            if self.state == "TEXT_EDITING":
                self._apply_text_view_style()
        return True

    def _current_color(self) -> tuple[float, float, float, float]:
        return PALETTE[self.color_index][1]

    def _current_color_hex(self) -> str:
        return PALETTE[self.color_index][0]

    def _current_stroke_px(self) -> float:
        return STROKE_PRESETS_PX[self.stroke_index][1]

    def _current_font_size_px(self) -> float:
        return (20.0, 26.0, 36.0)[self.stroke_index]

    def _rebuild_display_texture_if_needed(self) -> None:
        """Keep `display_texture` pixel-identical to AnnotationDocument export order."""
        if self.doc is None:
            return
        if not self.doc.ops:
            self.display_texture = _pil_to_gdk_texture(self.doc.source)
            return
        self.display_texture = _pil_to_gdk_texture(self.doc.render_full_image())

    def _do_undo(self) -> None:
        self._commit_text_editor()
        if self.doc and self.doc.undo():
            self._rebuild_display_texture_if_needed()
            self._sync_toolbar_state()
            self.canvas.queue_draw()

    def _do_redo(self) -> None:
        self._commit_text_editor()
        if self.doc and self.doc.redo():
            self._rebuild_display_texture_if_needed()
            self._sync_toolbar_state()
            self.canvas.queue_draw()

    def _position_toolbar(self) -> None:
        mapper = self._current_mapper()
        if mapper is None or self.selection is None:
            self.toolbar.set_visible(False)
            return
        self.toolbar.set_visible(True)
        _min_req, nat_req = self.toolbar.get_preferred_size()
        tb_w = float(max(nat_req.width, 460))
        tb_h = float(max(nat_req.height, 42))

        lx, ly, lw, lh = mapper.pixel_box_to_logical_rect(self.selection)
        margin = 10.0
        tx = clamp(lx + lw - tb_w, margin, max(margin, mapper.logical_width - tb_w - margin))

        below_y = ly + lh + margin
        above_y = ly - tb_h - margin
        if below_y + tb_h <= mapper.logical_height - margin:
            ty = below_y
        elif above_y >= margin:
            ty = above_y
        else:
            ty = clamp(
                ly + lh - tb_h - margin, margin, max(margin, mapper.logical_height - tb_h - margin)
            )
        self.fixed.move(self.toolbar, tx, ty)

    # ------------------------------------------------------------------
    # Native Gtk.TextView Inline CJK/Fcitx5 Text Editor
    # ------------------------------------------------------------------

    def _apply_text_view_style(self) -> None:
        mapper = self._current_mapper()
        sy = mapper.sy if mapper else 1.0
        logical_font_px = max(12.0, self._current_font_size_px() / sy)
        hex_col = self._current_color_hex()
        sel = f"textview.smart-shot-text-editor.{self._text_view_scope_class}"
        css = (
            f"{sel} {{"
            f" font-family: '{self.text_font_family}', 'Noto Sans CJK SC', sans-serif;"
            f" font-size: {logical_font_px:.1f}px;"
            f" font-weight: 600;"
            f" color: {hex_col};"
            f" }}\n"
            f"{sel} text {{ background-color: transparent; color: {hex_col}; }}"
        )
        self.text_view_css.load_from_string(css)

    def _open_text_editor(self, lx: float, ly: float) -> None:
        mapper = self._current_mapper()
        if mapper is None or self.selection is None:
            return
        px, py = mapper.logical_to_pixel_point(lx, ly)
        px = clamp(px, self.selection.left + 4, max(self.selection.left + 4, self.selection.right - 24))
        py = clamp(py, self.selection.top + 4, max(self.selection.top + 4, self.selection.bottom - 24))
        self.text_anchor_px = (px, py)
        avail_w_logical = max(120.0, float(self.selection.right - px - 6) / mapper.sx)
        editor_w_logical = min(avail_w_logical, 360.0)
        self.text_max_width_px = editor_w_logical * mapper.sx

        elx, ely = mapper.pixel_to_logical_point(px, py)
        self.text_view.get_buffer().set_text("")
        self._apply_text_view_style()
        self.text_view.set_size_request(int(round(editor_w_logical)), 34)
        self.fixed.move(self.text_view, elx, ely)
        self.text_view.set_visible(True)
        self.state = "TEXT_EDITING"
        self.text_view.grab_focus()
        self.canvas.queue_draw()

    def _commit_text_editor(self) -> None:
        if self.state != "TEXT_EDITING" or not self.text_view.get_visible():
            return
        buf = self.text_view.get_buffer()
        start, end = buf.get_bounds()
        text = buf.get_text(start, end, False).strip("\n")
        self.text_view.set_visible(False)
        buf.set_text("")
        self.state = "ANNOTATING" if self.active_tool else "SELECTED"
        if text.strip() and self.doc is not None:
            self.doc.push(
                TextOp(
                    x=self.text_anchor_px[0],
                    y=self.text_anchor_px[1],
                    text=text,
                    color=self._current_color(),
                    font_size_px=self._current_font_size_px(),
                    font_family=self.text_font_family,
                    max_width_px=self.text_max_width_px,
                )
            )
            self._rebuild_display_texture_if_needed()
            self._sync_toolbar_state()
        self.canvas.grab_focus()
        self.canvas.queue_draw()

    def _cancel_text_editor(self) -> None:
        if self.text_view.get_visible():
            self.text_view.get_buffer().set_text("")
            self.text_view.set_visible(False)
        if self.state == "TEXT_EDITING":
            self.state = "ANNOTATING" if self.active_tool else "SELECTED"
            self.canvas.grab_focus()
            self.canvas.queue_draw()

    def _on_text_view_key_pressed(
        self,
        _ctrl: Gtk.EventControllerKey,
        keyval: int,
        _keycode: int,
        state: Gdk.ModifierType,
    ) -> bool:
        if self.state != "TEXT_EDITING":
            return False
        ctrl_down = bool(state & Gdk.ModifierType.CONTROL_MASK)
        # Keep only Ctrl+Enter on TextView to prevent newline insertion; Escape is handled
        # at the parent window BUBBLE phase so Fcitx5 IM consumes Escape first during composition.
        if ctrl_down and keyval in (Gdk.KEY_Return, Gdk.KEY_KP_Enter):
            self._commit_text_editor()
            return True
        return False

    # ------------------------------------------------------------------
    # Pointer & Keyboard Handlers
    # ------------------------------------------------------------------

    def _on_right_click_capture(
        self, gesture: Gtk.GestureClick, _n_press: int, _x: float, _y: float
    ) -> None:
        gesture.set_state(Gtk.EventSequenceState.CLAIMED)
        self.dismiss()

    def _hit_test_handle(self, lx: float, ly: float) -> str:
        mapper = self._current_mapper()
        if mapper is None or self.selection is None:
            return ""
        slx, sly, slw, slh = mapper.pixel_box_to_logical_rect(self.selection)
        positions = _handle_positions_logical(slx, sly, slw, slh)
        best_name = ""
        best_dist = HANDLE_HIT_RADIUS_LOGICAL
        for name in HANDLES:
            hx, hy = positions[name]
            d = math.hypot(lx - hx, ly - hy)
            if d <= best_dist:
                best_dist = d
                best_name = name
        return best_name

    def _on_left_pressed(
        self, _gesture: Gtk.GestureClick, n_press: int, lx: float, ly: float
    ) -> None:
        mapper = self._current_mapper()
        if mapper is None or self.doc is None:
            return
        self.pointer_logical = (lx, ly)
        self.pointer_inside = True

        if self.state == "TEXT_EDITING":
            self._commit_text_editor()
            if self.active_tool != "text":
                return

        px, py = mapper.logical_to_pixel_point(lx, ly)

        if self.state == "HOVER":
            self.drag_mode = "hover_pending"
            self.drag_start_logical = (lx, ly)
            if self.snapper is not None:
                self.hovered_box = self.snapper.hit_test_pixel(px, py)
            return

        if self.selection is not None:
            handle = self._hit_test_handle(lx, ly)
            if handle:
                self.drag_mode = "resize"
                self.drag_handle = handle
                self.drag_start_logical = (lx, ly)
                self.drag_start_box = self.selection
                if self.toolbar.get_visible():
                    self.toolbar.set_visible(False)
                    self.canvas.queue_draw()
                return

            if self.active_tool is not None:
                if self.active_tool == "text":
                    if self.selection.contains(px, py):
                        self._open_text_editor(lx, ly)
                    return
                self.drag_mode = "draw"
                self.drag_start_logical = (lx, ly)
                self.brush_points = [(px, py)]
                self._update_active_draw_op(px, py, px, py)
                self.canvas.queue_draw()
                return

            if self.selection.contains(px, py):
                if n_press == 2:
                    self._commit_and_copy()
                    return
                self.drag_mode = "move"
                self.drag_start_logical = (lx, ly)
                self.drag_start_box = self.selection
                if self.toolbar.get_visible():
                    self.toolbar.set_visible(False)
                    self.canvas.queue_draw()
                return

            self.drag_mode = "new_rect"
            self.drag_start_logical = (lx, ly)
            self.state = "DRAGGING"
            self.toolbar.set_visible(False)
            self.selection = mapper.logical_drag_to_pixel_box(lx, ly, lx, ly)
            self.canvas.queue_draw()

    def _on_motion(self, _ctrl: Gtk.EventControllerMotion, lx: float, ly: float) -> None:
        mapper = self._current_mapper()
        if mapper is None or self.doc is None:
            return
        self.pointer_logical = (lx, ly)
        self.pointer_inside = True
        px, py = mapper.logical_to_pixel_point(lx, ly)

        if self.drag_mode == "hover_pending":
            dist = math.hypot(lx - self.drag_start_logical[0], ly - self.drag_start_logical[1])
            if dist >= DRAG_THRESHOLD_LOGICAL:
                self.drag_mode = "new_rect"
                self.state = "DRAGGING"
                self.selection = mapper.logical_drag_to_pixel_box(
                    self.drag_start_logical[0], self.drag_start_logical[1], lx, ly
                )
                self.canvas.queue_draw()
            return

        if self.drag_mode == "new_rect":
            self.selection = mapper.logical_drag_to_pixel_box(
                self.drag_start_logical[0], self.drag_start_logical[1], lx, ly
            )
            self.canvas.queue_draw()
            return

        if self.drag_mode == "move" and self.drag_start_box is not None:
            dx_px = int(round((lx - self.drag_start_logical[0]) * mapper.sx))
            dy_px = int(round((ly - self.drag_start_logical[1]) * mapper.sy))
            new_box = self.drag_start_box.moved(dx_px, dy_px, self.doc.width, self.doc.height)
            if new_box != self.selection:
                self.selection = new_box
                self.canvas.queue_draw()
            return

        if self.drag_mode == "resize" and self.drag_start_box is not None:
            dx_px = int(round((lx - self.drag_start_logical[0]) * mapper.sx))
            dy_px = int(round((ly - self.drag_start_logical[1]) * mapper.sy))
            new_box = self.drag_start_box.resized(
                self.drag_handle, dx_px, dy_px, self.doc.width, self.doc.height
            )
            if new_box != self.selection:
                self.selection = new_box
                self.canvas.queue_draw()
            return

        if self.drag_mode == "draw":
            sx0, sy0 = mapper.logical_to_pixel_point(
                self.drag_start_logical[0], self.drag_start_logical[1]
            )
            if self.active_tool == "brush":
                last_x, last_y = self.brush_points[-1]
                if math.hypot(px - last_x, py - last_y) >= 2.0:
                    self.brush_points.append((px, py))
            self._update_active_draw_op(sx0, sy0, px, py)
            self.canvas.queue_draw()
            return

        if self.state == "HOVER" and self.snapper is not None:
            self.hovered_box = self.snapper.hit_test_pixel(px, py)
            self._set_canvas_cursor("crosshair")
            self.canvas.queue_draw()
        elif self.selection is not None and self.state in ("SELECTED", "ANNOTATING"):
            handle = self._hit_test_handle(lx, ly)
            if handle:
                self._set_canvas_cursor(HANDLE_CURSORS[handle])
            elif self.active_tool == "text" and self.selection.contains(px, py):
                self._set_canvas_cursor("text")
            elif self.active_tool is not None:
                self._set_canvas_cursor("crosshair")
            elif self.selection.contains(px, py):
                self._set_canvas_cursor("move")
            else:
                self._set_canvas_cursor("crosshair")

    def _on_motion_leave(self, _ctrl: Gtk.EventControllerMotion) -> None:
        self.pointer_inside = False
        if self.state == "HOVER":
            self.canvas.queue_draw()

    def _on_left_released(
        self, _gesture: Gtk.GestureClick, _n_press: int, lx: float, ly: float
    ) -> None:
        mapper = self._current_mapper()
        if mapper is None or self.doc is None:
            return

        mode = self.drag_mode
        self.drag_mode = ""
        self.drag_handle = ""
        self.drag_start_box = None

        if mode == "hover_pending":
            if self.hovered_box is not None and self.hovered_box.width >= MIN_SELECTION_PX:
                self.selection = self.hovered_box
                self.state = "SELECTED"
                self._position_toolbar()
                self.canvas.queue_draw()
            return

        if mode == "new_rect":
            box = mapper.logical_drag_to_pixel_box(
                self.drag_start_logical[0], self.drag_start_logical[1], lx, ly
            )
            if box.width < MIN_SELECTION_PX or box.height < MIN_SELECTION_PX:
                self.selection = None
                self.state = "HOVER"
                self.toolbar.set_visible(False)
            else:
                self.selection = box
                self.state = "ANNOTATING" if self.active_tool else "SELECTED"
                self._position_toolbar()
            self.canvas.queue_draw()
            return

        if mode in ("move", "resize"):
            self._position_toolbar()
            self.canvas.queue_draw()
            return

        if mode == "draw":
            if is_valid_annotation_op(self.active_draw_op):
                assert self.active_draw_op is not None
                self.doc.push(self.active_draw_op)
                self._rebuild_display_texture_if_needed()
            self.active_draw_op = None
            self.brush_points = []
            self._clear_live_patch()
            self._sync_toolbar_state()
            self.canvas.queue_draw()

    def _update_active_draw_op(self, px0: float, py0: float, px1: float, py1: float) -> None:
        mapper = self._current_mapper()
        if self.doc is None or mapper is None or self.active_tool is None:
            return
        col = self._current_color()
        stroke = self._current_stroke_px()
        tool = self.active_tool
        op: AnnotationOp | None = None
        if tool == "rect":
            op = RectOp(px0, py0, px1, py1, col, stroke)
        elif tool == "arrow":
            op = ArrowOp(px0, py0, px1, py1, col, stroke)
        elif tool == "brush":
            op = BrushOp(tuple(self.brush_points), col, stroke)
        elif tool == "redact":
            op = RedactOp(px0, py0, px1, py1, col)
        elif tool == "mosaic":
            block_px = (10, 16, 24)[self.stroke_index]
            op = MosaicOp(px0, py0, px1, py1, block_px=block_px)

        self.active_draw_op = op
        if op is None:
            self._clear_live_patch()
            return

        if isinstance(op, MosaicOp):
            self._update_live_mosaic_preview(op)
        else:
            patch = render_live_vector_op_patch(op, self.doc.width, self.doc.height)
            if patch is None:
                self._clear_live_patch()
            else:
                pbox, raw = patch
                self.live_patch_texture = _bgra_premult_to_gdk_texture(pbox.width, pbox.height, raw)
                self.live_patch_box = pbox

    def _update_live_mosaic_preview(self, op: MosaicOp) -> None:
        if self.doc is None:
            return
        w, h = self.doc.source.size
        left = int(clamp(math.floor(min(op.x0, op.x1)), 0, w))
        top = int(clamp(math.floor(min(op.y0, op.y1)), 0, h))
        right = int(clamp(math.ceil(max(op.x0, op.x1)), left, w))
        bottom = int(clamp(math.ceil(max(op.y0, op.y1)), top, h))
        rw = right - left
        rh = bottom - top
        if rw < 2 or rh < 2:
            self._clear_live_patch()
            return
        patch = self.doc.source.crop((left, top, right, bottom))
        block = max(4, int(op.block_px))
        small_w = max(1, (rw + block - 1) // block)
        small_h = max(1, (rh + block - 1) // block)
        pixelated = patch.resize((small_w, small_h), resample=Image.Resampling.BOX).resize(
            (rw, rh), resample=Image.Resampling.NEAREST
        )
        self.live_patch_texture = _pil_to_gdk_texture(pixelated)
        self.live_patch_box = PixelBox(left, top, right, bottom)

    def _on_window_key_pressed(
        self,
        _ctrl: Gtk.EventControllerKey,
        keyval: int,
        _keycode: int,
        state: Gdk.ModifierType,
    ) -> bool:
        if self.state == "IDLE":
            return False

        if self.state == "TEXT_EDITING":
            # Only fires if Gtk.TextView + Fcitx5 IM did not consume Escape during composition
            if keyval == Gdk.KEY_Escape:
                self._cancel_text_editor()
                return True
            return False

        ctrl_down = bool(state & Gdk.ModifierType.CONTROL_MASK)
        shift_down = bool(state & Gdk.ModifierType.SHIFT_MASK)

        if keyval == Gdk.KEY_Escape:
            self.dismiss()
            return True

        if keyval in (Gdk.KEY_Return, Gdk.KEY_KP_Enter):
            if self.selection is None and self.hovered_box is not None:
                self.selection = self.hovered_box
            if self.selection is not None:
                self._commit_and_copy()
            return True

        if ctrl_down and keyval in (Gdk.KEY_c, Gdk.KEY_C):
            if self.selection is not None:
                self._commit_and_copy()
                return True

        if ctrl_down and keyval in (Gdk.KEY_s, Gdk.KEY_S):
            if self.selection is not None:
                self._commit_and_save()
                return True

        if ctrl_down and keyval in (Gdk.KEY_z, Gdk.KEY_Z):
            if shift_down:
                self._do_redo()
            else:
                self._do_undo()
            return True

        if ctrl_down and keyval in (Gdk.KEY_y, Gdk.KEY_Y):
            self._do_redo()
            return True

        if self.selection is not None and self.doc is not None and not ctrl_down:
            step = 10 if shift_down else 1
            dx, dy = 0, 0
            if keyval == Gdk.KEY_Left:
                dx = -step
            elif keyval == Gdk.KEY_Right:
                dx = step
            elif keyval == Gdk.KEY_Up:
                dy = -step
            elif keyval == Gdk.KEY_Down:
                dy = step
            if dx != 0 or dy != 0:
                self.selection = self.selection.moved(dx, dy, self.doc.width, self.doc.height)
                self._position_toolbar()
                self.canvas.queue_draw()
                return True

        if not ctrl_down and self.selection is not None:
            if keyval in (Gdk.KEY_h, Gdk.KEY_H):
                self._on_hd_toggle()
                return True
            tool_map = {
                Gdk.KEY_r: "rect",
                Gdk.KEY_R: "rect",
                Gdk.KEY_a: "arrow",
                Gdk.KEY_A: "arrow",
                Gdk.KEY_b: "brush",
                Gdk.KEY_B: "brush",
                Gdk.KEY_m: "mosaic",
                Gdk.KEY_M: "mosaic",
                Gdk.KEY_x: "redact",
                Gdk.KEY_X: "redact",
                Gdk.KEY_t: "text",
                Gdk.KEY_T: "text",
            }
            if keyval in tool_map:
                self._on_tool_clicked(self.tool_buttons[tool_map[keyval]], tool_map[keyval])
                return True

        return False

    # ------------------------------------------------------------------
    # Clipboard & Export
    # ------------------------------------------------------------------

    def _publish_clipboard(self, png_bytes: bytes) -> bool:
        """Publish PNG to Wayland clipboard while overlay still holds focus."""
        published = False
        if self.app.daemon_mode:
            display = Gdk.Display.get_default()
            if display is not None:
                clipboard = display.get_clipboard()
                provider = Gdk.ContentProvider.new_for_bytes(
                    "image/png", GLib.Bytes.new(png_bytes)
                )
                if clipboard.set_content(provider):
                    self.app.last_clipboard_provider = provider
                    published = True

        if not published:
            try:
                proc = subprocess.Popen(
                    ["wl-copy", "--type", "image/png"],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                try:
                    proc.communicate(input=png_bytes, timeout=2.0)
                except subprocess.TimeoutExpired:
                    pass
                published = True
            except OSError as exc:
                print(f"[smart-shot] wl-copy fallback failed: {exc}", file=sys.stderr)
        return published

    def _commit_and_copy(self) -> None:
        self._commit_text_editor()
        if self.doc is None or self.selection is None:
            self.dismiss()
            return
        try:
            png_bytes = self.doc.export_cropped_png_bytes(
                self.selection,
                export_scale=self.export_scale,
                monitor_scale=self.monitor_scale,
            )
            self._publish_clipboard(png_bytes)
        except Exception as exc:
            print(f"[smart-shot] Export failed: {exc}", file=sys.stderr)
        self.dismiss()

    def _commit_and_save(self) -> None:
        self._commit_text_editor()
        if self.doc is None or self.selection is None:
            self.dismiss()
            return
        try:
            png_bytes = self.doc.export_cropped_png_bytes(
                self.selection,
                export_scale=self.export_scale,
                monitor_scale=self.monitor_scale,
            )
            self._publish_clipboard(png_bytes)
            out_dir = Path.home() / "Pictures" / "Screenshots"
            out_dir.mkdir(parents=True, exist_ok=True)
            stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
            out_path = out_dir / f"SmartShot-{stamp}.png"
            counter = 1
            while out_path.exists():
                out_path = out_dir / f"SmartShot-{stamp}-{counter}.png"
                counter += 1
            out_path.write_bytes(png_bytes)
        except Exception as exc:
            print(f"[smart-shot] Save failed: {exc}", file=sys.stderr)
        self.dismiss()

    # ------------------------------------------------------------------
    # Pure GSK GPU Rendering (Zero python3-gi-cairo Required)
    # ------------------------------------------------------------------

    @staticmethod
    def _append_rect_border(
        snapshot: Gtk.Snapshot,
        x: float,
        y: float,
        w: float,
        h: float,
        width: float,
        color: Gdk.RGBA,
        radius: float = 0.0,
    ) -> None:
        if w <= 0 or h <= 0:
            return
        rr = _make_rounded_rect(x, y, w, h, radius)
        snapshot.append_border(rr, [width, width, width, width], [color, color, color, color])

    def on_snapshot(self, snapshot: Gtk.Snapshot, w: float, h: float) -> None:
        mapper = self._sync_mapper_to_allocation(w, h)
        if mapper is None or self.doc is None or self.display_texture is None:
            return

        # 1 & 2. Render 1:1 physical-pixel background + live patch via GskTextureNode (append_texture)
        # inside physical pixel space. Avoid GskTextureScaleNode, which forces a 1.0x logical
        # offscreen downsample + 1.25x bilinear upscale whenever surface scale != 1.0.
        snapshot.save()
        snapshot.scale(1.0 / mapper.sx, 1.0 / mapper.sy)
        snapshot.append_texture(
            self.display_texture,
            _make_rect(0.0, 0.0, float(self.doc.width), float(self.doc.height)),
        )
        if self.live_patch_texture is not None and self.live_patch_box is not None:
            pbox = self.live_patch_box
            snapshot.append_texture(
                self.live_patch_texture,
                _make_rect(
                    float(pbox.left), float(pbox.top), float(pbox.width), float(pbox.height)
                ),
            )
        snapshot.restore()

        # 3. Scrim mask, selection border, handles, and dimension pill
        active_box = self.selection if self.selection is not None else self.hovered_box
        if active_box is not None and active_box.width > 0 and active_box.height > 0:
            slx, sly, slw, slh = mapper.pixel_box_to_logical_rect(active_box)
            if sly > 0:
                snapshot.append_color(COLOR_SCRIM, _make_rect(0.0, 0.0, w, sly))
            bot_h = h - (sly + slh)
            if bot_h > 0:
                snapshot.append_color(COLOR_SCRIM, _make_rect(0.0, sly + slh, w, bot_h))
            if slx > 0:
                snapshot.append_color(COLOR_SCRIM, _make_rect(0.0, sly, slx, slh))
            right_w = w - (slx + slw)
            if right_w > 0:
                snapshot.append_color(COLOR_SCRIM, _make_rect(slx + slw, sly, right_w, slh))

            self._append_rect_border(snapshot, slx, sly, slw, slh, 2.0, COLOR_ACCENT)

            if self.selection is not None and self.state in ("SELECTED", "ANNOTATING", "TEXT_EDITING"):
                side = HANDLE_DRAW_HALF_LOGICAL * 2.0
                for hx, hy in _handle_positions_logical(slx, sly, slw, slh).values():
                    rx = hx - HANDLE_DRAW_HALF_LOGICAL
                    ry = hy - HANDLE_DRAW_HALF_LOGICAL
                    snapshot.append_color(COLOR_WHITE, _make_rect(rx, ry, side, side))
                    self._append_rect_border(snapshot, rx, ry, side, side, 1.5, COLOR_HANDLE_BORDER)

            self._draw_size_pill(snapshot, slx, sly, active_box.width, active_box.height, w, h)
        else:
            snapshot.append_color(COLOR_SCRIM_IDLE, _make_rect(0.0, 0.0, w, h))

        # 4. Pixel magnifier loupe during HOVER and DRAGGING
        if self.pointer_inside and self.state in ("HOVER", "DRAGGING"):
            self._draw_loupe(snapshot, mapper, w, h)

    def _draw_size_pill(
        self,
        snapshot: Gtk.Snapshot,
        slx: float,
        sly: float,
        pw: int,
        ph: int,
        stage_w: float,
        stage_h: float,
    ) -> None:
        eff_scale = (
            self.doc.effective_export_scale(
                PixelBox(0, 0, pw, ph), self.export_scale
            )
            if self.doc is not None
            else 1
        )
        if eff_scale > 1:
            text_str = f"{pw} × {ph} px · 输出 {pw * eff_scale} × {ph * eff_scale}"
        else:
            text_str = f"{pw} × {ph} px"
        layout = self.canvas.create_pango_layout(text_str)
        layout.set_font_description(FONT_DESC_PILL)
        ink_w, ink_h = layout.get_pixel_size()
        pad_x, pad_y = 8.0, 4.0
        box_w = float(ink_w) + pad_x * 2.0
        box_h = float(ink_h) + pad_y * 2.0
        bx = clamp(slx, 6.0, max(6.0, stage_w - box_w - 6.0))
        by = sly - box_h - 6.0
        if by < 6.0:
            by = clamp(sly + 8.0, 6.0, max(6.0, stage_h - box_h - 6.0))

        rr = _make_rounded_rect(bx, by, box_w, box_h, 6.0)
        snapshot.push_rounded_clip(rr)
        snapshot.append_color(COLOR_PILL_BG, _make_rect(bx, by, box_w, box_h))
        snapshot.pop()

        snapshot.save()
        pt = Graphene.Point()
        pt.x = bx + pad_x
        pt.y = by + pad_y
        snapshot.translate(pt)
        snapshot.append_layout(layout, COLOR_TEXT_LIGHT)
        snapshot.restore()

    def _draw_loupe(
        self,
        snapshot: Gtk.Snapshot,
        mapper: CoordinateMapper,
        stage_w: float,
        stage_h: float,
    ) -> None:
        if self.doc is None:
            return
        lx, ly = self.pointer_logical
        px_f, py_f = mapper.logical_to_pixel_point(lx, ly)
        px = int(clamp(math.floor(px_f), 0, self.doc.width - 1))
        py = int(clamp(math.floor(py_f), 0, self.doc.height - 1))

        half = LOUPE_ZOOM_SAMPLES // 2
        px_cell = max(8, int(round((LOUPE_SIZE_LOGICAL * mapper.sx) / LOUPE_ZOOM_SAMPLES)))
        px_size = px_cell * LOUPE_ZOOM_SAMPLES
        loupe_w_logical = px_size / mapper.sx
        loupe_h_logical = px_size / mapper.sy

        if self._cached_loupe_key != (px, py, px_size) or self._cached_loupe_tex is None:
            patch = Image.new("RGBA", (LOUPE_ZOOM_SAMPLES, LOUPE_ZOOM_SAMPLES), (15, 23, 42, 255))
            src_l = max(0, px - half)
            src_t = max(0, py - half)
            src_r = min(self.doc.width, px + half + 1)
            src_b = min(self.doc.height, py + half + 1)
            if src_r > src_l and src_b > src_t:
                sub = self.doc.source.crop((src_l, src_t, src_r, src_b))
                patch.paste(sub, (src_l - (px - half), src_t - (py - half)))
            zoomed = patch.resize((px_size, px_size), resample=Image.Resampling.NEAREST)
            r, g, b, _a = self.doc.source.getpixel((px, py))
            self._cached_loupe_key = (px, py, px_size)
            self._cached_loupe_tex = _pil_to_gdk_texture(zoomed)
            self._cached_loupe_rgb = (r, g, b)

        r, g, b = self._cached_loupe_rgb
        tex = self._cached_loupe_tex
        info_h = 40.0 if self.state == "HOVER" else 24.0
        total_w = loupe_w_logical
        total_h = loupe_h_logical + info_h
        offset = 18.0
        bx = lx + offset
        by = ly + offset
        if bx + total_w + 8.0 > stage_w:
            bx = lx - offset - total_w
        if by + total_h + 8.0 > stage_h:
            by = ly - offset - total_h
        bx = clamp(bx, 6.0, max(6.0, stage_w - total_w - 6.0))
        by = clamp(by, 6.0, max(6.0, stage_h - total_h - 6.0))

        px_bx = int(round(bx * mapper.sx))
        px_by = int(round(by * mapper.sy))
        bx = px_bx / mapper.sx
        by = px_by / mapper.sy

        snapshot.save()
        snapshot.scale(1.0 / mapper.sx, 1.0 / mapper.sy)
        snapshot.append_texture(
            tex,
            _make_rect(float(px_bx), float(px_by), float(px_size), float(px_size)),
        )
        snapshot.restore()

        # Crosshair lines over zoomed pixels
        cell_x = loupe_w_logical / LOUPE_ZOOM_SAMPLES
        cell_y = loupe_h_logical / LOUPE_ZOOM_SAMPLES
        cx = bx + (half + 0.5) * cell_x
        cy = by + (half + 0.5) * cell_y
        snapshot.append_color(COLOR_CROSSHAIR, _make_rect(cx - 0.6, by, 1.2, loupe_h_logical))
        snapshot.append_color(COLOR_CROSSHAIR, _make_rect(bx, cy - 0.6, loupe_w_logical, 1.2))

        # Footer background & coords/color readout (+ concise control hint in HOVER)
        snapshot.append_color(COLOR_LOUPE_BG, _make_rect(bx, by + loupe_h_logical, total_w, info_h))
        footer_text = f"{px},{py} #{r:02X}{g:02X}{b:02X}"
        if self.state == "HOVER":
            footer_text += "\n左键选定 · 右键取消"
        layout = self.canvas.create_pango_layout(footer_text)
        layout.set_font_description(FONT_DESC_LOUPE)
        snapshot.save()
        pt = Graphene.Point()
        pt.x = bx + 6.0
        pt.y = by + loupe_h_logical + 4.0
        snapshot.translate(pt)
        snapshot.append_layout(layout, COLOR_TEXT_LIGHT)
        snapshot.restore()

        self._append_rect_border(snapshot, bx, by, total_w, total_h, 1.5, COLOR_LOUPE_BORDER)


class SmartShotApplication(Adw.Application):
    """Resident Adw.Application managing IPC server, overlay window, and clipboard."""

    def __init__(
        self,
        daemon_mode: bool = True,
        preview_image: Path | None = None,
        runtime_dir_override: Path | None = None,
    ) -> None:
        flags = (
            Gio.ApplicationFlags.NON_UNIQUE
            if preview_image is not None
            else Gio.ApplicationFlags.FLAGS_NONE
        )
        ensure_app_identity()
        super().__init__(application_id=APP_ID, flags=flags)
        self.daemon_mode = daemon_mode
        self.preview_image = preview_image
        self.runtime_dir_override = runtime_dir_override
        self.overlay_window: SmartShotWindow | None = None
        self.ipc_server: ControlSocketServer | None = None
        self.io_watch_id: int = 0
        self._warmup_idle_id: int = 0
        self.last_clipboard_provider: Gdk.ContentProvider | None = None
        self._css_loaded = False

    def do_startup(self) -> None:
        ensure_app_identity()
        Adw.Application.do_startup(self)
        if not self._css_loaded:
            display = Gdk.Display.get_default()
            if display is not None:
                prov = Gtk.CssProvider()
                prov.load_from_string(OVERLAY_CSS)
                Gtk.StyleContext.add_provider_for_display(
                    display, prov, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION + 1
                )
            self._css_loaded = True

        self.overlay_window = SmartShotWindow(self)

        if self.daemon_mode:
            self.hold()
            runtime_dir = get_runtime_dir(self.runtime_dir_override)
            self.ipc_server = ControlSocketServer(
                runtime_dir=runtime_dir,
                on_capture=self._on_ipc_capture,
                on_cancel=self._on_ipc_cancel,
            )
            fd = self.ipc_server.start()
            self.io_watch_id = GLib.io_add_watch(
                fd, GLib.IOCondition.IN, self._on_socket_readable
            )
            self._warmup_idle_id = GLib.idle_add(self._on_warmup_idle)

    def _on_warmup_idle(self) -> bool:
        self._warmup_idle_id = 0
        if self.overlay_window is not None:
            self.overlay_window.warmup_graphics()
        return False

    def do_activate(self) -> None:
        if self.preview_image is not None and self.overlay_window is not None:
            png_bytes = self.preview_image.read_bytes()
            with Image.open(io.BytesIO(png_bytes)) as img:
                pw, ph = img.size
            display = Gdk.Display.get_default()
            lw, lh = float(pw), float(ph)
            scale = 1.0
            if display is not None and display.get_monitors().get_n_items() > 0:
                mon = display.get_monitors().get_item(0)
                geom = mon.get_geometry()
                lw, lh = float(geom.width), float(geom.height)
                scale = pw / lw if lw > 0 else 1.0
            payload = CapturePayload(
                action="capture",
                session="preview_session",
                monitor_index=0,
                logical_bounds=(0.0, 0.0, lw, lh),
                pixel_size=(pw, ph),
                scale=scale,
                windows_topmost_first=(
                    {"rect": [120, 80, max(300, lw * 0.5), max(220, lh * 0.5)], "wm_class": "demo"},
                ),
            )
            self.overlay_window.begin_session(payload, png_bytes)

    def do_shutdown(self) -> None:
        if self._warmup_idle_id:
            GLib.source_remove(self._warmup_idle_id)
            self._warmup_idle_id = 0
        if self.io_watch_id:
            GLib.source_remove(self.io_watch_id)
            self.io_watch_id = 0
        if self.ipc_server is not None:
            self.ipc_server.stop()
            self.ipc_server = None
        if self.daemon_mode:
            try:
                cleanup_stale_captures(get_runtime_dir(self.runtime_dir_override), 0.0)
            except OSError:
                pass
        Adw.Application.do_shutdown(self)

    def _on_socket_readable(self, _source: int, _cond: GLib.IOCondition) -> bool:
        if self.ipc_server is not None:
            self.ipc_server.handle_incoming()
        return True

    def _on_ipc_capture(self, payload: CapturePayload, png_bytes: bytes) -> None:
        if self.overlay_window is not None:
            self.overlay_window.begin_session(payload, png_bytes)

    def _on_ipc_cancel(self) -> None:
        if self.overlay_window is not None:
            self.overlay_window.dismiss()
