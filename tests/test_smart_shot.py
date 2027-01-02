#!/usr/bin/env python3
"""Automated unit, fractional-scale pixel fidelity, annotation, and IPC security tests for SmartShot."""

from __future__ import annotations

import io
import json
import math
import os
import socket
import stat
import sys
import tempfile
import unittest
import warnings
from pathlib import Path

from PIL import Image

REPO_ROOT = Path(__file__).resolve().parent.parent
SMART_SHOT_LIB = REPO_ROOT / "scripts" / "lib"
if str(SMART_SHOT_LIB) not in sys.path:
    sys.path.insert(0, str(SMART_SHOT_LIB))

from smart_shot.ipc import (  # noqa: E402
    ControlSocketServer,
    cleanup_stale_captures,
    consume_capture_png,
    ensure_secure_runtime_dir,
    parse_ipc_payload,
)
from smart_shot.model import (  # noqa: E402
    PALETTE,
    AnnotationDocument,
    ArrowOp,
    BrushOp,
    CoordinateMapper,
    MosaicOp,
    PixelBox,
    RectOp,
    RedactOp,
    TextOp,
    WindowSnapper,
)


def make_checkerboard_image(width: int = 2560, height: int = 1440) -> Image.Image:
    """Create a 1px physical checkerboard with colored corner/edge markers (Astra §3.3 test)."""
    img = Image.new("RGBA", (width, height))
    px = img.load()
    assert px is not None
    # Fast striped pattern + 1px checkerboard patch across key areas & all 4 borders
    for y in range(height):
        for x in range(width):
            if (x + y) & 1:
                px[x, y] = (230, 235, 245, 255)
            else:
                px[x, y] = (25, 30, 40, 255)
    # Distinct corner/edge markers at exact physical borders
    px[0, 0] = (255, 0, 0, 255)
    px[width - 1, 0] = (0, 255, 0, 255)
    px[0, height - 1] = (0, 0, 255, 255)
    px[width - 1, height - 1] = (255, 255, 0, 255)
    return img


