"""Canonical physical-pixel geometry, window snapping, and annotation rendering model.

All selection coordinates, annotation operations, mosaic blocks, undo/redo stacks,
and final crops use physical screenshot pixels as the single source of truth so
1.25x (or any fractional) Wayland scaling produces exact, zero-drift output.

Uses standalone pycairo (for crisp antialiased vectors) + Pillow ImageFont (resolved via
fontconfig for CJK + Latin text) so zero python3-gi-cairo foreign-struct bridge is required.
"""

from __future__ import annotations

import dataclasses
import functools
import io
import math
import subprocess
from collections.abc import Callable, Sequence
from pathlib import Path

import cairo
from PIL import Image, ImageDraw, ImageFilter, ImageFont

MIN_SELECTION_PX = 4
MAX_HIDPI_EXPORT_EDGE_PX = 5120

# Predefined annotation palette (sRGB 0..1 RGBA tuples + hex labels)
PALETTE: tuple[tuple[str, tuple[float, float, float, float]], ...] = (
    ("#ef4444", (0.937, 0.267, 0.267, 1.0)),  # Red
    ("#f59e0b", (0.961, 0.620, 0.043, 1.0)),  # Amber
    ("#22c55e", (0.133, 0.773, 0.369, 1.0)),  # Green
    ("#3b82f6", (0.231, 0.510, 0.965, 1.0)),  # Blue
    ("#f8fafc", (0.973, 0.980, 0.988, 1.0)),  # White
    ("#0f172a", (0.059, 0.090, 0.165, 1.0)),  # Slate Black
)

STROKE_PRESETS_PX: tuple[tuple[str, float], ...] = (
    ("S", 3.0),
    ("M", 5.0),
    ("L", 9.0),
)

HANDLES: tuple[str, ...] = ("nw", "n", "ne", "e", "se", "s", "sw", "w")


def clamp(val: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, val))


def rgba_float_to_u8(color: tuple[float, float, float, float]) -> tuple[int, int, int, int]:
    return (
        int(round(clamp(color[0], 0.0, 1.0) * 255)),
        int(round(clamp(color[1], 0.0, 1.0) * 255)),
        int(round(clamp(color[2], 0.0, 1.0) * 255)),
        int(round(clamp(color[3], 0.0, 1.0) * 255)),
    )


@functools.lru_cache(maxsize=16)
def resolve_font_file(font_family: str) -> str | None:
    """Resolve a TrueType/OpenType font file (supporting CJK) via fontconfig or standard paths."""
    queries = (
        f"{font_family}:weight=semibold",
        font_family,
        "Noto Sans CJK SC:weight=semibold",
        "Noto Sans CJK SC",
        "DejaVu Sans:weight=bold",
    )
    for query in queries:
        try:
            res = subprocess.run(
                ["fc-match", "-f", "%{file}\n", query],
                text=True,
                capture_output=True,
                timeout=3,
            )
            path = res.stdout.strip()
            if res.returncode == 0 and path and Path(path).is_file():
                return path
        except (OSError, subprocess.SubprocessError):
            break

    fallbacks = (
        Path.home() / ".local/share/fonts/windows/msyhbd.ttc",
        Path.home() / ".local/share/fonts/windows/msyh.ttc",
        Path("/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc"),
        Path("/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc"),
        Path("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"),
    )
    for fp in fallbacks:
        if fp.is_file():
            return str(fp)
    return None


@functools.lru_cache(maxsize=32)
def _load_pil_font(font_family: str, size_px: int):
    font_file = resolve_font_file(font_family)
    if font_file:
        try:
            return ImageFont.truetype(font_file, max(8, size_px))
        except OSError:
            pass
    return ImageFont.load_default()


