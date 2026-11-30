#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = ["fonttools==4.69.1", "brotli==1.2.1", "skia-pathops==0.9.2"]
# ///
"""Build the Exopter typeface from the wordmark artwork.

The letters E, X, O, P, T and R are imported unchanged from
assets/logo-wordmark.svg. Every other glyph is drawn from the measurements of
those six letters: stem and bar weights, the slot height of the E, the corner
radii of the O and the diagonal weight of the X.

Lowercase codes map to the capitals; the bar weight leaves no room for a
lowercase at this cap height. Writes fonts/Exopter.ttf and fonts/Exopter.woff2.

Usage: uv run scripts/build-exopter-font.py
"""

from __future__ import annotations

import argparse
import math
import os
import re
from pathlib import Path

import pathops
from fontTools.feaLib.builder import addOpenTypeFeaturesFromString
from fontTools.fontBuilder import FontBuilder
from fontTools.pens.cu2quPen import Cu2QuPen
from fontTools.pens.roundingPen import RoundingPen
from fontTools.pens.transformPen import TransformPen
from fontTools.pens.ttGlyphPen import TTGlyphPen

ROOT = Path(__file__).resolve().parent.parent

FAMILY = "Exopter"
STYLE = "Regular"
VERSION = "1.000"
BUILD_EPOCH = "1795996800"  # fixed font timestamps keep rebuilds byte-identical

UPM = 1000
ASCENDER = 960
DESCENDER = -240

# Measurements taken from the wordmark, scaled so the cap height is 700 units.
LOGO_BASELINE = 40.572
LOGO_CAP_TOP = 62.1272
SCALE = 700 / (LOGO_CAP_TOP - LOGO_BASELINE)
CAP = 700
STEM = 196  # vertical strokes
BAR = 173  # top and bottom horizontal strokes
Y1, Y2, Y3, Y4 = 173, 266, 434, 527  # bar edges of the E; slots are 93 high
DIAG = 182  # diagonal strokes, measured across the stroke
R_OUT = 210  # outer corner of the O
R_IN = 59  # counter corner of the O
R_SLOT = 40  # closed end of a 93-unit slot
R_MID = 150  # outer corner where a middle bar turns

# Horizontal extent of each wordmark letter in the SVG coordinate space.
LOGO_SPANS = {
    "E": (33.099, 60.5),
    "X": (62.0, 95.0),
    "O": (95.5, 126.5),
    "P": (130.0, 158.8),
    "T": (159.5, 189.2),
    "E2": (191.5, 219.0),
    "R": (222.0, 252.0),
}


# --------------------------------------------------------------------------
# Geometry
# --------------------------------------------------------------------------


class Shape:
    """A filled region with boolean operators."""

    def __init__(self, path: pathops.Path | None = None):
        self.path = path if path is not None else pathops.Path()

    def __or__(self, other: "Shape") -> "Shape":
        return Shape(pathops.op(self.path, other.path, pathops.PathOp.UNION))

    def __sub__(self, other: "Shape") -> "Shape":
        return Shape(pathops.op(self.path, other.path, pathops.PathOp.DIFFERENCE))

    def transformed(self, matrix: tuple[float, ...]) -> "Shape":
        out = pathops.Path()
        self.path.draw(TransformPen(out.getPen(), matrix))
        return Shape(pathops.simplify(out, fix_winding=True))

    def shift(self, dx: float, dy: float = 0) -> "Shape":
        return self.transformed((1, 0, 0, 1, dx, dy))

    def mirror(self, width: float) -> "Shape":
        return self.transformed((-1, 0, 0, 1, width, 0))

    def turn(self, cx: float, cy: float) -> "Shape":
        return self.transformed((-1, 0, 0, -1, 2 * cx, 2 * cy))

    @property
    def empty(self) -> bool:
        return not list(self.path.segments)

    @property
    def bounds(self) -> tuple[float, float, float, float]:
        return self.path.bounds


def union(*shapes: Shape) -> Shape:
    out = shapes[0]
    for shape in shapes[1:]:
        out = out | shape
    return out


def poly(*points: tuple) -> Shape:
    """Closed polygon. A point may carry a third value: its corner radius."""
    pts = [(p[0], p[1], p[2] if len(p) > 2 else 0) for p in points]
    path = pathops.Path()
    started = False

    def go(x: float, y: float) -> None:
        nonlocal started
        if started:
            path.lineTo(x, y)
        else:
            path.moveTo(x, y)
            started = True

    count = len(pts)
    for i, (x, y, radius) in enumerate(pts):
        if radius <= 0:
            go(x, y)
            continue
        px, py, _ = pts[i - 1]
        nx, ny, _ = pts[(i + 1) % count]
        l1 = math.hypot(px - x, py - y)
        l2 = math.hypot(nx - x, ny - y)
        u1 = ((px - x) / l1, (py - y) / l1)
        u2 = ((nx - x) / l2, (ny - y) / l2)
        inner = math.acos(max(-1.0, min(1.0, u1[0] * u2[0] + u1[1] * u2[1])))
        tangent = min(radius / math.tan(inner / 2), l1, l2)
        effective = tangent * math.tan(inner / 2)
        handle = 4 / 3 * math.tan((math.pi - inner) / 4) * effective
        ax, ay = x + u1[0] * tangent, y + u1[1] * tangent
        bx, by = x + u2[0] * tangent, y + u2[1] * tangent
        go(ax, ay)
        path.cubicTo(
            ax - u1[0] * handle, ay - u1[1] * handle,
            bx - u2[0] * handle, by - u2[1] * handle,
            bx, by,
        )
    path.close()
    return Shape(pathops.simplify(path, fix_winding=True))