class SmartShotModelTest(unittest.TestCase):
    def test_fractional_scale_1_25x_checkerboard_byte_exact_crops(self) -> None:
        # Use 640x360 logical @ 1.25x -> 800x450 physical (fast, exact same 1.25x ratio)
        mapper = CoordinateMapper(640.0, 360.0, 800, 450)
        self.assertAlmostEqual(mapper.sx, 1.25)
        self.assertAlmostEqual(mapper.sy, 1.25)

        src = make_checkerboard_image(800, 450)
        doc = AnnotationDocument(src)

        # Test interior fractional-coordinate selection + all 4 physical monitor edges
        logical_rects = [
            (0.0, 0.0, 100.2, 80.4),          # Top-left edge
            (540.4, 0.0, 99.6, 75.2),         # Top-right edge
            (0.0, 280.4, 120.4, 79.6),        # Bottom-left edge
            (500.2, 260.2, 139.8, 99.8),      # Bottom-right edge
            (101.3, 73.7, 213.5, 141.9),      # Interior odd fractional coordinates
            (0.0, 0.0, 640.0, 360.0),         # Full monitor
        ]
        for lx, ly, lw, lh in logical_rects:
            box = mapper.logical_rect_to_pixel_box(lx, ly, lw, lh)
            self.assertGreaterEqual(box.left, 0)
            self.assertGreaterEqual(box.top, 0)
            self.assertLessEqual(box.right, 800)
            self.assertLessEqual(box.bottom, 450)

            png_bytes = doc.export_cropped_png_bytes(box)
            out_img = Image.open(io.BytesIO(png_bytes)).convert("RGBA")
            expected = src.crop(box.as_tuple())
            self.assertEqual(out_img.size, expected.size)
            self.assertEqual(
                out_img.tobytes(),
                expected.tobytes(),
                f"Pixel mismatch on 1.25x crop for logical rect {(lx, ly, lw, lh)} -> {box}",
            )

    def test_window_snapper_topmost_first_and_fallback(self) -> None:
        mapper = CoordinateMapper(2048.0, 1152.0, 2560, 1440)
        windows = [
            {"rect": [100, 100, 400, 300], "wm_class": "top-dialog"},
            {"rect": [50, 50, 800, 600], "wm_class": "back-browser"},
        ]
        snapper = WindowSnapper(mapper, windows)

        # Overlap region hits topmost window (100*1.25=125 .. 500*1.25=625)
        hit_top = snapper.hit_test_pixel(200, 200)
        self.assertEqual(hit_top, PixelBox(125, 125, 625, 500))

        # Outside top dialog but inside back browser hits back browser
        hit_back = snapper.hit_test_pixel(700, 500)
        self.assertEqual(hit_back, PixelBox(62, 62, 1063, 813))

        # Empty desktop falls back to full monitor
        hit_empty = snapper.hit_test_pixel(2400, 1300)
        self.assertEqual(hit_empty, PixelBox(0, 0, 2560, 1440))

    def test_selection_move_resize_and_clamp(self) -> None:
        box = PixelBox(100, 100, 300, 250)
        moved = box.moved(5000, -5000, 800, 600)
        self.assertEqual(moved, PixelBox(600, 0, 800, 150))
        self.assertEqual((moved.width, moved.height), (200, 150))

        # Flipped drag normalizes cleanly
        flipped = box.resized("nw", 400, 300, 800, 600)
        self.assertEqual(flipped, PixelBox(300, 250, 500, 400))

    def test_annotation_ops_undo_redo_and_mosaic_redact_fidelity(self) -> None:
        src = Image.new("RGBA", (320, 240), (240, 240, 240, 255))
        # Paint a high-contrast sensitive strip in source
        px = src.load()
        assert px is not None
        for y in range(40, 80):
            for x in range(40, 120):
                px[x, y] = (255, 0, 0, 255) if (x & 1) else (0, 0, 255, 255)

        doc = AnnotationDocument(src)
        doc.push(RectOp(10, 10, 150, 150, (0.94, 0.27, 0.27, 1.0), 4.0))
        doc.push(ArrowOp(20, 200, 180, 180, (0.13, 0.77, 0.37, 1.0), 5.0))
        doc.push(BrushOp(((10, 220), (40, 210), (70, 225)), (0.23, 0.51, 0.96, 1.0), 4.0))
        doc.push(MosaicOp(40, 40, 120, 80, block_px=16))
        doc.push(RedactOp(160, 40, 240, 90, (0.0, 0.0, 0.0, 1.0)))
        doc.push(TextOp(20, 100, "中文测试 ABC", (0.94, 0.27, 0.27, 1.0), 22.0, "Microsoft YaHei UI", 200.0))

        rendered = doc.render_full_image()
        self.assertEqual(rendered.size, (320, 240))
        # Redact box must be 100% opaque solid black
        self.assertEqual(rendered.getpixel((200, 65)), (0, 0, 0, 255))
        # Mosaic averaged alternating red/blue into uniform purple block (~127, 0, 127)
        mr, mg, mb, ma = rendered.getpixel((60, 60))
        self.assertEqual(ma, 255)
        self.assertGreater(mr, 80)
        self.assertGreater(mb, 80)
        self.assertLess(mg, 20)

        # Undo & redo work cleanly
        self.assertTrue(doc.undo())
        self.assertEqual(len(doc.ops), 5)
        self.assertTrue(doc.redo())
        self.assertEqual(len(doc.ops), 6)

        # Export cropped PNG succeeds and is valid PNG
        png_bytes = doc.export_cropped_png_bytes(PixelBox(0, 0, 320, 240))
        out = Image.open(io.BytesIO(png_bytes))
        self.assertEqual(out.size, (320, 240))

        # Verify Chinese text pixels actually rendered (differs from plain background in text box)
        text_region = rendered.crop((20, 100, 180, 135))
        bg_only = Image.new("RGBA", text_region.size, (240, 240, 240, 255))
        self.assertNotEqual(text_region.tobytes(), bg_only.tobytes())

        # Verify live vector patch renderer returns compact non-empty BGRA bytes
        from smart_shot.model import render_live_vector_op_patch

        patch = render_live_vector_op_patch(
            ArrowOp(20, 200, 180, 180, (0.13, 0.77, 0.37, 1.0), 5.0), 320, 240
        )
        self.assertIsNotNone(patch)
        assert patch is not None
        pbox, raw_bgra = patch
        self.assertEqual(len(raw_bgra), pbox.width * pbox.height * 4)
        self.assertTrue(any(raw_bgra))

    def test_degenerate_ops_rejected_and_transparent_premultiplied_alpha(self) -> None:
        from smart_shot.model import is_valid_annotation_op

        self.assertFalse(is_valid_annotation_op(None))
        self.assertFalse(is_valid_annotation_op(RectOp(10, 10, 10, 10, (1, 0, 0, 1), 3.0)))
        self.assertFalse(is_valid_annotation_op(ArrowOp(10, 10, 11, 10, (1, 0, 0, 1), 3.0)))
        self.assertFalse(is_valid_annotation_op(BrushOp(((10, 10),), (1, 0, 0, 1), 3.0)))
        self.assertFalse(is_valid_annotation_op(MosaicOp(10, 10, 10.5, 10.5, 14)))
        self.assertFalse(is_valid_annotation_op(RedactOp(10, 10, 11, 10)))
        self.assertFalse(is_valid_annotation_op(TextOp(0, 0, "   ", (1, 0, 0, 1), 20.0)))
        self.assertTrue(is_valid_annotation_op(RectOp(10, 10, 20, 20, (1, 0, 0, 1), 3.0)))
        self.assertTrue(is_valid_annotation_op(BrushOp(((0, 0), (5, 5)), (1, 0, 0, 1), 3.0)))

        # Verify transparent PNG round-trip preserves straight RGBA (no premultiplied darkening)
        transparent = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
        doc = AnnotationDocument(transparent)
        doc.push(RectOp(10.25, 10.25, 50.25, 50.25, (1.0, 0.0, 0.0, 1.0), 2.0))
        out = doc.render_full_image()
        semi_pixels = [
            out.getpixel((x, y))
            for y in range(64)
            for x in range(64)
            if 0 < out.getpixel((x, y))[3] < 255
        ]
        self.assertTrue(semi_pixels, "Expected anti-aliased semi-transparent edge pixels")
        for r, g, b, _a in semi_pixels:
            # Straight RGBA of pure red must stay near R=255 even at low alpha
            self.assertGreaterEqual(r, 240)
            self.assertEqual(g, 0)
            self.assertEqual(b, 0)

    def test_passthrough_fixed_contains_contract(self) -> None:
        try:
            import gi

            gi.require_version("Gtk", "4.0")
            from gi.repository import Gtk
        except (ImportError, ValueError):
            self.skipTest("GTK4 unavailable")
        from smart_shot.overlay import PassThroughFixed

        self.assertTrue(hasattr(Gtk.Widget, "do_contains"))
        self.assertIn("do_contains", PassThroughFixed.__dict__)
        self.assertNotIn("do_pick", PassThroughFixed.__dict__)

    def test_2x_hidpi_export_vector_crispness_mosaic_privacy_and_dpi(self) -> None:
        src = Image.new("RGBA", (240, 160), (245, 247, 250, 255))
        px = src.load()
        assert px is not None
        for y in range(20, 60):
            for x in range(20, 100):
                px[x, y] = (255, 0, 0, 255) if (x & 1) else (0, 0, 255, 255)

        doc = AnnotationDocument(src)
        doc.push(MosaicOp(20, 20, 100, 60, block_px=16))
        doc.push(RectOp(15, 15, 180, 120, (0.94, 0.27, 0.27, 1.0), 3.0))
        doc.push(ArrowOp(30, 130, 200, 90, (0.13, 0.77, 0.37, 1.0), 4.0))
        doc.push(TextOp(25, 75, "超清2x标注", (0.23, 0.51, 0.96, 1.0), 20.0))

        crop = PixelBox(10, 10, 210, 140)  # 200x130 -> 400x260 at 2x
        png_2x = doc.export_cropped_png_bytes(crop, export_scale=2, monitor_scale=1.25)
        out_2x = Image.open(io.BytesIO(png_2x))
        self.assertEqual(out_2x.size, (400, 260))
        dpi = out_2x.info.get("dpi")
        self.assertIsNotNone(dpi)
        assert dpi is not None
        self.assertAlmostEqual(dpi[0], 240.0, delta=1.0)

        # Mosaic blocks in 2x output must stay crisp uniform squares (no Lanczos leakage)
        rgba_2x = out_2x.convert("RGBA")
        c1 = rgba_2x.getpixel(((25 - 10) * 2, (25 - 10) * 2))
        c2 = rgba_2x.getpixel(((25 - 10) * 2 + 10, (25 - 10) * 2 + 10))
        self.assertEqual(c1, c2)

        # Oversized crop automatically clamps back to 1x when exceeding MAX_HIDPI_EXPORT_EDGE_PX
        huge_doc = AnnotationDocument(Image.new("RGBA", (3000, 2000), (0, 0, 0, 255)))
        self.assertEqual(huge_doc.effective_export_scale(PixelBox(0, 0, 3000, 2000), 2), 1)

    def test_2x_fractional_redact_no_edge_leak_and_mosaic_partial_zorder(self) -> None:
        # Bright red background so any 1px unredacted edge leak is caught immediately
        src = Image.new("RGBA", (120, 120), (255, 10, 10, 255))
        doc = AnnotationDocument(src)
        # Fractional physical coordinates (as produced by 1.25x logical pointer mapping)
        # 1x outward snap covers [10, 51) x [10, 51) -> in crop(0,0,100,100) @ 2x MUST cover [20, 102)
        doc.push(RedactOp(10.6, 10.6, 50.3, 50.3, (0.0, 0.0, 0.0, 1.0)))
        # Also test partial-overlap mosaic + completely-outside mosaic + vector drawn AFTER mosaic
        doc.push(MosaicOp(-10, -10, 25, 25, block_px=8))  # Partially overlaps top-left of crop
        doc.push(MosaicOp(95, 95, 118, 118, block_px=8))  # Completely outside crop(5,5,90,90)
        doc.push(RectOp(12, 12, 40, 40, (0.0, 1.0, 0.0, 1.0), 3.0))

        out_full_2x = doc.export_cropped_image(PixelBox(0, 0, 100, 100), export_scale=2)
        self.assertEqual(out_full_2x.size, (200, 200))
        # Boundary columns x=20 and x=101 at y=60 (away from green rect/mosaic) MUST be redacted black
        self.assertEqual(out_full_2x.getpixel((20, 60)), (0, 0, 0, 255))
        self.assertEqual(out_full_2x.getpixel((101, 60)), (0, 0, 0, 255))
        # Outside boundary x=19 and x=102 remain background red
        self.assertGreater(out_full_2x.getpixel((19, 60))[0], 240)
        self.assertGreater(out_full_2x.getpixel((102, 60))[0], 240)

        # Partial/outside mosaic crop succeeds cleanly without coordinate errors
        out_sub_2x = doc.export_cropped_image(PixelBox(5, 5, 90, 90), export_scale=2)
        self.assertEqual(out_sub_2x.size, (170, 170))

    def test_preferences_resilience_and_atomic_symlink_guard(self) -> None:
        try:
            import gi

            gi.require_version("Gtk", "4.0")
        except (ImportError, ValueError):
            self.skipTest("GTK4 unavailable")
        from smart_shot.overlay import _load_export_scale_pref, _save_export_scale_pref

        with tempfile.TemporaryDirectory(prefix="smartshot-prefs-") as td:
            p = Path(td) / "preferences.json"
            # Non-object JSON, booleans, out-of-range ints, and malformed text all safely fall back to 2
            for payload in ("null", "[]", "123", '"2"', '{"export_scale": true}', '{"export_scale": 9}', "{bad"):
                p.write_text(payload, encoding="utf-8")
                self.assertEqual(_load_export_scale_pref(p), 2, f"Failed fallback for {payload!r}")

            _save_export_scale_pref(1, p)
            self.assertEqual(_load_export_scale_pref(p), 1)
            _save_export_scale_pref(2, p)
            self.assertEqual(_load_export_scale_pref(p), 2)

            # Symlink target must NOT be overwritten
            target = Path(td) / "victim.txt"
            target.write_text("KEEP", encoding="utf-8")
            p.unlink()
            p.symlink_to(target)
            _save_export_scale_pref(1, p)
            self.assertEqual(target.read_text(encoding="utf-8"), "KEEP")
            self.assertEqual(_load_export_scale_pref(p), 2)

    def test_gsk_1_25x_fractional_scale_zero_blur_gpu_readback(self) -> None:
        # Structural guard: overlay.py must never call append_scaled_texture in executable code
        overlay_src = (REPO_ROOT / "scripts" / "lib" / "smart_shot" / "overlay.py").read_text(
            encoding="utf-8"
        )
        code_lines = [
            ln for ln in overlay_src.splitlines() if ln.strip() and not ln.strip().startswith("#")
        ]
        self.assertFalse(
            any("append_scaled_texture(" in ln for ln in code_lines),
            "append_scaled_texture() forces a 1.0x logical offscreen blur at 1.25x scale!",
        )

        os.environ.setdefault("GSK_RENDERER", "opengl")
        try:
            import gi

            gi.require_version("Gtk", "4.0")
            gi.require_version("Gdk", "4.0")
            gi.require_version("Adw", "1")
            gi.require_version("Graphene", "1.0")
            from gi.repository import Adw, Gdk, Gio, Graphene, Gtk
        except (ImportError, ValueError):
            self.skipTest("GTK4 unavailable")

        if not Gtk.init_check():
            self.skipTest("No graphical display available for GSK GPU readback")
        if Gdk.Display.get_default() is None:
            self.skipTest("No Gdk.Display available for GSK GPU readback")

        from smart_shot.overlay import SmartShotWindow, _pil_to_gdk_texture

        w_phys, h_phys = 400, 160
        lw, lh = 320.0, 128.0  # Exact 1.25x fractional scale
        src = Image.new("RGBA", (w_phys, h_phys))
        px = src.load()
        assert px is not None
        for y in range(h_phys):
            for x in range(w_phys):
                v = 255 if ((x + y) & 1) else 0
                px[x, y] = (v, v, v, 255)
        raw_src = src.tobytes()

        result: dict[str, object] = {}

        class _ProbeApp(Adw.Application):
            def __init__(self) -> None:
                super().__init__(flags=Gio.ApplicationFlags.NON_UNIQUE)
                self.daemon_mode = False
                self.last_clipboard_provider = None

            def do_activate(self) -> None:
                win = SmartShotWindow(self)  # type: ignore[arg-type]
                temp_win = Gtk.Window(application=self)
                try:
                    win.doc = AnnotationDocument(src)
                    win.display_texture = _pil_to_gdk_texture(src)
                    win.mapper = CoordinateMapper(lw, lh, w_phys, h_phys)
                    # Leave >= 40 logical px above selection so the size pill renders above it,
                    # keeping the entire selection interior free of chrome overlays.
                    win.selection = PixelBox(10, 56, 190, 130)
                    win.state = "SELECTED"
                    win.pointer_inside = False

                    snap = Gtk.Snapshot.new()
                    snap.save()
                    snap.scale(1.25, 1.25)
                    win.on_snapshot(snap, lw, lh)
                    snap.restore()
                    node = snap.to_node()
                    if node is None:
                        result["error"] = "Gtk.Snapshot.to_node() returned None"
                        return

                    temp_win.realize()
                    ren = temp_win.get_renderer()
                    if ren is None:
                        result["error"] = "Gtk.Window.get_renderer() returned None"
                        return
                    viewport = Graphene.Rect()
                    viewport.init(0.0, 0.0, float(w_phys), float(h_phys))
                    out_tex = ren.render_texture(node, viewport)
                    downloader = Gdk.TextureDownloader.new(out_tex)
                    downloader.set_format(Gdk.MemoryFormat.R8G8B8A8)
                    gbytes, stride = downloader.download_bytes()
                    out_bytes = gbytes.get_data()

                    mismatches = 0
                    for y in range(64, 122):
                        for x in range(18, 182):
                            src_off = (y * w_phys + x) * 4
                            out_off = y * stride + x * 4
                            if out_bytes[out_off : out_off + 4] != raw_src[src_off : src_off + 4]:
                                mismatches += 1
                    result["mismatches"] = mismatches
                except Exception as exc:
                    result["error"] = repr(exc)
                finally:
                    temp_win.destroy()
                    win.destroy()
                    self.quit()

        _ProbeApp().run([])
        self.assertNotIn("error", result, f"GPU readback probe failed: {result.get('error')}")
        self.assertEqual(
            result.get("mismatches"),
            0,
            f"Expected 0 blurred/corrupted pixels inside 1.25x selection, got {result.get('mismatches')}",
        )

    def test_anti_flicker_non_opaque_root_full_redraw_and_resize_coalescing(self) -> None:
        unit_text = (REPO_ROOT / "configs" / "systemd" / "user" / "smart-shot.service").read_text(
            encoding="utf-8"
        )
        self.assertIn("Environment=GSK_RENDERER=opengl", unit_text)
        self.assertIn("Environment=GSK_DEBUG=full-redraw", unit_text)

        # Structural UAF guard: never chain `.init*()` on PyGObject plain structs in overlay.py
        overlay_src = (REPO_ROOT / "scripts" / "lib" / "smart_shot" / "overlay.py").read_text(
            encoding="utf-8"
        )
        code_lines = [
            ln for ln in overlay_src.splitlines() if ln.strip() and not ln.strip().startswith("#")
        ]
        self.assertFalse(
            any("RoundedRect().init" in ln or "Rect().init" in ln for ln in code_lines),
            "Chaining `.init*()` on temporary Gsk.RoundedRect()/Graphene.Rect() causes PyGObject UAF!",
        )

        try:
            import gi

            gi.require_version("Gtk", "4.0")
            gi.require_version("Gdk", "4.0")
            gi.require_version("Adw", "1")
            gi.require_version("Graphene", "1.0")
            from gi.repository import Adw, Gdk, Gio, Graphene, Gtk
        except (ImportError, ValueError):
            self.skipTest("GTK4 unavailable")

        from smart_shot.overlay import (
            OVERLAY_CSS,
            SmartShotWindow,
            _pil_to_gdk_texture,
            ensure_gsk_env,
        )

        # Verify ensure_gsk_env handles empty/blank GSK_RENDERER plus GLib
        # case-insensitive / semicolon-delimited `g_parse_debug_string` semantics
        env_empty: dict[str, str] = {}
        ensure_gsk_env(env_empty)
        self.assertEqual(env_empty, {"GSK_RENDERER": "opengl", "GSK_DEBUG": "full-redraw"})

        env_blank = {"GSK_RENDERER": "   ", "GSK_DEBUG": "  "}
        ensure_gsk_env(env_blank)
        self.assertEqual(env_blank, {"GSK_RENDERER": "opengl", "GSK_DEBUG": "full-redraw"})

        env_custom = {"GSK_DEBUG": "renderer"}
        ensure_gsk_env(env_custom)
        self.assertEqual(env_custom["GSK_DEBUG"], "renderer:full-redraw")

        env_existing_ci = {"GSK_DEBUG": "renderer;FULL-REDRAW"}
        ensure_gsk_env(env_existing_ci)
        self.assertEqual(env_existing_ci["GSK_DEBUG"], "renderer;FULL-REDRAW")

        for raw_all, expected in (
            ("ALL", "ALL"),
            ("ALL:full-redraw", "ALL"),
            ("all:FULL-REDRAW", "all"),
            ("all;full-redraw", "all"),
            ("all;renderer;FULL-REDRAW", "all:renderer"),
        ):
            env_all = {"GSK_DEBUG": raw_all}
            ensure_gsk_env(env_all)
            self.assertEqual(env_all["GSK_DEBUG"], expected, f"Failed for GSK_DEBUG={raw_all!r}")

        if not Gtk.init_check() or Gdk.Display.get_default() is None:
            self.skipTest("No graphical display available for GSK anti-flicker probe")

        w_phys, h_phys = 400, 160
        lw, lh = 320.0, 128.0
        src = Image.new("RGBA", (w_phys, h_phys))
        px = src.load()
        assert px is not None
        for y in range(h_phys):
            for x in range(w_phys):
                v = 240 if ((x + y) & 1) else 20
                px[x, y] = (v, v, v, 255)
        raw_src = src.tobytes()

        result: dict[str, object] = {}

        class _AntiFlickerProbeApp(Adw.Application):
            def __init__(self) -> None:
                super().__init__(flags=Gio.ApplicationFlags.NON_UNIQUE)
                self.daemon_mode = False
                self.last_clipboard_provider = None

            def do_activate(self) -> None:
                disp = Gdk.Display.get_default()
                assert disp is not None
                prov = Gtk.CssProvider()
                prov.load_from_string(OVERLAY_CSS)
                Gtk.StyleContext.add_provider_for_display(
                    disp, prov, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION + 1
                )

                win = SmartShotWindow(self)  # type: ignore[arg-type]
                temp_win = Gtk.Window(application=self)
                try:
                    win.doc = AnnotationDocument(src)
                    win.display_texture = _pil_to_gdk_texture(src)
                    win.mapper = CoordinateMapper(lw, lh, w_phys, h_phys)
                    win.selection = PixelBox(10, 56, 150, 110)
                    win.state = "SELECTED"
                    win.pointer_inside = False
                    win.toolbar.set_visible(True)

                    # 1. Root Gtk.Window CSS background must NOT be opaque (inhibits Mutter Direct
                    # Scanout), verified via Gtk.Snapshot.render_background with an unstyled
                    # Adwaita Gtk.Window (`temp_win`) as a positive-opacity negative control.
                    with warnings.catch_warnings():
                        warnings.filterwarnings(
                            "ignore",
                            message=r".*(get_style_context|render_background).*",
                            category=DeprecationWarning,
                        )
                        ctrl_snap = Gtk.Snapshot.new()
                        Gtk.Snapshot.render_background(
                            ctrl_snap, temp_win.get_style_context(), 0.0, 0.0, lw, lh
                        )
                        ctrl_node = ctrl_snap.to_node()
                        result["control_bg_opaque"] = (
                            bool(ctrl_node.get_opaque_rect()[0]) if ctrl_node is not None else False
                        )

                        bg_snap = Gtk.Snapshot.new()
                        Gtk.Snapshot.render_background(
                            bg_snap, win.get_style_context(), 0.0, 0.0, lw, lh
                        )
                        bg_node = bg_snap.to_node()
                        result["bg_opaque"] = (
                            bool(bg_node.get_opaque_rect()[0]) if bg_node is not None else False
                        )

                    # 2. Multi-step resize GPU readback: non-opaque node + 100% opaque pixels + 0 diffs
                    temp_win.realize()
                    ren = temp_win.get_renderer()
                    if ren is None:
                        result["error"] = "Gtk.Window.get_renderer() returned None"
                        return

                    total_mismatches = 0
                    min_alpha = 255
                    any_canvas_opaque = False
                    bad_bounds: list[tuple[float, float, float, float]] = []
                    viewport = Graphene.Rect()
                    viewport.init(0.0, 0.0, float(w_phys), float(h_phys))
                    resize_boxes = [
                        PixelBox(10, 56, 130 + i * 5, 98 + (i % 5) * 6) for i in range(12)
                    ]
                    for box in resize_boxes:
                        win.selection = box
                        snap = Gtk.Snapshot.new()
                        snap.save()
                        snap.scale(1.25, 1.25)
                        win.on_snapshot(snap, lw, lh)
                        snap.restore()
                        node = snap.to_node()
                        if node is None:
                            result["error"] = "on_snapshot returned None"
                            return
                        b = node.get_bounds()
                        coords = (b.origin.x, b.origin.y, b.size.width, b.size.height)
                        if (
                            not all(math.isfinite(c) for c in coords)
                            or coords[0] < -16.0
                            or coords[1] < -16.0
                            or coords[2] > w_phys + 16.0
                            or coords[3] > h_phys + 16.0
                        ):
                            bad_bounds.append(coords)
                        if node.get_opaque_rect()[0]:
                            any_canvas_opaque = True
                        out_tex = ren.render_texture(node, viewport)
                        dl = Gdk.TextureDownloader.new(out_tex)
                        dl.set_format(Gdk.MemoryFormat.R8G8B8A8)
                        gbytes, stride = dl.download_bytes()
                        out_bytes = gbytes.get_data()

                        for y in range(h_phys):
                            row_base = y * stride
                            for x in range(w_phys):
                                a = out_bytes[row_base + x * 4 + 3]
                                if a < min_alpha:
                                    min_alpha = a
                        for y in range(box.top + 8, box.bottom - 8):
                            for x in range(box.left + 8, box.right - 8):
                                src_off = (y * w_phys + x) * 4
                                out_off = y * stride + x * 4
                                if out_bytes[out_off : out_off + 4] != raw_src[src_off : src_off + 4]:
                                    total_mismatches += 1

                    result["canvas_opaque"] = any_canvas_opaque
                    result["bad_bounds"] = bad_bounds
                    result["min_alpha"] = min_alpha
                    result["mismatches"] = total_mismatches

                    # 3. Handle-press toolbar hide queues canvas draw; subpixel motion is coalesced
                    win.selection = PixelBox(10, 56, 150, 110)
                    win.state = "SELECTED"
                    win.toolbar.set_visible(True)
                    draw_count = 0
                    orig_queue_draw = win.canvas.queue_draw

                    def _counted_draw() -> None:
                        nonlocal draw_count
                        draw_count += 1
                        orig_queue_draw()

                    win.canvas.queue_draw = _counted_draw  # type: ignore[method-assign]
                    se_lx, se_ly = 150.0 / 1.25, 110.0 / 1.25
                    win._on_left_pressed(None, 1, se_lx, se_ly)  # type: ignore[arg-type]
                    result["toolbar_hidden"] = not win.toolbar.get_visible()
                    result["draws_after_press"] = draw_count
                    result["drag_mode"] = win.drag_mode
                    result["drag_handle"] = win.drag_handle

                    # Subpixel delta (+0.1 logical px -> 0 physical px) must NOT trigger queue_draw
                    win._on_motion(None, se_lx + 0.1, se_ly + 0.1)  # type: ignore[arg-type]
                    result["draws_after_subpixel"] = draw_count

                    # Real >= 1px delta (+4.0 logical px -> +5 physical px) updates selection & draws once
                    win._on_motion(None, se_lx + 4.0, se_ly + 4.0)  # type: ignore[arg-type]
                    result["draws_after_resize"] = draw_count
                    result["resized_box"] = win.selection

                    # 4. Cursor helper deduplicates unchanged cursor names
                    cursor_calls = 0
                    orig_set_cursor = win.canvas.set_cursor_from_name

                    def _counted_cursor(name: str | None) -> None:
                        nonlocal cursor_calls
                        cursor_calls += 1
                        orig_set_cursor(name)

                    win.canvas.set_cursor_from_name = _counted_cursor  # type: ignore[method-assign]
                    win._cursor_name = ""
                    win._set_canvas_cursor("nwse-resize")
                    win._set_canvas_cursor("nwse-resize")
                    win._set_canvas_cursor("crosshair")
                    result["cursor_calls"] = cursor_calls
                except Exception as exc:
                    result["error"] = repr(exc)
                finally:
                    Gtk.StyleContext.remove_provider_for_display(disp, prov)
                    temp_win.destroy()
                    win.destroy()
                    self.quit()

        _AntiFlickerProbeApp().run([])
        self.assertNotIn("error", result, f"Anti-flicker probe failed: {result.get('error')}")
        self.assertTrue(
            result["control_bg_opaque"],
            "Unstyled Adwaita Gtk.Window negative control must render an opaque CSS background",
        )
        self.assertFalse(result["bg_opaque"], "Root Gtk.Window must not emit opaque background node")
        self.assertFalse(result["canvas_opaque"], "Canvas root node must stay non-opaque for Mutter")
        self.assertEqual(result["bad_bounds"], [], f"Corrupted/non-finite GskRenderNode bounds: {result['bad_bounds']}")
        self.assertEqual(result["min_alpha"], 255, "Rendered screenshot pixels must stay 100% opaque")
        self.assertEqual(result["mismatches"], 0, "Multi-step resize GPU readback had pixel mismatches")
        self.assertTrue(result["toolbar_hidden"])
        self.assertEqual(result["drag_mode"], "resize")
        self.assertEqual(result["drag_handle"], "se")
        self.assertEqual(result["draws_after_press"], 1)
        self.assertEqual(result["draws_after_subpixel"], 1)
        self.assertEqual(result["draws_after_resize"], 2)
        self.assertEqual(result["resized_box"], PixelBox(10, 56, 155, 115))
        self.assertEqual(result["cursor_calls"], 2)

    def test_gtk4_css_zero_deprecations_parsing_and_multiwindow_isolation(self) -> None:
        overlay_src = (REPO_ROOT / "scripts" / "lib" / "smart_shot" / "overlay.py").read_text(
            encoding="utf-8"
        )
        self.assertNotIn("get_style_context", overlay_src)
        self.assertNotIn("load_from_data", overlay_src)

        try:
            import gi

            gi.require_version("Gtk", "4.0")
            gi.require_version("Gdk", "4.0")
            gi.require_version("Adw", "1")
            from gi.repository import Adw, Gdk, Gio, Gtk
        except (ImportError, ValueError):
            self.skipTest("GTK4 unavailable")

        from smart_shot.overlay import OVERLAY_CSS, SmartShotWindow

        if not Gtk.init_check() or Gdk.Display.get_default() is None:
            self.skipTest("No graphical display available for GTK4 CSS probe")

        for idx, (hex_col, _rgba) in enumerate(PALETTE):
            self.assertIn(f"box.smart-shot-toolbar button.smart-shot-swatch.swatch-{idx}", OVERLAY_CSS)
            self.assertIn(f"background-color: {hex_col};", OVERLAY_CSS)

        result: dict[str, object] = {}

        class _CssProbeApp(Adw.Application):
            def __init__(self) -> None:
                super().__init__(flags=Gio.ApplicationFlags.NON_UNIQUE)
                self.daemon_mode = False
                self.last_clipboard_provider = None

            def do_activate(self) -> None:
                disp = Gdk.Display.get_default()
                assert disp is not None
                overlay_parse_errors: list[str] = []
                w1_parse_errors: list[str] = []
                w2_parse_errors: list[str] = []

                prov = Gtk.CssProvider()
                prov.connect(
                    "parsing-error",
                    lambda _p, section, err: overlay_parse_errors.append(
                        f"{section.to_string()}: {err.message}"
                    ),
                )
                prov_added = False
                win1: SmartShotWindow | None = None
                win2: SmartShotWindow | None = None
                win1_destroyed = False
                win2_destroyed = False

                try:
                    with warnings.catch_warnings(record=True) as caught:
                        warnings.simplefilter("always", DeprecationWarning)

                        prov.load_from_string(OVERLAY_CSS)
                        Gtk.StyleContext.add_provider_for_display(
                            disp, prov, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION + 1
                        )
                        prov_added = True

                        win1 = SmartShotWindow(self)  # type: ignore[arg-type]
                        win2 = SmartShotWindow(self)  # type: ignore[arg-type]

                        # Verify all 6 swatch buttons & selector ancestry on both windows
                        swatch_checks: list[tuple[bool, list[str]]] = []
                        for win in (win1, win2):
                            toolbar_ok = isinstance(win.toolbar, Gtk.Box) and win.toolbar.has_css_class(
                                "smart-shot-toolbar"
                            )
                            btn_ok = len(win.swatch_buttons) == len(PALETTE)
                            classes_found: list[str] = []
                            for idx, sw in enumerate(win.swatch_buttons):
                                parent = sw.get_parent()
                                expected_cls = f"swatch-{idx}"
                                ok = (
                                    isinstance(sw, Gtk.Button)
                                    and parent is win.toolbar
                                    and sw.has_css_class("smart-shot-swatch")
                                    and sw.has_css_class(expected_cls)
                                )
                                btn_ok = btn_ok and ok
                                classes_found.append(expected_cls)
                            swatch_checks.append((toolbar_ok and btn_ok, classes_found))

                        result["swatch_checks"] = swatch_checks
                        result["scope1"] = win1._text_view_scope_class
                        result["scope2"] = win2._text_view_scope_class
                        result["scope_isolation"] = (
                            win1._text_view_scope_class != win2._text_view_scope_class
                            and win1.text_view.has_css_class("smart-shot-text-editor")
                            and win2.text_view.has_css_class("smart-shot-text-editor")
                            and win1.text_view.has_css_class(win1._text_view_scope_class)
                            and not win1.text_view.has_css_class(win2._text_view_scope_class)
                            and win2.text_view.has_css_class(win2._text_view_scope_class)
                            and not win2.text_view.has_css_class(win1._text_view_scope_class)
                        )
                        result["both_registered"] = (
                            win1._text_view_css_display is disp
                            and win2._text_view_css_display is disp
                        )

                        win1.text_view_css.connect(
                            "parsing-error",
                            lambda _p, section, err: w1_parse_errors.append(
                                f"{section.to_string()}: {err.message}"
                            ),
                        )
                        win2.text_view_css.connect(
                            "parsing-error",
                            lambda _p, section, err: w2_parse_errors.append(
                                f"{section.to_string()}: {err.message}"
                            ),
                        )

                        # Apply distinct colors & font sizes to each window
                        win1.color_index = 0
                        win1.stroke_index = 0
                        win1._apply_text_view_style()

                        win2.color_index = 3
                        win2.stroke_index = 2
                        win2._apply_text_view_style()

                        w1_css_text = win1.text_view_css.to_string()
                        w2_css_text = win2.text_view_css.to_string()
                        result["w1_css_scoped"] = (
                            win1._text_view_scope_class in w1_css_text
                            and " text {" in w1_css_text
                            and win2._text_view_scope_class not in w1_css_text
                        )
                        result["w2_css_scoped"] = (
                            win2._text_view_scope_class in w2_css_text
                            and " text {" in w2_css_text
                            and win1._text_view_scope_class not in w2_css_text
                        )
                        result["css_distinct"] = w1_css_text != w2_css_text

                        # Destroying window 1 cleans up window 1 provider only; window 2 remains active
                        win1.destroy()
                        win1_destroyed = True
                        result["w1_cleaned_after_destroy"] = win1._text_view_css_display is None
                        result["w2_still_active"] = win2._text_view_css_display is disp

                        # Window 1 cleanup_providers() is idempotent
                        win1.cleanup_providers()
                        result["w1_idempotent"] = win1._text_view_css_display is None

                        # Window 2 can still restyle cleanly after window 1 teardown
                        win2.color_index = 2
                        win2.stroke_index = 1
                        win2._apply_text_view_style()
                        result["w2_still_active_after_restyle"] = (
                            win2._text_view_css_display is disp
                            and win2._text_view_scope_class in win2.text_view_css.to_string()
                        )

                        # Destroying window 2 cleans up window 2 provider; repeated cleanup is idempotent
                        win2.destroy()
                        win2_destroyed = True
                        result["w2_cleaned_after_destroy"] = win2._text_view_css_display is None
                        win2.cleanup_providers()
                        result["w2_idempotent"] = win2._text_view_css_display is None

                        Gtk.StyleContext.remove_provider_for_display(disp, prov)
                        prov_added = False

                    scripts_prefix = str((REPO_ROOT / "scripts").resolve())
                    offending_warnings = [
                        f"{w.filename}:{w.lineno}: {w.category.__name__}: {w.message}"
                        for w in caught
                        if issubclass(w.category, DeprecationWarning)
                        and (
                            os.path.abspath(w.filename).startswith(scripts_prefix)
                            or any(
                                tok in str(w.message)
                                for tok in (
                                    "Gtk.CssProvider",
                                    "Gtk.StyleContext",
                                    "Gtk.Widget",
                                )
                            )
                        )
                    ]
                    result["overlay_parse_errors"] = overlay_parse_errors
                    result["w1_parse_errors"] = w1_parse_errors
                    result["w2_parse_errors"] = w2_parse_errors
                    result["offending_warnings"] = offending_warnings
                except Exception as exc:
                    result["error"] = repr(exc)
                finally:
                    if win1 is not None and not win1_destroyed:
                        win1.destroy()
                    if win2 is not None and not win2_destroyed:
                        win2.destroy()
                    if prov_added:
                        Gtk.StyleContext.remove_provider_for_display(disp, prov)
                    self.quit()

        _CssProbeApp().run([])
        self.assertNotIn("error", result, f"GTK4 CSS probe failed: {result.get('error')}")
        self.assertEqual(result["overlay_parse_errors"], [], "OVERLAY_CSS had CSS parsing errors")
        self.assertEqual(result["w1_parse_errors"], [], "win1 text_view_css had CSS parsing errors")
        self.assertEqual(result["w2_parse_errors"], [], "win2 text_view_css had CSS parsing errors")
        self.assertEqual(
            result["offending_warnings"],
            [],
            f"Unexpected GTK/project deprecation warnings: {result['offending_warnings']}",
        )
        expected_swatches = [f"swatch-{i}" for i in range(len(PALETTE))]
        self.assertEqual(
            result["swatch_checks"],
            [(True, expected_swatches), (True, expected_swatches)],
        )
        self.assertTrue(result["scope_isolation"])
        self.assertTrue(result["both_registered"])
        self.assertTrue(result["w1_css_scoped"])
        self.assertTrue(result["w2_css_scoped"])
        self.assertTrue(result["css_distinct"])
        self.assertTrue(result["w1_cleaned_after_destroy"])
        self.assertTrue(result["w2_still_active"])
        self.assertTrue(result["w1_idempotent"])
        self.assertTrue(result["w2_still_active_after_restyle"])
        self.assertTrue(result["w2_cleaned_after_destroy"])
        self.assertTrue(result["w2_idempotent"])

    def test_wayland_app_identity_warmup_and_fast_lazy_session_startup(self) -> None:
        bmw_profile = (
            REPO_ROOT / "configs" / "burn-my-windows" / "profiles" / "smart-shot-no-effect.conf"
        ).read_text(encoding="utf-8")
        self.assertIn("fire-enable-effect=false", bmw_profile)
        self.assertIn("glide-enable-effect=false", bmw_profile)

        # 1. Lazy AnnotationDocument must not invoke source_loader on geometry queries
        loader_calls = 0
        expected_src = Image.new("RGBA", (64, 48), (12, 34, 56, 255))
        expected_src.putpixel((10, 20), (200, 100, 50, 255))

        def _load_src() -> Image.Image:
            nonlocal loader_calls
            loader_calls += 1
            return expected_src

        lazy_doc = AnnotationDocument(pixel_size=(64, 48), source_loader=_load_src)
        self.assertEqual((lazy_doc.width, lazy_doc.height), (64, 48))
        self.assertEqual(loader_calls, 0)
        crop_out = lazy_doc.export_cropped_image(PixelBox(0, 0, 64, 48), export_scale=1)
        self.assertEqual(loader_calls, 1)
        self.assertEqual(crop_out.tobytes(), expected_src.tobytes())
        # Second access reuses cached source without calling loader again
        self.assertEqual(lazy_doc.source.getpixel((10, 20)), (200, 100, 50, 255))
        self.assertEqual(loader_calls, 1)

        with self.assertRaises(ValueError):
            AnnotationDocument(pixel_size=(0, 48), source_loader=_load_src)
        bad_size_doc = AnnotationDocument(
            pixel_size=(32, 32), source_loader=lambda: Image.new("RGBA", (16, 16), (0, 0, 0, 255))
        )
        with self.assertRaises(ValueError):
            _ = bad_size_doc.source

        try:
            import gi

            gi.require_version("Gtk", "4.0")
            gi.require_version("Gdk", "4.0")
            gi.require_version("Adw", "1")
            from gi.repository import Adw, Gdk, Gio, GLib, Gtk
        except (ImportError, ValueError):
            self.skipTest("GTK4 unavailable")

        from smart_shot.overlay import (
            APP_ID,
            SmartShotWindow,
            _gdk_texture_to_pil_rgba,
            _make_rect,
            _png_bytes_to_rgba_texture,
            ensure_app_identity,
        )

        with warnings.catch_warnings(record=True) as id_warnings:
            warnings.simplefilter("always")
            ensure_app_identity()
            ensure_app_identity()
        self.assertEqual(
            [str(w.message) for w in id_warnings if "g_set_application_name" in str(w.message)],
            [],
        )
        self.assertEqual(GLib.get_prgname(), APP_ID)
        self.assertEqual(GLib.get_application_name(), "SmartShot")

        # 2. Both 3-channel RGB and 4-channel RGBA PNGs normalize to non-opaque R8G8B8A8
        for mode in ("RGB", "RGBA"):
            src_im = Image.new(mode, (40, 24))
            px = src_im.load()
            assert px is not None
            for y in range(24):
                for x in range(40):
                    r = (x * 6) % 256
                    g = (y * 10) % 256
                    b = ((x + y) * 3) % 256
                    px[x, y] = (r, g, b) if mode == "RGB" else (r, g, b, 255)
            buf = io.BytesIO()
            src_im.save(buf, format="PNG")
            tex = _png_bytes_to_rgba_texture(buf.getvalue())
            self.assertEqual(tex.get_format(), Gdk.MemoryFormat.R8G8B8A8)
            snap = Gtk.Snapshot.new()
            snap.append_texture(tex, _make_rect(0.0, 0.0, 40.0, 24.0))
            node = snap.to_node()
            self.assertIsNotNone(node)
            assert node is not None
            self.assertFalse(
                node.get_opaque_rect()[0],
                f"_png_bytes_to_rgba_texture({mode}) must keep GskTextureNode non-opaque",
            )
            roundtrip = _gdk_texture_to_pil_rgba(tex)
            self.assertEqual(roundtrip.tobytes(), src_im.convert("RGBA").tobytes())

        # 3. Padded rowstride (stride = w * 4 + 16) decodes without scanline drift
        pw, ph = 13, 7
        padded_stride = pw * 4 + 16
        raw_padded = bytearray()
        expected_tight = bytearray()
        for y in range(ph):
            for x in range(pw):
                pixel = bytes([(x * 19) % 256, (y * 31) % 256, (x + y) % 256, 255])
                raw_padded.extend(pixel)
                expected_tight.extend(pixel)
            raw_padded.extend(b"\xde\xad\xbe\xef" * 4)
        padded_tex = Gdk.MemoryTexture.new(
            pw, ph, Gdk.MemoryFormat.R8G8B8A8, GLib.Bytes.new(bytes(raw_padded)), padded_stride
        )
        decoded_padded = _gdk_texture_to_pil_rgba(padded_tex)
        self.assertEqual(decoded_padded.size, (pw, ph))
        self.assertEqual(decoded_padded.tobytes(), bytes(expected_tight))

        if not Gtk.init_check() or Gdk.Display.get_default() is None:
            self.skipTest("No graphical display available for warmup/snapshot probe")

        # 4. Background warmup realizes GLRenderer invisibly + initial HOVER snapshot stays lazy
        result: dict[str, object] = {}

        class _WarmupProbeApp(Adw.Application):
            def __init__(self) -> None:
                ensure_app_identity()
                super().__init__(application_id=APP_ID, flags=Gio.ApplicationFlags.NON_UNIQUE)
                self.daemon_mode = False
                self.last_clipboard_provider = None

            def do_activate(self) -> None:
                win = SmartShotWindow(self)  # type: ignore[arg-type]
                try:
                    with warnings.catch_warnings(record=True) as caught:
                        warnings.simplefilter("always", DeprecationWarning)
                        win.warmup_graphics()
                        win.warmup_graphics()  # idempotent
                        result["realized"] = win.get_realized()
                        result["visible_after_warmup"] = win.get_visible()
                        result["mapped_after_warmup"] = win.get_mapped()
                        native = win.get_native()
                        result["has_renderer"] = (
                            native is not None and native.get_renderer() is not None
                        )
                        result["prgname"] = GLib.get_prgname()

                        # Initial HOVER snapshot with lazy AnnotationDocument must not invoke loader
                        snap_loader_calls = 0

                        def _snap_loader() -> Image.Image:
                            nonlocal snap_loader_calls
                            snap_loader_calls += 1
                            return expected_src

                        buf = io.BytesIO()
                        expected_src.save(buf, format="PNG")
                        tex = _png_bytes_to_rgba_texture(buf.getvalue())
                        win.doc = AnnotationDocument(pixel_size=(64, 48), source_loader=_snap_loader)
                        win.display_texture = tex
                        win.mapper = CoordinateMapper(64.0, 48.0, 64, 48)
                        win.hovered_box = PixelBox(0, 0, 64, 48)
                        win.state = "HOVER"
                        win.pointer_inside = False

                        snap = Gtk.Snapshot.new()
                        win.on_snapshot(snap, 64.0, 48.0)
                        result["snapshot_has_node"] = snap.to_node() is not None
                        result["loader_calls_after_first_snapshot"] = snap_loader_calls

                    scripts_prefix = str((REPO_ROOT / "scripts").resolve())
                    result["deprecations"] = [
                        f"{w.filename}:{w.lineno}: {w.message}"
                        for w in caught
                        if issubclass(w.category, DeprecationWarning)
                        and os.path.abspath(w.filename).startswith(scripts_prefix)
                    ]
                except Exception as exc:
                    result["error"] = repr(exc)
                finally:
                    win.destroy()
                    self.quit()

        _WarmupProbeApp().run([])
        self.assertNotIn("error", result, f"Warmup probe failed: {result.get('error')}")
        self.assertTrue(result["realized"])
        self.assertFalse(result["visible_after_warmup"])
        self.assertFalse(result["mapped_after_warmup"])
        self.assertTrue(result["has_renderer"])
        self.assertEqual(result["prgname"], APP_ID)
        self.assertTrue(result["snapshot_has_node"])
        self.assertEqual(result["loader_calls_after_first_snapshot"], 0)
        self.assertEqual(result["deprecations"], [])

    def test_parse_rejects_non_finite_floats(self) -> None:
        for bad_json in (
            b'{"version":1,"action":"capture","session":"valid_123456","logical_bounds":[0,0,NaN,100],"pixel_size":[100,100]}',
            b'{"version":1,"action":"capture","session":"valid_123456","logical_bounds":[0,0,100,100],"pixel_size":[100,100],"scale":Infinity}',
        ):
            with self.assertRaises(ValueError):
                parse_ipc_payload(bad_json)