def _wrap_text_lines(text: str, font, max_width_px: float) -> list[str]:
    """Wrap text (including CJK without spaces) to fit max_width_px."""
    if max_width_px <= 0:
        return text.splitlines() or [""]
    lines: list[str] = []
    for raw_line in text.splitlines() or [""]:
        if not raw_line:
            lines.append("")
            continue
        cur = ""
        for ch in raw_line:
            cand = cur + ch
            if cur and font.getlength(cand) > max_width_px:
                lines.append(cur)
                cur = ch
            else:
                cur = cand
        if cur:
            lines.append(cur)
    return lines


@dataclasses.dataclass(frozen=True)
class PixelBox:
    """Half-open physical pixel rectangle: [left, right) x [top, bottom)."""

    left: int
    top: int
    right: int
    bottom: int

    @property
    def width(self) -> int:
        return max(0, self.right - self.left)

    @property
    def height(self) -> int:
        return max(0, self.bottom - self.top)

    def as_tuple(self) -> tuple[int, int, int, int]:
        return (self.left, self.top, self.right, self.bottom)

    def contains(self, px: float, py: float) -> bool:
        return self.left <= px < self.right and self.top <= py < self.bottom

    def clamped(self, max_w: int, max_h: int) -> PixelBox:
        left = int(clamp(self.left, 0, max_w))
        top = int(clamp(self.top, 0, max_h))
        right = int(clamp(self.right, left, max_w))
        bottom = int(clamp(self.bottom, top, max_h))
        return PixelBox(left, top, right, bottom)

    def moved(self, dx: int, dy: int, max_w: int, max_h: int) -> PixelBox:
        w = self.width
        h = self.height
        new_left = int(clamp(self.left + dx, 0, max(0, max_w - w)))
        new_top = int(clamp(self.top + dy, 0, max(0, max_h - h)))
        return PixelBox(new_left, new_top, new_left + w, new_top + h)

    def resized(self, handle: str, dx: int, dy: int, max_w: int, max_h: int) -> PixelBox:
        left, top, right, bottom = self.left, self.top, self.right, self.bottom
        if "w" in handle:
            left += dx
        if "e" in handle:
            right += dx
        if "n" in handle:
            top += dy
        if "s" in handle:
            bottom += dy

        if left > right:
            left, right = right, left
        if top > bottom:
            top, bottom = bottom, top

        left = int(clamp(left, 0, max(0, max_w - MIN_SELECTION_PX)))
        top = int(clamp(top, 0, max(0, max_h - MIN_SELECTION_PX)))
        right = int(clamp(right, left + MIN_SELECTION_PX, max_w))
        bottom = int(clamp(bottom, top + MIN_SELECTION_PX, max_h))
        return PixelBox(left, top, right, bottom)