def rect(x0: float, y0: float, x1: float, y1: float) -> Shape:
    return poly((x0, y0), (x0, y1), (x1, y1), (x1, y0))


def rbox(x0: float, y0: float, x1: float, y1: float, radius) -> Shape:
    """Rectangle with corner radii (top-left, top-right, bottom-right, bottom-left)."""
    tl, tr, br, bl = radius if isinstance(radius, tuple) else (radius,) * 4
    return poly((x0, y0, bl), (x0, y1, tl), (x1, y1, tr), (x1, y0, br))


def stroke(x0: float, y0: float, x1: float, y1: float, hw: float) -> Shape:
    """Diagonal stroke with horizontal cuts; hw is its horizontal width."""
    h = hw / 2
    return poly((x0 - h, y0), (x0 + h, y0), (x1 + h, y1), (x1 - h, y1))


def slanted(run_per_rise: float, weight: float = DIAG) -> float:
    """Horizontal width of a stroke of the given weight and slope."""
    return weight * math.sqrt(run_per_rise**2 + 1)


def solve(fn, start: float = 220) -> float:
    """Fixed point of hw = fn(hw)."""
    hw = start
    for _ in range(60):
        hw = fn(hw)
    return hw


def bar_at(cx: float, cy: float, length: float, weight: float, degrees: float) -> Shape:
    a = math.radians(degrees)
    ux, uy = math.cos(a) * length / 2, math.sin(a) * length / 2
    vx, vy = -math.sin(a) * weight / 2, math.cos(a) * weight / 2
    return poly(
        (cx - ux - vx, cy - uy - vy), (cx - ux + vx, cy - uy + vy),
        (cx + ux + vx, cy + uy + vy), (cx + ux - vx, cy + uy - vy),
    )


def chevron(width: float, half: float, weight: float, cy: float = 350) -> Shape:
    """Chevron pointing left, tip at x = 0."""
    hw = solve(lambda v: slanted((width - v) / half, weight), weight * 1.4)
    return poly(
        (0, cy), (width - hw, cy + half), (width, cy + half),
        (hw, cy), (width, cy - half), (width - hw, cy - half),
    )


def corner_cut(x: float, y: float, radius: float, dx: int, dy: int) -> Shape:
    """Material to remove so the corner at (x, y) becomes round.

    dx and dy give the direction from the corner into the shape.
    """
    x1, y1 = x + dx * radius, y + dy * radius
    square = rect(min(x - 2 * dx, x1), min(y - 2 * dy, y1), max(x - 2 * dx, x1), max(y - 2 * dy, y1))
    far_x, far_y = x + dx * 3 * radius, y + dy * 3 * radius
    return square - rbox(min(x, far_x), min(y, far_y), max(x, far_x), max(y, far_y), radius)


def ring(x0: float, y0: float, x1: float, y1: float, weight: float, radius: float) -> Shape:
    inner = max(radius - weight, 0)
    return rbox(x0, y0, x1, y1, radius) - rbox(
        x0 + weight, y0 + weight, x1 - weight, y1 - weight, inner
    )


# --------------------------------------------------------------------------
# Wordmark letters
# --------------------------------------------------------------------------


def load_logo(svg_path: Path) -> dict[str, Shape]:
    text = svg_path.read_text(encoding="utf-8")
    pattern = re.compile(
        r'<path transform="matrix\(1 0 0 1 ([\d.\-]+) ([\d.\-]+)\)"[^>]*\sd="([^"]+)"'
    )
    groups_by_letter: dict[str, list] = {}
    for tx, ty, data in pattern.findall(text):
        tx, ty = float(tx), float(ty)
        tokens = re.findall(r"[MLCHVZ]|-?\d*\.?\d+", data)
        segments: list[tuple] = []
        i = 0
        x = y = 0.0
        command = ""
        while i < len(tokens):
            if tokens[i].isalpha():
                command = tokens[i]
                i += 1
                if command == "Z":
                    segments.append(("Z",))
                continue
            if command in "ML":
                x, y = float(tokens[i]) + tx, float(tokens[i + 1]) + ty
                segments.append((command, x, y))
                i += 2
                if command == "M":
                    command = "L"
            elif command == "H":
                x = float(tokens[i]) + tx
                segments.append(("L", x, y))
                i += 1
            elif command == "V":
                y = float(tokens[i]) + ty
                segments.append(("L", x, y))
                i += 1
            elif command == "C":
                values = [float(v) for v in tokens[i : i + 6]]
                coords = [v + (tx if n % 2 == 0 else ty) for n, v in enumerate(values)]
                segments.append(("C", *coords))
                x, y = coords[4], coords[5]
                i += 6
            else:
                raise ValueError(f"Unsupported path command {command!r}")
        xs = [s[-2] for s in segments if len(s) > 1]
        centre = (min(xs) + max(xs)) / 2
        name = next(k for k, (lo, hi) in LOGO_SPANS.items() if lo <= centre <= hi)
        groups_by_letter.setdefault(name, []).append(segments)

    shapes: dict[str, Shape] = {}
    for name in LOGO_SPANS:
        groups = groups_by_letter[name]
        left = min(s[-2] for group in groups for s in group if len(s) > 1)
        shape = None
        for group in groups:
            path = pathops.Path()
            for seg in group:
                if seg[0] == "M":
                    path.moveTo((seg[1] - left) * SCALE, (seg[2] - LOGO_BASELINE) * SCALE)
                elif seg[0] == "L":
                    path.lineTo((seg[1] - left) * SCALE, (seg[2] - LOGO_BASELINE) * SCALE)
                elif seg[0] == "C":
                    pts = [
                        ((seg[n] - left) * SCALE, (seg[n + 1] - LOGO_BASELINE) * SCALE)
                        for n in (1, 3, 5)
                    ]
                    path.cubicTo(*pts[0], *pts[1], *pts[2])
                else:
                    path.close()
            piece = Shape(pathops.simplify(path, fix_winding=True))
            shape = piece if shape is None else shape | piece
        shapes[name] = shape
    return shapes