class SmartShotIpcSecurityTest(unittest.TestCase):
    def test_parse_rejects_traversal_and_invalid_sessions(self) -> None:
        bad_payloads = [
            {"version": 2, "action": "capture"},
            {"version": 1, "action": "exec"},
            {
                "version": 1,
                "action": "capture",
                "session": "../../etc/passwd",
                "logical_bounds": [0, 0, 100, 100],
                "pixel_size": [100, 100],
            },
            {
                "version": 1,
                "action": "capture",
                "session": "short",
                "logical_bounds": [0, 0, 100, 100],
                "pixel_size": [100, 100],
            },
        ]
        for bad in bad_payloads:
            with self.assertRaises(ValueError):
                parse_ipc_payload(json.dumps(bad).encode("utf-8"))

    def test_consume_capture_unlinks_and_rejects_symlink(self) -> None:
        with tempfile.TemporaryDirectory(prefix="smartshot-ipc-") as td:
            rdir = Path(td) / "desktopctl-shot"
            ensure_secure_runtime_dir(rdir)
            self.assertEqual(stat.S_IMODE(os.lstat(rdir).st_mode), 0o700)

            # Symlink target must fail closed via O_NOFOLLOW
            secret = Path(td) / "secret.txt"
            secret.write_bytes(b"SECRET")
            sym = rdir / "shot-symlink_123456.png"
            sym.symlink_to(secret)
            with self.assertRaises(OSError):
                consume_capture_png(rdir, "symlink_123456")

            # Valid capture file is read and immediately unlinked
            valid = rdir / "shot-valid_12345678.png"
            valid.write_bytes(b"PNGDATA")
            os.chmod(valid, 0o600)
            data = consume_capture_png(rdir, "valid_12345678")
            self.assertEqual(data, b"PNGDATA")
            self.assertFalse(valid.exists())

    def test_socket_roundtrip_and_stale_cleanup(self) -> None:
        with tempfile.TemporaryDirectory(prefix="smartshot-sock-") as td:
            rdir = Path(td) / "desktopctl-shot"
            ensure_secure_runtime_dir(rdir)
            stale = rdir / "shot-stale_00000000.png"
            stale.write_bytes(b"OLD")

            received: list[tuple[str, bytes]] = []
            cancelled: list[bool] = []

            srv = ControlSocketServer(
                rdir,
                on_capture=lambda payload, png: received.append((payload.session, png)),
                on_cancel=lambda: cancelled.append(True),
            )
            srv.start()
            try:
                # Stale capture removed on start
                self.assertFalse(stale.exists())
                self.assertEqual(stat.S_IMODE(os.lstat(srv.sock_path).st_mode), 0o600)

                shot = rdir / "shot-sess_12345678.png"
                shot.write_bytes(b"FAKEPNG")
                os.chmod(shot, 0o600)

                msg = {
                    "version": 1,
                    "action": "capture",
                    "session": "sess_12345678",
                    "logical_bounds": [0, 0, 2048, 1152],
                    "pixel_size": [2560, 1440],
                    "scale": 1.25,
                    "windows_topmost_first": [{"rect": [10, 20, 400, 300]}],
                }
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as cli:
                    cli.connect(str(srv.sock_path))
                    cli.sendall((json.dumps(msg) + "\n").encode("utf-8"))
                srv.handle_incoming()

                self.assertEqual(received, [("sess_12345678", b"FAKEPNG")])
                self.assertFalse(shot.exists())

                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as cli:
                    cli.connect(str(srv.sock_path))
                    cli.sendall(b'{"version":1,"action":"cancel"}\n')
                srv.handle_incoming()
                self.assertEqual(cancelled, [True])
            finally:
                srv.stop()
                self.assertFalse(srv.sock_path.exists())
                self.assertEqual(cleanup_stale_captures(rdir), 0)


if __name__ == "__main__":
    unittest.main()