class CoordinateMapper:
    """Maps logical GTK/Shell coordinates to canonical physical screenshot pixels.

    Uses actual pixel_size / logical_size ratios rather than integer get_scale_factor().
    """

    def __init__(
        self,
        logical_width: float,
        logical_height: float,
        pixel_width: int,
        pixel_height: int,
    ) -> None:
        if logical_width <= 0 or logical_height <= 0:
            raise ValueError("Logical dimensions must be positive")
        if pixel_width <= 0 or pixel_height <= 0:
            raise ValueError("Pixel dimensions must be positive")
        self.logical_width = float(logical_width)
        self.logical_height = float(logical_height)
        self.pixel_width = int(pixel_width)
        self.pixel_height = int(pixel_height)
        self.sx = self.pixel_width / self.logical_width
        self.sy = self.pixel_height / self.logical_height

    def logical_to_pixel_point(self, lx: float, ly: float) -> tuple[float, float]:
        return (lx * self.sx, ly * self.sy)

    def pixel_to_logical_point(self, px: float, py: float) -> tuple[float, float]:
        return (px / self.sx, py / self.sy)

    def logical_rect_to_pixel_box(
        self, lx: float, ly: float, lw: float, lh: float
    ) -> PixelBox:
        """Transform both endpoints independently with outward floor/ceil rounding."""
        px0 = lx * self.sx
        py0 = ly * self.sy
        px1 = (lx + lw) * self.sx
        py1 = (ly + lh) * self.sy
        left = int(math.floor(min(px0, px1)))
        top = int(math.floor(min(py0, py1)))
        right = int(math.ceil(max(px0, px1)))
        bottom = int(math.ceil(max(py0, py1)))
        return PixelBox(left, top, right, bottom).clamped(self.pixel_width, self.pixel_height)

    def logical_drag_to_pixel_box(
        self, lx0: float, ly0: float, lx1: float, ly1: float
    ) -> PixelBox:
        px0, py0 = self.logical_to_pixel_point(lx0, ly0)
        px1, py1 = self.logical_to_pixel_point(lx1, ly1)
        left = int(math.floor(min(px0, px1)))
        top = int(math.floor(min(py0, py1)))
        right = int(math.ceil(max(px0, px1)))
        bottom = int(math.ceil(max(py0, py1)))
        return PixelBox(left, top, right, bottom).clamped(self.pixel_width, self.pixel_height)

    def pixel_box_to_logical_rect(self, box: PixelBox) -> tuple[float, float, float, float]:
        lx = box.left / self.sx
        ly = box.top / self.sy
        lw = box.width / self.sx
        lh = box.height / self.sy
        return (lx, ly, lw, lh)


class WindowSnapper:
    """Resolves pointer hover against frozen topmost-first Wayland window frames."""

    def __init__(self, mapper: CoordinateMapper, windows_topmost_first: Sequence[dict]) -> None:
        self.full_box = PixelBox(0, 0, mapper.pixel_width, mapper.pixel_height)
        self.boxes: list[PixelBox] = []
        for entry in windows_topmost_first:
            rect = entry.get("rect")
            if not isinstance(rect, (list, tuple)) or len(rect) != 4:
                continue
            try:
                lx, ly, lw, lh = (float(rect[0]), float(rect[1]), float(rect[2]), float(rect[3]))
            except (TypeError, ValueError):
                continue
            if lw <= 0 or lh <= 0:
                continue
            box = mapper.logical_rect_to_pixel_box(lx, ly, lw, lh)
            if box.width >= MIN_SELECTION_PX and box.height >= MIN_SELECTION_PX:
                self.boxes.append(box)

    def hit_test_pixel(self, px: float, py: float) -> PixelBox:
        for box in self.boxes:
            if box.contains(px, py):
                return box
        return self.full_box


# ---------------------------------------------------------------------------
# Annotation Operations (All Geometry in Canonical Physical Pixels)
# ---------------------------------------------------------------------------


@dataclasses.dataclass(frozen=True)
class RectOp:
    x0: float
    y0: float
    x1: float
    y1: float
    color: tuple[float, float, float, float]
    stroke_px: float


@dataclasses.dataclass(frozen=True)
class ArrowOp:
    x0: float
    y0: float
    x1: float
    y1: float
    color: tuple[float, float, float, float]
    stroke_px: float


@dataclasses.dataclass(frozen=True)
class BrushOp:
    points: tuple[tuple[float, float], ...]
    color: tuple[float, float, float, float]
    stroke_px: float


@dataclasses.dataclass(frozen=True)
class MosaicOp:
    x0: float
    y0: float
    x1: float
    y1: float
    block_px: int = 14


@dataclasses.dataclass(frozen=True)
class RedactOp:
    x0: float
    y0: float
    x1: float
    y1: float
    color: tuple[float, float, float, float] = (0.059, 0.090, 0.165, 1.0)


@dataclasses.dataclass(frozen=True)
class TextOp:
    x: float
    y: float
    text: str
    color: tuple[float, float, float, float]
    font_size_px: float
    font_family: str = "Microsoft YaHei UI"
    max_width_px: float = 0.0


AnnotationOp = RectOp | ArrowOp | BrushOp | MosaicOp | RedactOp | TextOp