# --------------------------------------------------------------------------
# Drawn glyphs. Each function returns ink with its left edge at x = 0.
# --------------------------------------------------------------------------

STEM_SHAPE = rect(0, 0, STEM, CAP)


def slot_right(x0: float, y0: float, x1: float) -> Shape:
    """93-unit slot open to the right, closed with a round end at x0."""
    return rbox(x0, y0, x1 + 2, y0 + 93, (R_SLOT, 0, 0, R_SLOT))


def slot_left(x1: float, y0: float) -> Shape:
    return rbox(-2, y0, x1, y0 + 93, (0, R_SLOT, R_SLOT, 0))


def draw_a() -> Shape:
    w = 1000
    hw = solve(lambda v: slanted((w / 2 - v / 2) / CAP))
    left = stroke(hw / 2, 0, w / 2, CAP, hw)
    return union(left, left.mirror(w), rect(200, 130, 800, 298))


def draw_b() -> Shape:
    w = 900
    outer = rbox(0, 350, w - 40, CAP, (0, 170, 70, 0)) | rbox(0, 0, w, 350, (0, 110, 175, 0))
    upper = rbox(STEM, Y3, w - 40 - STEM, Y4, (0, 46, 46, 0))
    lower = rbox(STEM, Y1, w - STEM, Y2, (0, 46, 46, 0))
    return outer - upper - lower


def draw_c(w: float = 900) -> Shape:
    return rbox(0, 0, w, CAP, (R_OUT, 0, 0, R_OUT)) - rbox(
        STEM, Y1, w + 2, Y4, (R_IN, 0, 0, R_IN)
    )


def draw_d() -> Shape:
    w = 985
    return rbox(0, 0, w, CAP, (0, R_OUT, R_OUT, 0)) - rbox(
        STEM, Y1, w - STEM, Y4, (0, R_IN, R_IN, 0)
    )


def draw_f() -> Shape:
    # The P without the right side of its bowl: the arm meets the stem at a point.
    w = 850
    arm = poly((STEM, 387), (w - 50, 387), (w - 50, 220), (260, 220))
    return union(STEM_SHAPE, rect(0, Y4, w, CAP), arm)


def draw_g() -> Shape:
    w = 950
    outer = rbox(0, 0, w, CAP, (R_OUT, 0, R_OUT, R_OUT))
    counter = rbox(STEM, Y1, w - STEM, Y4, (R_IN, 0, R_IN, R_IN))
    opening = rect(w - STEM - 2, Y3, w + 2, Y4)
    return (outer - counter - opening) | rect(475, Y2, w - STEM + 2, Y3)


def draw_h() -> Shape:
    w = 950
    return union(STEM_SHAPE, STEM_SHAPE.shift(w - STEM), rect(0, Y2, w, Y3))


def draw_j() -> Shape:
    w = 760
    outer = rbox(0, 0, w, CAP, (0, 0, R_OUT, R_OUT))
    return outer - rbox(STEM, Y1, w - STEM, CAP + 10, (0, 0, R_IN, R_IN)) - rect(
        -2, 290, w - STEM, CAP + 2
    )


def draw_k() -> Shape:
    w = 940
    tip = 126
    hw = solve(lambda v: slanted((w - v - tip) / 350))
    arms = poly((w - hw, CAP), (w, CAP), (tip + hw, 350), (w, 0), (w - hw, 0), (tip, 350))
    return STEM_SHAPE | arms


def draw_l() -> Shape:
    return STEM_SHAPE | rect(0, 0, 800, BAR)


def draw_m() -> Shape:
    w = 1180
    flat = 200
    c = (w / 2 - flat / 2) / CAP
    hw = slanted(c)
    notch = CAP - (w / 2 - hw) / c
    inner = CAP - STEM / c
    return poly(
        (0, 0), (0, CAP), (hw, CAP), (w / 2, notch), (w - hw, CAP), (w, CAP), (w, 0),
        (w - STEM, 0), (w - STEM, inner), (w / 2 + flat / 2, 0), (w / 2 - flat / 2, 0),
        (STEM, inner), (STEM, 0),
    )


def draw_n() -> Shape:
    w = 1000
    hw = solve(lambda v: slanted((w - v) / CAP))
    c = (w - hw) / CAP
    return poly(
        (0, 0), (0, CAP), (hw, CAP), (w - STEM, CAP - (w - STEM - hw) / c), (w - STEM, CAP),
        (w, CAP), (w, 0), (w - hw, 0), (STEM, CAP - STEM / c), (STEM, 0),
    )


def draw_q(o: Shape) -> Shape:
    return o | stroke(631, 262, 920, -110, 222)


def draw_s(w: float = 900, square_top: bool = False) -> Shape:
    upper = rbox(0, Y2, w, CAP, (0 if square_top else R_OUT, 0, 0, 0))
    lower = rbox(0, 0, w, Y3, (0, 0, R_OUT, 0))
    body = (upper | lower) - slot_right(STEM, Y3, w) - slot_left(w - STEM, Y1)
    if not square_top:
        body = body - corner_cut(0, Y2, R_MID, 1, 1)
    return body - corner_cut(w, Y3, R_MID, -1, -1)


def draw_u() -> Shape:
    w = 950
    return rbox(0, 0, w, CAP, (0, 0, R_OUT, R_OUT)) - rbox(
        STEM, Y1, w - STEM, CAP + 10, (0, 0, R_IN, R_IN)
    )


def draw_v() -> Shape:
    w = 1000
    hw = solve(lambda v: slanted((w / 2 - v / 2) / CAP))
    left = stroke(hw / 2, CAP, w / 2, 0, hw)
    return left | left.mirror(w)


def draw_w() -> Shape:
    w = 1420
    hw = solve(lambda v: slanted(((w / 2 - v / 2) / 2) / CAP))
    d = (w / 2 - hw / 2) / 2
    first = stroke(hw / 2, CAP, hw / 2 + d, 0, hw)
    second = stroke(hw / 2 + d, 0, w / 2, CAP, hw)
    half = first | second
    return half | half.mirror(w)


def draw_y() -> Shape:
    w = 1000
    joint = 300
    left, right = w / 2 - STEM / 2, w / 2 + STEM / 2
    c = left / (CAP - joint)
    hw = slanted(c)
    notch = CAP - (w / 2 - hw) / c
    return poly(
        (0, CAP), (hw, CAP), (w / 2, notch), (w - hw, CAP), (w, CAP),
        (right, joint), (right, 0), (left, 0), (left, joint),
    )


def draw_z() -> Shape:
    w = 930
    rise = Y4 - Y1
    hw = solve(lambda v: slanted((w - v) / rise), 340)
    return poly(
        (0, CAP), (w, CAP), (w, Y4), (hw, Y1), (w, Y1), (w, 0),
        (0, 0), (0, Y1), (w - hw, Y4), (0, Y4),
    )


def draw_ae() -> Shape:
    w = 1400
    top = 520
    hw = solve(lambda v: slanted((top - v / 2) / CAP))
    return union(
        stroke(hw / 2, 0, top, CAP, hw),
        rect(600, 0, 600 + STEM, CAP),
        rect(top, Y4, w, CAP),
        rect(330, Y2, w - 50, Y3),
        rect(600, 0, w, BAR),
    )


def draw_oe() -> Shape:
    body = rbox(0, 0, 880, CAP, (R_OUT, 0, 0, R_OUT)) - rbox(STEM, Y1, 880 - STEM, Y4, R_IN)
    return union(
        body, rect(870, Y4, 1480, CAP), rect(870, Y2, 1430, Y3), rect(870, 0, 1480, BAR)
    )


def draw_oslash(o: Shape) -> Shape:
    run, rise = 865, 820
    return o | stroke(60, -60, 60 + run, -60 + rise, 110 * math.hypot(run, rise) / rise)


# Figures


def draw_zero() -> Shape:
    w = 880
    return rbox(0, 0, w, CAP, R_OUT) - rbox(STEM, Y1, w - STEM, Y4, R_IN)


def draw_one() -> Shape:
    return poly((0, Y4), (0, CAP), (420, CAP), (420, 0), (224, 0), (224, Y4))


def draw_two() -> Shape:
    w = 860
    upper = rbox(0, Y2, w, CAP, (0, R_OUT, 0, 0))
    lower = rect(0, 0, w, Y3)
    body = (upper | lower) - slot_left(w - STEM, Y3) - slot_right(STEM, Y1, w)
    return body - corner_cut(w, Y2, R_MID, -1, 1) - corner_cut(0, Y3, R_MID, 1, -1)


def draw_three() -> Shape:
    w = 860
    outer = rbox(0, 350, w - 40, CAP, (0, 170, 70, 0)) | rbox(0, 0, w, 350, (0, 110, 175, 0))
    return (
        outer
        - rbox(-2, Y3, w - 40 - STEM, Y4, (0, 46, 46, 0))
        - rbox(-2, Y1, w - STEM, Y2, (0, 46, 46, 0))
        - rect(-2, Y2, 150, Y3)
    )


def draw_four() -> Shape:
    w = 900
    return union(
        rect(0, 220, STEM, CAP), rect(0, 220, w, 393), rect(w - STEM - 70, 0, w - 70, CAP)
    )