def is_valid_annotation_op(op: AnnotationOp | None) -> bool:
    """Reject degenerate zero-size or 1-point ops so Undo never pops invisible no-ops."""
    if op is None:
        return False
    if isinstance(op, BrushOp):
        return len(op.points) >= 2
    if isinstance(op, ArrowOp):
        return math.hypot(op.x1 - op.x0, op.y1 - op.y0) >= 2.0
    if isinstance(op, (RectOp, RedactOp, MosaicOp)):
        return abs(op.x1 - op.x0) >= 2.0 and abs(op.y1 - op.y0) >= 2.0
    if isinstance(op, TextOp):
        return bool(op.text.strip())
    return False


def apply_mosaic_to_pil(target: Image.Image, source: Image.Image, op: MosaicOp) -> None:
    """Apply deterministic source-pixel block mosaic onto `target` from `source`."""
    w, h = source.size
    left = int(clamp(math.floor(min(op.x0, op.x1)), 0, w))
    top = int(clamp(math.floor(min(op.y0, op.y1)), 0, h))
    right = int(clamp(math.ceil(max(op.x0, op.x1)), left, w))
    bottom = int(clamp(math.ceil(max(op.y0, op.y1)), top, h))
    rw = right - left
    rh = bottom - top
    if rw < 1 or rh < 1:
        return

    block = max(4, int(op.block_px))
    patch = source.crop((left, top, right, bottom))
    small_w = max(1, (rw + block - 1) // block)
    small_h = max(1, (rh + block - 1) // block)
    pixelated = patch.resize((small_w, small_h), resample=Image.Resampling.BOX).resize(
        (rw, rh), resample=Image.Resampling.NEAREST
    )
    target.paste(pixelated, (left, top))


def apply_text_to_pil(target: Image.Image, op: TextOp) -> None:
    """Render antialiased Unicode/CJK text onto `target` using Pillow + fontconfig."""
    if not op.text:
        return
    font = _load_pil_font(op.font_family, int(round(op.font_size_px)))
    lines = _wrap_text_lines(op.text, font, op.max_width_px)
    line_step = max(12, int(round(op.font_size_px * 1.28)))

    overlay = Image.new("RGBA", target.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)
    fg = rgba_float_to_u8(op.color)
    lum = 0.299 * op.color[0] + 0.587 * op.color[1] + 0.114 * op.color[2]
    shadow = (0, 0, 0, 145) if lum > 0.35 else (255, 255, 255, 115)

    cur_y = op.y
    shadow_off = max(1.5, round(op.font_size_px * 0.06, 2))
    for line in lines:
        if line:
            draw.text((op.x + shadow_off, cur_y + shadow_off), line, font=font, fill=shadow)
            draw.text((op.x, cur_y), line, font=font, fill=fg)
        cur_y += line_step
    target.alpha_composite(overlay)


def _compute_arrow_head(
    x0: float, y0: float, x1: float, y1: float, stroke_px: float
) -> tuple[tuple[float, float], tuple[float, float], tuple[float, float], tuple[float, float]]:
    dx = x1 - x0
    dy = y1 - y0
    length = math.hypot(dx, dy)
    if length < 1e-3:
        return ((x1, y1), (x1, y1), (x1, y1), (x1, y1))
    ux = dx / length
    uy = dy / length
    head_len = min(length * 0.65, max(14.0, stroke_px * 3.8))
    head_half_w = head_len * 0.42
    base_x = x1 - ux * head_len
    base_y = y1 - uy * head_len
    px = -uy
    py = ux
    p_left = (base_x + px * head_half_w, base_y + py * head_half_w)
    p_right = (base_x - px * head_half_w, base_y - py * head_half_w)
    shaft_end = (x1 - ux * (head_len * 0.72), y1 - uy * (head_len * 0.72))
    return ((x1, y1), p_left, p_right, shaft_end)


def draw_vector_op_cairo(cr: cairo.Context, op: AnnotationOp) -> None:
    """Draw a pure vector/redact annotation op onto a standalone pycairo Context."""
    if isinstance(op, RectOp):
        x = min(op.x0, op.x1)
        y = min(op.y0, op.y1)
        w = abs(op.x1 - op.x0)
        h = abs(op.y1 - op.y0)
        if w < 1 or h < 1:
            return
        cr.save()
        cr.set_source_rgba(*op.color)
        cr.set_line_width(op.stroke_px)
        cr.set_line_join(cairo.LINE_JOIN_MITER)
        cr.rectangle(x, y, w, h)
        cr.stroke()
        cr.restore()
    elif isinstance(op, ArrowOp):
        if math.hypot(op.x1 - op.x0, op.y1 - op.y0) < 2.0:
            return
        tip, p_left, p_right, shaft_end = _compute_arrow_head(
            op.x0, op.y0, op.x1, op.y1, op.stroke_px
        )
        cr.save()
        cr.set_source_rgba(*op.color)
        cr.set_line_width(op.stroke_px)
        cr.set_line_cap(cairo.LINE_CAP_ROUND)
        cr.move_to(op.x0, op.y0)
        cr.line_to(shaft_end[0], shaft_end[1])
        cr.stroke()
        cr.move_to(tip[0], tip[1])
        cr.line_to(p_left[0], p_left[1])
        cr.line_to(p_right[0], p_right[1])
        cr.close_path()
        cr.fill()
        cr.restore()
    elif isinstance(op, BrushOp):
        if len(op.points) < 2:
            return
        cr.save()
        cr.set_source_rgba(*op.color)
        cr.set_line_width(op.stroke_px)
        cr.set_line_cap(cairo.LINE_CAP_ROUND)
        cr.set_line_join(cairo.LINE_JOIN_ROUND)
        cr.move_to(op.points[0][0], op.points[0][1])
        for pt in op.points[1:]:
            cr.line_to(pt[0], pt[1])
        cr.stroke()
        cr.restore()
    elif isinstance(op, RedactOp):
        x = math.floor(min(op.x0, op.x1))
        y = math.floor(min(op.y0, op.y1))
        w = math.ceil(max(op.x0, op.x1)) - x
        h = math.ceil(max(op.y0, op.y1)) - y
        if w < 1 or h < 1:
            return
        cr.save()
        cr.set_source_rgba(op.color[0], op.color[1], op.color[2], 1.0)
        cr.rectangle(x, y, w, h)
        cr.fill()
        cr.restore()


def render_live_vector_op_patch(
    op: RectOp | ArrowOp | BrushOp | RedactOp, max_w: int, max_h: int
) -> tuple[PixelBox, bytes] | None:
    """Render a single in-progress vector op to a compact BGRA-premultiplied patch for GSK preview."""
    pad = int(math.ceil(getattr(op, "stroke_px", 4.0) * 4.5 + 16))
    if isinstance(op, BrushOp):
        if len(op.points) < 2:
            return None
        xs = [p[0] for p in op.points]
        ys = [p[1] for p in op.points]
        x0, x1 = min(xs), max(xs)
        y0, y1 = min(ys), max(ys)
    else:
        x0, x1 = min(op.x0, op.x1), max(op.x0, op.x1)
        y0, y1 = min(op.y0, op.y1), max(op.y0, op.y1)

    box = PixelBox(
        int(math.floor(x0)) - pad,
        int(math.floor(y0)) - pad,
        int(math.ceil(x1)) + pad,
        int(math.ceil(y1)) + pad,
    ).clamped(max_w, max_h)
    if box.width < 1 or box.height < 1:
        return None

    surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, box.width, box.height)
    cr = cairo.Context(surface)
    cr.translate(-box.left, -box.top)
    draw_vector_op_cairo(cr, op)
    surface.flush()
    return (box, bytes(surface.get_data()))


def _pil_rgba_to_cairo_argb32(img: Image.Image) -> tuple[cairo.ImageSurface, bytearray]:
    """Convert PIL straight RGBA into Cairo FORMAT_ARGB32 (premultiplied BGRA on LE)."""
    premult = img.convert("RGBA").convert("RGBa")
    w, h = premult.size
    r, g, b, a = premult.split()
    bgra = Image.merge("RGBA", (b, g, r, a))
    buf = bytearray(bgra.tobytes())
    stride = cairo.ImageSurface.format_stride_for_width(cairo.FORMAT_ARGB32, w)
    return cairo.ImageSurface.create_for_data(buf, cairo.FORMAT_ARGB32, w, h, stride), buf


def _cairo_argb32_to_pil_rgba(surface: cairo.ImageSurface) -> Image.Image:
    surface.flush()
    w = surface.get_width()
    h = surface.get_height()
    raw = bytes(surface.get_data())
    bgra = Image.frombytes("RGBA", (w, h), raw)
    b, g, r, a = bgra.split()
    return Image.merge("RGBa", (r, g, b, a)).convert("RGBA")


def _scale_op(op: AnnotationOp, offset_x: float, offset_y: float, scale: float) -> AnnotationOp:
    """Translate an op into cropped coordinates and scale geometry to target export resolution."""
    if isinstance(op, RectOp):
        return RectOp(
            (op.x0 - offset_x) * scale,
            (op.y0 - offset_y) * scale,
            (op.x1 - offset_x) * scale,
            (op.y1 - offset_y) * scale,
            op.color,
            op.stroke_px * scale,
        )
    if isinstance(op, ArrowOp):
        return ArrowOp(
            (op.x0 - offset_x) * scale,
            (op.y0 - offset_y) * scale,
            (op.x1 - offset_x) * scale,
            (op.y1 - offset_y) * scale,
            op.color,
            op.stroke_px * scale,
        )
    if isinstance(op, BrushOp):
        pts = tuple(((px - offset_x) * scale, (py - offset_y) * scale) for px, py in op.points)
        return BrushOp(pts, op.color, op.stroke_px * scale)
    if isinstance(op, RedactOp):
        # Snap outward to 1x physical integer pixel boundaries BEFORE scaling so 2x export
        # never leaks 1px unredacted edge columns compared to 1x preview/export.
        r_left = math.floor(min(op.x0, op.x1))
        r_top = math.floor(min(op.y0, op.y1))
        r_right = math.ceil(max(op.x0, op.x1))
        r_bottom = math.ceil(max(op.y0, op.y1))
        return RedactOp(
            (r_left - offset_x) * scale,
            (r_top - offset_y) * scale,
            (r_right - offset_x) * scale,
            (r_bottom - offset_y) * scale,
            op.color,
        )
    if isinstance(op, TextOp):
        return TextOp(
            x=(op.x - offset_x) * scale,
            y=(op.y - offset_y) * scale,
            text=op.text,
            color=op.color,
            font_size_px=op.font_size_px * scale,
            font_family=op.font_family,
            max_width_px=op.max_width_px * scale if op.max_width_px > 0 else 0.0,
        )
    return op


class AnnotationDocument:
    """Immutable background image + ordered annotation operations + undo/redo."""

    def __init__(
        self,
        source_image: Image.Image | None = None,
        *,
        pixel_size: tuple[int, int] | None = None,
        source_loader: Callable[[], Image.Image] | None = None,
    ) -> None:
        if source_image is not None:
            self._source: Image.Image | None = (
                source_image if source_image.mode == "RGBA" else source_image.convert("RGBA")
            )
            self._width, self._height = self._source.size
            self._source_loader: Callable[[], Image.Image] | None = None
        else:
            if (
                pixel_size is None
                or len(pixel_size) != 2
                or int(pixel_size[0]) <= 0
                or int(pixel_size[1]) <= 0
                or source_loader is None
            ):
                raise ValueError(
                    "AnnotationDocument requires source_image or positive pixel_size + source_loader"
                )
            self._width = int(pixel_size[0])
            self._height = int(pixel_size[1])
            self._source = None
            self._source_loader = source_loader
        self.ops: list[AnnotationOp] = []
        self.redo_stack: list[AnnotationOp] = []

    @property
    def source(self) -> Image.Image:
        if self._source is None:
            if self._source_loader is None:
                raise RuntimeError("AnnotationDocument source loader unavailable")
            loaded = self._source_loader()
            rgba = loaded if loaded.mode == "RGBA" else loaded.convert("RGBA")
            if rgba.size != (self._width, self._height):
                raise ValueError(
                    f"Loaded source image size {rgba.size} != expected {(self._width, self._height)}"
                )
            self._source = rgba
            self._source_loader = None
        return self._source

    @property
    def width(self) -> int:
        return self._width

    @property
    def height(self) -> int:
        return self._height

    def push(self, op: AnnotationOp) -> None:
        self.ops.append(op)
        self.redo_stack.clear()

    def undo(self) -> bool:
        if not self.ops:
            return False
        self.redo_stack.append(self.ops.pop())
        return True

    def redo(self) -> bool:
        if not self.redo_stack:
            return False
        self.ops.append(self.redo_stack.pop())
        return True

    def render_full_image(self, extra_op: AnnotationOp | None = None) -> Image.Image:
        """Render the full physical-resolution composited image in exact operation order."""
        ops = list(self.ops)
        if extra_op is not None:
            ops.append(extra_op)
        if not ops:
            return self.source.copy()

        current_pil = self.source.copy()
        pending_vectors: list[AnnotationOp] = []

        def flush_vectors() -> None:
            nonlocal current_pil, pending_vectors
            if not pending_vectors:
                return
            surface, _buf = _pil_rgba_to_cairo_argb32(current_pil)
            cr = cairo.Context(surface)
            for vop in pending_vectors:
                draw_vector_op_cairo(cr, vop)
            current_pil = _cairo_argb32_to_pil_rgba(surface)
            pending_vectors = []

        for op in ops:
            if isinstance(op, MosaicOp):
                flush_vectors()
                apply_mosaic_to_pil(current_pil, self.source, op)
            elif isinstance(op, TextOp):
                flush_vectors()
                apply_text_to_pil(current_pil, op)
            else:
                pending_vectors.append(op)

        flush_vectors()
        return current_pil

    def effective_export_scale(self, crop_box: PixelBox, requested_scale: int = 1) -> int:
        clamped = crop_box.clamped(self.width, self.height)
        scale = max(1, int(requested_scale))
        if scale > 1 and max(clamped.width, clamped.height) * scale > MAX_HIDPI_EXPORT_EDGE_PX:
            return 1
        return scale

    def export_cropped_image(
        self,
        crop_box: PixelBox,
        *,
        export_scale: int = 1,
        sharpen_upscaled: bool = True,
    ) -> Image.Image:
        clamped = crop_box.clamped(self.width, self.height)
        if clamped.width < 1 or clamped.height < 1:
            raise ValueError("Crop box is empty")

        scale = self.effective_export_scale(clamped, export_scale)
        if scale == 1:
            if not self.ops:
                return self.source.crop(clamped.as_tuple())
            full = self.render_full_image()
            return full.crop(clamped.as_tuple())

        # HiDPI (e.g. 2x) supersampled export:
        # 1. Upscale base screenshot with Lanczos + gentle edge-preserving UnsharpMask
        # 2. Apply MosaicOps from 1x source blocks scaled with NEAREST (sharp blocks, no leak)
        # 3. Rasterize vector & CJK text annotations natively at full `scale` resolution!
        out_w = clamped.width * scale
        out_h = clamped.height * scale
        base_crop = self.source.crop(clamped.as_tuple())
        current_pil = base_crop.resize((out_w, out_h), resample=Image.Resampling.LANCZOS)
        if sharpen_upscaled:
            alpha = current_pil.getchannel("A")
            rgb_sharp = current_pil.convert("RGB").filter(
                ImageFilter.UnsharpMask(radius=0.75, percent=45, threshold=2)
            )
            current_pil = rgb_sharp.convert("RGBA")
            current_pil.putalpha(alpha)

        if not self.ops:
            return current_pil

        pending_vectors: list[AnnotationOp] = []

        def flush_vectors() -> None:
            nonlocal current_pil, pending_vectors
            if not pending_vectors:
                return
            surface, _buf = _pil_rgba_to_cairo_argb32(current_pil)
            cr = cairo.Context(surface)
            for vop in pending_vectors:
                draw_vector_op_cairo(cr, vop)
            current_pil = _cairo_argb32_to_pil_rgba(surface)
            pending_vectors = []

        for op in self.ops:
            if isinstance(op, MosaicOp):
                flush_vectors()
                # Compute 1x mosaic on source, intersect with clamped crop, and NEAREST-scale
                m_left = int(clamp(math.floor(min(op.x0, op.x1)), 0, self.width))
                m_top = int(clamp(math.floor(min(op.y0, op.y1)), 0, self.height))
                m_right = int(clamp(math.ceil(max(op.x0, op.x1)), m_left, self.width))
                m_bottom = int(clamp(math.ceil(max(op.y0, op.y1)), m_top, self.height))
                ix0 = max(m_left, clamped.left)
                iy0 = max(m_top, clamped.top)
                ix1 = min(m_right, clamped.right)
                iy1 = min(m_bottom, clamped.bottom)
                if ix1 > ix0 and iy1 > iy0:
                    temp_1x = self.source.crop((m_left, m_top, m_right, m_bottom))
                    block = max(4, int(op.block_px))
                    mw, mh = m_right - m_left, m_bottom - m_top
                    sw = max(1, (mw + block - 1) // block)
                    sh = max(1, (mh + block - 1) // block)
                    pix_1x = temp_1x.resize((sw, sh), resample=Image.Resampling.BOX).resize(
                        (mw, mh), resample=Image.Resampling.NEAREST
                    )
                    sub_1x = pix_1x.crop((ix0 - m_left, iy0 - m_top, ix1 - m_left, iy1 - m_top))
                    sub_scaled = sub_1x.resize(
                        ((ix1 - ix0) * scale, (iy1 - iy0) * scale),
                        resample=Image.Resampling.NEAREST,
                    )
                    current_pil.paste(
                        sub_scaled, ((ix0 - clamped.left) * scale, (iy0 - clamped.top) * scale)
                    )
            elif isinstance(op, TextOp):
                flush_vectors()
                scaled_text = _scale_op(op, clamped.left, clamped.top, float(scale))
                assert isinstance(scaled_text, TextOp)
                apply_text_to_pil(current_pil, scaled_text)
            else:
                pending_vectors.append(_scale_op(op, clamped.left, clamped.top, float(scale)))

        flush_vectors()
        return current_pil

    def export_cropped_png_bytes(
        self,
        crop_box: PixelBox,
        *,
        export_scale: int = 1,
        monitor_scale: float = 1.0,
        sharpen_upscaled: bool = True,
    ) -> bytes:
        eff_scale = self.effective_export_scale(crop_box, export_scale)
        cropped = self.export_cropped_image(
            crop_box, export_scale=eff_scale, sharpen_upscaled=sharpen_upscaled
        )
        dpi_val = max(72, int(round(96.0 * max(1.0, monitor_scale) * eff_scale)))
        buf = io.BytesIO()
        cropped.save(buf, format="PNG", compress_level=1, dpi=(dpi_val, dpi_val))
        return buf.getvalue()