def draw_six() -> Shape:
    w = 880
    bowl = rbox(0, 0, w, Y3, (0, R_OUT, R_OUT, R_OUT))
    upper = rbox(0, Y2, w - R_OUT, CAP, (R_OUT, 0, 0, 0)) | rect(w - R_OUT - 2, Y4, w, CAP)
    return (bowl | upper) - slot_right(STEM, Y3, w) - rbox(STEM, Y1, w - STEM, Y2, R_SLOT)


def draw_seven() -> Shape:
    w = 850
    foot = 230
    hw = solve(lambda v: slanted((w - foot - v) / Y4))
    return poly(
        (0, CAP), (w, CAP), (w, Y4), (foot + hw, 0), (foot, 0), (w - hw, Y4), (0, Y4)
    )


def draw_eight() -> Shape:
    w = 900
    outer = rbox(30, 350, w - 30, CAP, (170, 170, 70, 70)) | rbox(0, 0, w, 350, (100, 100, 175, 175))
    return outer - rbox(30 + STEM, Y3, w - 30 - STEM, Y4, 46) - rbox(STEM, Y1, w - STEM, Y2, 46)


# Punctuation and symbols

DOT = rect(0, 0, STEM, BAR)
COMMA = DOT | poly((70, 4), (STEM, 4), (112, -165), (0, -165))


def draw_question() -> Shape:
    w = 760
    hook = rbox(0, Y2, w, CAP, (0, R_OUT, R_OUT, 0)) - slot_left(w - STEM, Y3) - rect(-2, Y2 - 2, 282, Y3)
    return hook | DOT.shift(282)


def draw_paren() -> Shape:
    w = 380
    return rbox(0, -110, w, 810, (R_OUT, 0, 0, R_OUT)) - rbox(
        STEM, -110 + BAR, w + 2, 810 - BAR, (R_IN, 0, 0, R_IN)
    )


def draw_bracket() -> Shape:
    w = 380
    return rect(0, -110, w, 810) - rect(STEM, -110 + BAR, w + 2, 810 - BAR)


def draw_ampersand() -> Shape:
    body = rbox(0, 0, 560, CAP, (R_OUT, 0, 0, R_OUT)) - slot_right(STEM, Y3, 560) - slot_right(STEM, Y1, 560)
    return union(body, rect(400, Y2, 900, Y3), rect(640, 133, 640 + STEM, 567))


def draw_at() -> Shape:
    outer = ring(0, -150, 1300, 750, 120, 260) - rect(860, -160, 1310, 125)
    letter = ring(420, 125, 880, 475, 110, 120)
    return union(outer, letter, rect(840, 125, 1300, 235))


def draw_sterling() -> Shape:
    top = rbox(180, 350, 800, CAP, (R_OUT, 0, 0, 0)) - rect(180 + STEM, 348, 802, Y4)
    return union(
        top, rect(180, 0, 180 + STEM, 400), rect(40, Y2, 620, 400), rect(40, 0, 840, BAR)
    )


def draw_wave(x0: float, y0: float, w: float, h: float, weight: float) -> Shape:
    mid = w / 2
    step = h - weight
    return poly(
        (x0, y0 + step), (x0, y0 + h), (x0 + mid - 40, y0 + h), (x0 + mid + 40, y0 + weight),
        (x0 + w, y0 + weight), (x0 + w, y0), (x0 + mid + 40, y0), (x0 + mid - 40, y0 + step),
    )


# Accents, drawn with their left edge at x = 0 above the cap height.
ACCENTS = {
    "grave": poly((130, 760), (320, 760), (190, 890), (0, 890)),
    "acute": poly((0, 760), (190, 760), (320, 890), (130, 890)),
    "circumflex": poly(
        (0, 760), (135, 890), (225, 890), (360, 760), (215, 760), (180, 795), (145, 760)
    ),
    "tilde": draw_wave(0, 760, 430, 140, 100),
    "dieresis": rect(0, 765, 150, 885) | rect(240, 765, 390, 885),
    "ring": ring(0, 750, 250, 950, 72, 90),
    "cedilla": poly((30, 6), (160, 6), (100, -170), (-30, -170)),
}


def with_accent(base: Shape, accent: str) -> Shape:
    mark = ACCENTS[accent]
    x0, _, x1, _ = base.bounds
    m0, _, m1, _ = mark.bounds
    return base | mark.shift((x0 + x1) / 2 - (m0 + m1) / 2)


# --------------------------------------------------------------------------
# Glyph set
# --------------------------------------------------------------------------

# name -> (left side bearing, right side bearing)
SIDE_BEARINGS = {
    "A": (18, 18), "B": (66, 50), "C": (66, 45), "D": (66, 66), "E": (66, 65),
    "F": (66, 35), "G": (66, 60), "H": (66, 66), "I": (66, 66), "J": (40, 66),
    "K": (66, 18), "L": (66, 30), "M": (66, 66), "N": (66, 66), "O": (66, 67),
    "P": (66, 40), "Q": (66, 30), "R": (66, 24), "S": (55, 55), "T": (27, 27),
    "U": (66, 66), "V": (18, 18), "W": (18, 18), "X": (18, 18), "Y": (18, 18),
    "Z": (45, 45), "AE": (18, 65), "OE": (66, 65), "Oslash": (66, 67),
    "germandbls": (55, 55),
}
FIGURE_ADVANCE = 1000
SPACE_ADVANCE = 380

# Pairs that reproduce the wordmark, then the open diagonal pairs.
KERNING = {
    ("X", "O"): -41, ("P", "T"): -22,
    ("A", "T"): -70, ("T", "A"): -70, ("A", "V"): -80, ("V", "A"): -80,
    ("A", "Y"): -80, ("Y", "A"): -80, ("A", "W"): -50, ("W", "A"): -50,
    ("L", "T"): -70, ("L", "V"): -60, ("L", "Y"): -70, ("F", "A"): -60,
    ("P", "A"): -70, ("T", "J"): -60, ("K", "O"): -20,
    ("T", "period"): -60, ("T", "comma"): -60, ("V", "period"): -70,
    ("V", "comma"): -70, ("Y", "period"): -70, ("Y", "comma"): -70,
    ("P", "period"): -70, ("P", "comma"): -70, ("F", "period"): -70,
    ("F", "comma"): -70,
}

ACCENTED = {
    "A": ["grave", "acute", "circumflex", "tilde", "dieresis", "ring"],
    "C": ["cedilla"],
    "E": ["grave", "acute", "circumflex", "dieresis"],
    "I": ["grave", "acute", "circumflex", "dieresis"],
    "N": ["tilde"],
    "O": ["grave", "acute", "circumflex", "tilde", "dieresis"],
    "U": ["grave", "acute", "circumflex", "dieresis"],
    "Y": ["acute", "dieresis"],
}

# Unicode values of the accented capitals, with their lowercase partners.
ACCENTED_CODES = {
    "Agrave": (0xC0, 0xE0), "Aacute": (0xC1, 0xE1), "Acircumflex": (0xC2, 0xE2),
    "Atilde": (0xC3, 0xE3), "Adieresis": (0xC4, 0xE4), "Aring": (0xC5, 0xE5),
    "Ccedilla": (0xC7, 0xE7), "Egrave": (0xC8, 0xE8), "Eacute": (0xC9, 0xE9),
    "Ecircumflex": (0xCA, 0xEA), "Edieresis": (0xCB, 0xEB), "Igrave": (0xCC, 0xEC),
    "Iacute": (0xCD, 0xED), "Icircumflex": (0xCE, 0xEE), "Idieresis": (0xCF, 0xEF),
    "Ntilde": (0xD1, 0xF1), "Ograve": (0xD2, 0xF2), "Oacute": (0xD3, 0xF3),
    "Ocircumflex": (0xD4, 0xF4), "Otilde": (0xD5, 0xF5), "Odieresis": (0xD6, 0xF6),
    "Ugrave": (0xD9, 0xF9), "Uacute": (0xDA, 0xFA), "Ucircumflex": (0xDB, 0xFB),
    "Udieresis": (0xDC, 0xFC), "Yacute": (0xDD, 0xFD), "Ydieresis": (0x178, 0xFF),
}

FIGURE_NAMES = ["zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine"]


def build_glyphs(logo: dict[str, Shape]) -> tuple[dict, dict, dict]:
    """Return ink shapes, advance rules and the character map."""
    ink: dict[str, Shape] = {}
    bearings: dict[str, tuple[float, float]] = {}
    fixed: dict[str, float] = {}
    cmap: dict[int, str] = {}

    def add(name: str, shape: Shape, sb=(50, 50), codes=(), advance=None) -> None:
        ink[name] = shape
        bearings[name] = sb
        if advance is not None:
            fixed[name] = advance
        for code in codes:
            cmap[code] = name

    letters = {
        "A": draw_a(), "B": draw_b(), "C": draw_c(), "D": draw_d(), "E": logo["E"],
        "F": draw_f(), "G": draw_g(), "H": draw_h(), "I": STEM_SHAPE, "J": draw_j(),
        "K": draw_k(), "L": draw_l(), "M": draw_m(), "N": draw_n(), "O": logo["O"],
        "P": logo["P"], "Q": draw_q(logo["O"]), "R": logo["R"], "S": draw_s(),
        "T": logo["T"], "U": draw_u(), "V": draw_v(), "W": draw_w(), "X": logo["X"],
        "Y": draw_y(), "Z": draw_z(),
    }
    for name, shape in letters.items():
        add(name, shape, SIDE_BEARINGS[name], (ord(name), ord(name.lower())))

    for base, marks in ACCENTED.items():
        for mark in marks:
            name = base + mark
            add(name, with_accent(letters[base], mark), SIDE_BEARINGS[base], ACCENTED_CODES[name])

    add("AE", draw_ae(), SIDE_BEARINGS["AE"], (0xC6, 0xE6))
    add("OE", draw_oe(), SIDE_BEARINGS["OE"], (0x152, 0x153))
    add("Oslash", draw_oslash(logo["O"]), SIDE_BEARINGS["Oslash"], (0xD8, 0xF8))
    s = letters["S"]
    add("germandbls", s | s.shift(1010), SIDE_BEARINGS["germandbls"], (0xDF, 0x1E9E))

    six = draw_six()
    figures = [
        draw_zero(), draw_one(), draw_two(), draw_three(), draw_four(),
        draw_s(860, square_top=True), six, draw_seven(), draw_eight(), six.turn(440, 350),
    ]
    for digit, (name, shape) in enumerate(zip(FIGURE_NAMES, figures)):
        add(name, shape, codes=(0x30 + digit,), advance=FIGURE_ADVANCE)

    hyphen = rect(0, Y2, 400, Y3)
    exclam = rect(0, Y2, STEM, CAP) | DOT
    question = draw_question()
    paren, bracket = draw_paren(), draw_bracket()
    brace = bracket.shift(80) | rect(0, Y2 + 10, 90, Y3 - 10)
    less = chevron(520, 280, 150)
    guil = chevron(300, 210, 130)
    quote = rect(0, 450, 150, CAP)
    raised = COMMA.shift(0, Y4)
    turned = raised.turn(STEM / 2, (CAP + Y4 - 165) / 2)
    ring_small = ring(0, 380, 320, 700, 100, 110)
    plus = rect(0, Y2, 560, Y3) | rect(182, 70, 378, 630)

    add("period", DOT, (60, 60), (0x2E,))
    add("comma", COMMA, (60, 60), (0x2C,))
    add("colon", DOT | DOT.shift(0, 380), (60, 60), (0x3A,))
    add("semicolon", COMMA | DOT.shift(0, 380), (60, 60), (0x3B,))
    add("ellipsis", union(DOT, DOT.shift(300), DOT.shift(600)), (60, 60), (0x2026,))
    add("exclam", exclam, (66, 66), (0x21,))
    add("exclamdown", exclam.turn(STEM / 2, 350), (66, 66), (0xA1,))
    add("question", question, (40, 55), (0x3F,))
    add("questiondown", question.turn(380, 350), (55, 40), (0xBF,))
    add("hyphen", hyphen, (50, 50), (0x2D, 0xAD, 0x2010, 0x2011))
    add("endash", rect(0, Y2, 620, Y3), (50, 50), (0x2013,))
    add("emdash", rect(0, Y2, 1000, Y3), (40, 40), (0x2014,))
    add("underscore", rect(0, -200, 800, -90), (0, 0), (0x5F,))
    add("periodcentered", DOT.shift(0, 264), (60, 60), (0xB7,))
    add("bullet", rect(0, 215, 270, 485), (60, 60), (0x2022,))
    add("slash", stroke(85, -80, 445, 780, 170), (20, 20), (0x2F,))
    add("backslash", stroke(85, -80, 445, 780, 170).mirror(530), (20, 20), (0x5C,))
    add("bar", rect(0, -120, 150, 820), (80, 80), (0x7C,))
    add("parenleft", paren, (60, 30), (0x28,))
    add("parenright", paren.mirror(380), (30, 60), (0x29,))
    add("bracketleft", bracket, (66, 30), (0x5B,))
    add("bracketright", bracket.mirror(380), (30, 66), (0x5D,))
    add("braceleft", brace, (40, 30), (0x7B,))
    add("braceright", brace.mirror(460), (30, 40), (0x7D,))
    add("quotesingle", quote, (60, 60), (0x27,))
    add("quotedbl", quote | quote.shift(240), (60, 60), (0x22,))
    add("quoteright", raised, (50, 50), (0x2019,))
    add("quoteleft", turned, (50, 50), (0x2018,))
    add("quotedblright", raised | raised.shift(280), (50, 50), (0x201D,))
    add("quotedblleft", turned | turned.shift(280), (50, 50), (0x201C,))
    add("quotesinglbase", COMMA, (50, 50), (0x201A,))
    add("quotedblbase", COMMA | COMMA.shift(280), (50, 50), (0x201E,))
    add("guilsinglleft", guil, (50, 50), (0x2039,))
    add("guilsinglright", guil.mirror(300), (50, 50), (0x203A,))
    add("guillemotleft", guil | guil.shift(260), (50, 50), (0xAB,))
    add("guillemotright", (guil | guil.shift(260)).mirror(560), (50, 50), (0xBB,))
    add("less", less, (50, 50), (0x3C,))
    add("greater", less.mirror(520), (50, 50), (0x3E,))
    add("plus", plus, (50, 50), (0x2B,))
    add("minus", rect(0, Y2, 560, Y3), (50, 50), (0x2212,))
    add("equal", rect(0, 147, 560, 297) | rect(0, 403, 560, 553), (50, 50), (0x3D,))
    add("multiply", bar_at(260, 350, 640, 150, 45) | bar_at(260, 350, 640, 150, -45), (50, 50), (0xD7,))
    add("divide", union(rect(0, Y2, 560, Y3), rect(182, 500, 378, 650), rect(182, 50, 378, 200)), (50, 50), (0xF7,))
    add("plusminus", plus.shift(0, 110) | rect(0, 0, 560, 130), (50, 50), (0xB1,))
    add("asterisk", union(*(bar_at(190, 520, 380, 110, a) for a in (90, 30, 150))), (40, 40), (0x2A,))
    add("numbersign", union(
        stroke(250, 0, 350, CAP, 150), stroke(540, 0, 640, CAP, 150),
        rect(40, 150, 850, 280), rect(40, 420, 850, 550),
    ), (40, 40), (0x23,))
    add("percent", union(
        ring_small, ring_small.shift(600, -380), stroke(290, 0, 630, CAP, 150)
    ), (50, 50), (0x25,))
    add("degree", ring_small, (50, 50), (0xB0,))
    add("ampersand", draw_ampersand(), (66, 50), (0x26,))
    add("at", draw_at(), (60, 60), (0x40,))
    add("dollar", union(s, rect(380, -95, 520, 10), rect(380, 690, 520, 795)), (55, 55), (0x24,))
    add("Euro", draw_c() | rect(-90, Y2, 560, Y3), (40, 45), (0x20AC,))
    add("sterling", draw_sterling(), (40, 45), (0xA3,))
    add("asciicircum", ACCENTS["circumflex"].shift(0, -190), (50, 50), (0x5E,))
    add("asciitilde", draw_wave(0, 230, 600, 240, 130), (50, 50), (0x7E,))
    add("grave", ACCENTS["grave"].shift(0, -190), (50, 50), (0x60,))
    add("acute", ACCENTS["acute"].shift(0, -190), (50, 50), (0xB4,))
    add("dieresis", ACCENTS["dieresis"].shift(0, -190), (50, 50), (0xA8,))

    for name, code, advance in (
        ("space", 0x20, SPACE_ADVANCE), ("nbspace", 0xA0, SPACE_ADVANCE),
        ("thinspace", 0x2009, 190), ("narrownbspace", 0x202F, 190),
    ):
        add(name, Shape(), codes=(code,), advance=advance)

    return ink, {"bearings": bearings, "fixed": fixed}, cmap


# --------------------------------------------------------------------------
# Font assembly
# --------------------------------------------------------------------------


def place(shape: Shape, name: str, rules: dict) -> tuple[Shape, int]:
    """Apply side bearings; return the positioned shape and its advance."""
    if shape.empty:
        return shape, int(rules["fixed"][name])
    x0, _, x1, _ = shape.bounds
    width = x1 - x0
    if name in rules["fixed"]:
        advance = rules["fixed"][name]
        return shape.shift((advance - width) / 2 - x0), int(advance)
    left, right = rules["bearings"][name]
    return shape.shift(left - x0), round(left + width + right)


def to_glyph(shape: Shape):
    pen = TTGlyphPen(None)
    shape.path.draw(Cu2QuPen(RoundingPen(pen), 0.5, reverse_direction=True))
    return pen.glyph()


def notdef() -> Shape:
    return rect(0, 0, 500, CAP) - rect(70, 70, 430, CAP - 70)


def build_font(logo_path: Path):
    logo = load_logo(logo_path)
    ink, rules, cmap = build_glyphs(logo)
    ink = {".notdef": notdef(), **ink}
    rules["bearings"][".notdef"] = (50, 50)

    glyphs, metrics = {}, {}
    for name, shape in ink.items():
        placed, advance = place(shape, name, rules)
        glyph = to_glyph(placed)
        glyphs[name] = glyph
        lsb = round(placed.bounds[0]) if glyph.numberOfContours else 0
        metrics[name] = (advance, lsb)

    builder = FontBuilder(UPM, isTTF=True)
    builder.setupGlyphOrder(list(glyphs))
    builder.setupCharacterMap(cmap)
    builder.setupGlyf(glyphs)
    builder.setupHorizontalMetrics(metrics)
    builder.setupHorizontalHeader(ascent=ASCENDER, descent=DESCENDER)
    builder.setupNameTable({
        "familyName": FAMILY,
        "styleName": STYLE,
        "uniqueFontIdentifier": f"{FAMILY}-{STYLE}:{VERSION}",
        "fullName": FAMILY,
        "psName": f"{FAMILY}-{STYLE}",
        "version": f"Version {VERSION}",
        "copyright": "Copyright Exopter. All rights reserved.",
        "designer": "Exopter",
        "description": "Display capitals extended from the Exopter wordmark.",
    })
    builder.setupOS2(
        sTypoAscender=ASCENDER, sTypoDescender=DESCENDER, sTypoLineGap=0,
        usWinAscent=ASCENDER, usWinDescent=-DESCENDER,
        sCapHeight=CAP, sxHeight=CAP, usWeightClass=400, usWidthClass=7,
        fsSelection=0x40 | 0x80, achVendID="EXOP", version=4,
    )
    builder.setupPost(underlinePosition=-145, underlineThickness=110)
    pairs = "\n".join(f"    pos {a} {b} {value};" for (a, b), value in KERNING.items())
    addOpenTypeFeaturesFromString(
        builder.font,
        "languagesystem DFLT dflt;\nlanguagesystem latn dflt;\n"
        f"feature kern {{\n{pairs}\n}} kern;\n",
    )
    return builder.font


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--logo", type=Path, default=ROOT / "assets" / "logo-wordmark.svg")
    parser.add_argument("--out", type=Path, default=ROOT / "fonts")
    args = parser.parse_args()
    os.environ.setdefault("SOURCE_DATE_EPOCH", BUILD_EPOCH)

    font = build_font(args.logo)
    args.out.mkdir(parents=True, exist_ok=True)
    ttf = args.out / f"{FAMILY}.ttf"
    font.save(ttf)
    font.flavor = "woff2"
    font.save(args.out / f"{FAMILY}.woff2")
    print(f"{ttf} ({len(font.getGlyphOrder())} glyphs)")


if __name__ == "__main__":
    main()
