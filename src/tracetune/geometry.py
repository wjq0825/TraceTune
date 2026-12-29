"""2D computational geometry primitives and spatial obstacle index for PCB routing.

Supports native JLCEDA Pro .epcb2 entities:
- LINE & ARC (trace segments & curved traces)
- VIA (through-hole and blind/buried vias with RULE layer spans)
- PAD (standalone PCB pads & FOOTPRINT pads transformed by COMPONENT placement,
  including exact oriented-box / capsule clearance and bottom-layer Y-mirror + layer flip)
- BOARD (TPcbBoard singleton outline) & POLY (outline on ELayerCode.Outline = 11)
- FILL (layerId == 12 board cutouts/slots with parallel rings)
- REGION (keepout / prohibit zones with regionType='PROHIBIT' and 'TRACK' in prohibitType)
- Stateful TPcbSinglePolygon parser supporting L, ARC, CARC, C, R, and CIRCLE
- TPcbComplexPolygon (outer ring + inner cutout/hole rings, plus parallel/even-odd helpers)
"""

from __future__ import annotations

import json
import math
from collections import defaultdict
from dataclasses import dataclass
from typing import Any

from tracetune.codec import EpcbDocument

LAYER_TOP = 1
LAYER_BOTTOM = 2
LAYER_OUTLINE = 11
LAYER_MULTI = 12


@dataclass(frozen=True)
class Point2D:
    x: float
    y: float

    def distance_to(self, other: Point2D) -> float:
        return math.hypot(self.x - other.x, self.y - other.y)


@dataclass(frozen=True)
class BBox:
    min_x: float
    min_y: float
    max_x: float
    max_y: float

    def expanded(self, margin: float) -> BBox:
        return BBox(
            self.min_x - margin,
            self.min_y - margin,
            self.max_x + margin,
            self.max_y + margin,
        )

    def intersects(self, other: BBox) -> bool:
        return not (
            self.max_x < other.min_x
            or other.max_x < self.min_x
            or self.max_y < other.min_y
            or other.max_y < self.min_y
        )


@dataclass(frozen=True)
class ObstacleSegment:
    """Linear obstacle (trace segment or board-outline/keepout edge) on a layer."""

    kind: str  # "trace" | "outline" | "keepout"
    record_id: str
    net_name: str
    layer_id: int  # 0 means all layers (e.g. board outline / multi-layer keepout)
    x1: float
    y1: float
    x2: float
    y2: float
    half_width: float

    @property
    def bbox(self) -> BBox:
        return BBox(
            min(self.x1, self.x2) - self.half_width,
            min(self.y1, self.y2) - self.half_width,
            max(self.x1, self.x2) + self.half_width,
            max(self.y1, self.y2) + self.half_width,
        )


@dataclass(frozen=True)
class ObstacleCircle:
    """Circular, oriented-rectangle, or capsule obstacle (via or pad) spanning one or all layers."""

    kind: str  # "via" | "pad"
    record_id: str
    net_name: str
    layer_id: int  # 0 means through-hole / multi-layer (all layers)
    cx: float
    cy: float
    radius: float
    shape: str = "circle"  # "circle" | "rect" | "oval"
    half_w: float = 0.0
    half_h: float = 0.0
    angle_deg: float = 0.0
    corner_radius: float = 0.0

    @property
    def bbox(self) -> BBox:
        if self.shape in ("rect", "oval") and self.half_w > 0.0 and self.half_h > 0.0:
            rad = math.radians(self.angle_deg)
            ca, sa = abs(math.cos(rad)), abs(math.sin(rad))
            ex = ca * self.half_w + sa * self.half_h
            ey = sa * self.half_w + ca * self.half_h
            return BBox(self.cx - ex, self.cy - ey, self.cx + ex, self.cy + ey)
        return BBox(
            self.cx - self.radius,
            self.cy - self.radius,
            self.cx + self.radius,
            self.cy + self.radius,
        )


@dataclass(frozen=True)
class ObstaclePolygon:
    """Filled keepout or cutout polygon (e.g. TPcbRegion PROHIBIT TRACK or layer-12 FILL slot)."""

    kind: str  # "keepout" | "cutout" | "pad"
    record_id: str
    layer_id: int  # 0 means all layers
    rings: tuple[tuple[tuple[float, float], ...], ...]
    bbox: BBox
    net_name: str = ""


def point_to_segment_distance(
    px: float, py: float, x1: float, y1: float, x2: float, y2: float
) -> float:
    """Exact Euclidean distance from point (px, py) to segment (x1, y1)-(x2, y2)."""
    dx = x2 - x1
    dy = y2 - y1
    len_sq = dx * dx + dy * dy
    if len_sq <= 1e-12:
        return math.hypot(px - x1, py - y1)
    t = ((px - x1) * dx + (py - y1) * dy) / len_sq
    t = max(0.0, min(1.0, t))
    proj_x = x1 + t * dx
    proj_y = y1 + t * dy
    return math.hypot(px - proj_x, py - proj_y)


def _orient(ax: float, ay: float, bx: float, by: float, cx: float, cy: float) -> float:
    return (bx - ax) * (cy - ay) - (by - ay) * (cx - ax)


def segments_intersect(
    ax1: float,
    ay1: float,
    ax2: float,
    ay2: float,
    bx1: float,
    by1: float,
    bx2: float,
    by2: float,
) -> bool:
    """Check if closed segments A and B intersect."""
    if (
        max(ax1, ax2) < min(bx1, bx2) - 1e-9
        or max(bx1, bx2) < min(ax1, ax2) - 1e-9
        or max(ay1, ay2) < min(by1, by2) - 1e-9
        or max(by1, by2) < min(ay1, ay2) - 1e-9
    ):
        return False
    o1 = _orient(ax1, ay1, ax2, ay2, bx1, by1)
    o2 = _orient(ax1, ay1, ax2, ay2, bx2, by2)
    o3 = _orient(bx1, by1, bx2, by2, ax1, ay1)
    o4 = _orient(bx1, by1, bx2, by2, ax2, ay2)
    if (o1 > 0 and o2 < 0 or o1 < 0 and o2 > 0) and (
        o3 > 0 and o4 < 0 or o3 < 0 and o4 > 0
    ):
        return True
    eps = 1e-9
    if abs(o1) <= eps and point_to_segment_distance(bx1, by1, ax1, ay1, ax2, ay2) <= eps:
        return True
    if abs(o2) <= eps and point_to_segment_distance(bx2, by2, ax1, ay1, ax2, ay2) <= eps:
        return True
    if abs(o3) <= eps and point_to_segment_distance(ax1, ay1, bx1, by1, bx2, by2) <= eps:
        return True
    if abs(o4) <= eps and point_to_segment_distance(ax2, ay2, bx1, by1, bx2, by2) <= eps:
        return True
    return False


def segment_distance(
    ax1: float,
    ay1: float,
    ax2: float,
    ay2: float,
    bx1: float,
    by1: float,
    bx2: float,
    by2: float,
) -> float:
    """Exact minimum Euclidean distance between two closed line segments."""
    if segments_intersect(ax1, ay1, ax2, ay2, bx1, by1, bx2, by2):
        return 0.0
    return min(
        point_to_segment_distance(ax1, ay1, bx1, by1, bx2, by2),
        point_to_segment_distance(ax2, ay2, bx1, by1, bx2, by2),
        point_to_segment_distance(bx1, by1, ax1, ay1, ax2, ay2),
        point_to_segment_distance(bx2, by2, ax1, ay1, ax2, ay2),
    )


def segment_to_oriented_box_distance(
    x1: float,
    y1: float,
    x2: float,
    y2: float,
    cx: float,
    cy: float,
    half_w: float,
    half_h: float,
    angle_deg: float,
    corner_radius: float = 0.0,
) -> float:
    """Exact Euclidean distance from segment (x1,y1)-(x2,y2) to an oriented (optionally rounded) box."""
    rad = math.radians(-angle_deg)
    ca, sa = math.cos(rad), math.sin(rad)
    dx1, dy1 = x1 - cx, y1 - cy
    dx2, dy2 = x2 - cx, y2 - cy
    lx1 = dx1 * ca - dy1 * sa
    ly1 = dx1 * sa + dy1 * ca
    lx2 = dx2 * ca - dy2 * sa
    ly2 = dx2 * sa + dy2 * ca

    cr = max(0.0, min(corner_radius, half_w, half_h))
    ihw = max(0.0, half_w - cr)
    ihh = max(0.0, half_h - cr)

    # Check if either endpoint lies inside the inner axis-aligned rectangle
    if (-ihw <= lx1 <= ihw and -ihh <= ly1 <= ihh) or (-ihw <= lx2 <= ihw and -ihh <= ly2 <= ihh):
        return 0.0

    # Degenerate to single point/segment when cr == min(half_w, half_h)
    if ihw <= 1e-9 and ihh <= 1e-9:
        return max(0.0, point_to_segment_distance(0.0, 0.0, lx1, ly1, lx2, ly2) - cr)
    if ihw <= 1e-9:
        return max(0.0, segment_distance(lx1, ly1, lx2, ly2, 0.0, -ihh, 0.0, ihh) - cr)
    if ihh <= 1e-9:
        return max(0.0, segment_distance(lx1, ly1, lx2, ly2, -ihw, 0.0, ihw, 0.0) - cr)

    # Exact distance to the 4 edges of [-ihw, ihw] x [-ihh, ihh]
    d_inner = min(
        segment_distance(lx1, ly1, lx2, ly2, -ihw, -ihh, ihw, -ihh),
        segment_distance(lx1, ly1, lx2, ly2, ihw, -ihh, ihw, ihh),
        segment_distance(lx1, ly1, lx2, ly2, ihw, ihh, -ihw, ihh),
        segment_distance(lx1, ly1, lx2, ly2, -ihw, ihh, -ihw, -ihh),
    )
    return max(0.0, d_inner - cr)


def segment_to_capsule_distance(
    x1: float,
    y1: float,
    x2: float,
    y2: float,
    cx: float,
    cy: float,
    half_w: float,
    half_h: float,
    angle_deg: float,
) -> float:
    """Exact Euclidean distance from segment (x1,y1)-(x2,y2) to an oriented oval/capsule pad."""
    r = min(half_w, half_h)
    span = abs(half_w - half_h)
    if span <= 1e-6:
        return max(0.0, point_to_segment_distance(cx, cy, x1, y1, x2, y2) - r)
    rad = math.radians(angle_deg)
    ca, sa = math.cos(rad), math.sin(rad)
    if half_w >= half_h:
        ux, uy = ca, sa
    else:
        ux, uy = -sa, ca
    ax, ay = cx - span * ux, cy - span * uy
    bx, by = cx + span * ux, cy + span * uy
    return max(0.0, segment_distance(x1, y1, x2, y2, ax, ay, bx, by) - r)


def point_in_polygon(
    px: float,
    py: float,
    polygon: list[tuple[float, float]] | tuple[tuple[float, float], ...],
) -> bool:
    """Ray-casting point-in-polygon test."""
    n = len(polygon)
    if n < 3:
        return False
    inside = False
    j = n - 1
    for i in range(n):
        xi, yi = polygon[i]
        xj, yj = polygon[j]
        if ((yi > py) != (yj > py)) and (
            px < (xj - xi) * (py - yi) / ((yj - yi) + 1e-18) + xi
        ):
            inside = not inside
        j = i
    return inside


def point_in_complex_polygon(
    px: float,
    py: float,
    rings: list[list[tuple[float, float]]] | tuple[tuple[tuple[float, float], ...], ...],
) -> bool:
    """Test whether (px, py) lies inside a TPcbComplexPolygon (outer ring minus inner cutouts)."""
    if not rings:
        return False
    if not point_in_polygon(px, py, rings[0]):
        return False
    for hole in rings[1:]:
        if len(hole) >= 3 and point_in_polygon(px, py, hole):
            return False
    return True


def point_in_polygon_evenodd(
    px: float,
    py: float,
    rings: list[list[tuple[float, float]]] | tuple[tuple[tuple[float, float], ...], ...],
) -> bool:
    """Even-odd rule point-in-multi-ring test (handles both disjoint islands and nested holes)."""
    inside = False
    for ring in rings:
        if len(ring) >= 3 and point_in_polygon(px, py, ring):
            inside = not inside
    return inside


def tessellate_arc(
    sx: float,
    sy: float,
    ex: float,
    ey: float,
    angle_deg: float,
    max_step_deg: float = 15.0,
) -> list[tuple[float, float]]:
    """Tessellate a JLCEDA Pro circular arc (start, end, signed CCW angle_deg) into polyline points."""
    dx = ex - sx
    dy = ey - sy
    chord = math.hypot(dx, dy)
    ang = float(angle_deg)
    if chord < 1e-9 or abs(ang) < 1e-6 or abs(ang) >= 360.0:
        return [(sx, sy), (ex, ey)]

    theta = math.radians(ang)
    half = 0.5 * theta
    sin_h = math.sin(half)
    if abs(sin_h) < 1e-9:
        return [(sx, sy), (ex, ey)]
    cot_h = math.cos(half) / sin_h

    mx = 0.5 * (sx + ex)
    my = 0.5 * (sy + ey)
    cx = mx - 0.5 * dy * cot_h
    cy = my + 0.5 * dx * cot_h
    radius = math.hypot(sx - cx, sy - cy)
    a0 = math.atan2(sy - cy, sx - cx)

    steps = max(4, int(math.ceil(abs(ang) / max(1.0, max_step_deg))))
    pts: list[tuple[float, float]] = [(sx, sy)]
    for k in range(1, steps):
        a = a0 + theta * (k / steps)
        pts.append((cx + radius * math.cos(a), cy + radius * math.sin(a)))
    pts.append((ex, ey))
    return pts


def _tessellate_rect(
    x: float,
    y: float,
    w: float,
    h: float,
    rot_deg: float = 0.0,
    corner_radius: float = 0.0,
) -> list[tuple[float, float]]:
    """Tessellate JLCEDA Pro `["R", x, y, w, h, rot, cornerRadius]`.

    Per official PCB_MathPolygon spec: (x, y) is the top-left corner in Y-up PCB coordinates,
    so the unrotated rectangle spans x in [x, x + w] and y in [y - h, y].
    """
    if abs(w) <= 1e-9 or abs(h) <= 1e-9:
        return []
    r = max(0.0, min(abs(corner_radius), abs(w) * 0.5, abs(h) * 0.5))
    x0, x1 = x, x + w
    y_top, y_bot = y, y - h

    if r <= 1e-6:
        raw = [(x0, y_top), (x1, y_top), (x1, y_bot), (x0, y_bot)]
    else:
        # Clockwise rounded rectangle in Y-up coords
        raw = []
        corners = [
            (x1 - r, y_top - r, 90.0, 0.0),      # top-right
            (x1 - r, y_bot + r, 0.0, -90.0),     # bottom-right
            (x0 + r, y_bot + r, -90.0, -180.0),  # bottom-left
            (x0 + r, y_top - r, 180.0, 90.0),    # top-left
        ]
        steps_per_corner = 4
        for ccx, ccy, a_start, a_end in corners:
            for k in range(steps_per_corner + 1):
                ang = math.radians(a_start + (a_end - a_start) * (k / steps_per_corner))
                raw.append((ccx + r * math.cos(ang), ccy + r * math.sin(ang)))

    if abs(rot_deg) > 1e-6:
        rcx = x + 0.5 * w
        rcy = y - 0.5 * h
        rad = math.radians(rot_deg)
        ca, sa = math.cos(rad), math.sin(rad)
        rotated: list[tuple[float, float]] = []
        for px, py in raw:
            dx, dy = px - rcx, py - rcy
            rotated.append((rcx + dx * ca - dy * sa, rcy + dx * sa + dy * ca))
        raw = rotated

    if raw:
        raw.append(raw[0])
    return raw


def _tessellate_circle(cx: float, cy: float, r: float, segments: int = 32) -> list[tuple[float, float]]:
    if r <= 1e-9:
        return []
    n = max(16, int(segments))
    pts = [
        (cx + r * math.cos(2.0 * math.pi * k / n), cy + r * math.sin(2.0 * math.pi * k / n))
        for k in range(n)
    ]
    pts.append(pts[0])
    return pts


def _is_num(val: object) -> bool:
    return isinstance(val, (int, float)) and not isinstance(val, bool)


def parse_poly_path_vertices(path: list[object], scale: float = 1.0) -> list[tuple[float, float]]:
    """Stateful parser for official JLCEDA Pro `TPcbSinglePolygon` arrays.

    Supports:
    - Standalone `["R", x, y, width, height, rot, cornerRadius]`
    - Standalone `["CIRCLE", cx, cy, radius]`
    - Command stream `[x0, y0, "L", x1, y1, ..., "ARC"|"CARC", angle, endX, endY, ..., "C", x2, y2, x3, y3, x4, y4]`
    """
    if not isinstance(path, list) or not path:
        return []

    first = path[0]
    if isinstance(first, str):
        cmd0 = first.upper()
        if cmd0 == "CIRCLE" and len(path) >= 4 and all(_is_num(path[k]) for k in (1, 2, 3)):
            return _tessellate_circle(
                float(path[1]) * scale,
                float(path[2]) * scale,
                abs(float(path[3])) * scale,
            )
        if cmd0 == "R" and len(path) >= 5 and all(_is_num(path[k]) for k in (1, 2, 3, 4)):
            rot = float(path[5]) if len(path) >= 6 and _is_num(path[5]) else 0.0
            cr = float(path[6]) * scale if len(path) >= 7 and _is_num(path[6]) else 0.0
            return _tessellate_rect(
                float(path[1]) * scale,
                float(path[2]) * scale,
                float(path[3]) * scale,
                float(path[4]) * scale,
                rot_deg=rot,
                corner_radius=cr,
            )

    vertices: list[tuple[float, float]] = []
    i = 0
    n = len(path)
    cmd = "L"

    # Optional initial start point (x0, y0) before first command token
    if n >= 2 and _is_num(path[0]) and _is_num(path[1]):
        vertices.append((float(path[0]) * scale, float(path[1]) * scale))
        i = 2

    while i < n:
        token = path[i]
        if isinstance(token, str):
            cmd = token.upper()
            i += 1
            continue

        if cmd == "L":
            if i + 1 < n and _is_num(path[i]) and _is_num(path[i + 1]):
                vertices.append((float(path[i]) * scale, float(path[i + 1]) * scale))
                i += 2
            else:
                i += 1
        elif cmd in ("ARC", "CARC"):
            if i + 2 < n and _is_num(path[i]) and _is_num(path[i + 1]) and _is_num(path[i + 2]):
                ang = float(path[i])
                ex = float(path[i + 1]) * scale
                ey = float(path[i + 2]) * scale
                if vertices:
                    sx, sy = vertices[-1]
                    arc_pts = tessellate_arc(sx, sy, ex, ey, ang)
                    vertices.extend(arc_pts[1:])
                else:
                    vertices.append((ex, ey))
                i += 3
            else:
                i += 1
        elif cmd == "C":
            # Cubic Bezier from current point (x1, y1) through control points (x2, y2), (x3, y3) to (x4, y4)
            if i + 5 < n and all(_is_num(path[i + k]) for k in range(6)):
                x2, y2 = float(path[i]) * scale, float(path[i + 1]) * scale
                x3, y3 = float(path[i + 2]) * scale, float(path[i + 3]) * scale
                x4, y4 = float(path[i + 4]) * scale, float(path[i + 5]) * scale
                if vertices:
                    x1, y1 = vertices[-1]
                    steps = 8
                    for k in range(1, steps + 1):
                        t = k / steps
                        u = 1.0 - t
                        bx = u**3 * x1 + 3 * u**2 * t * x2 + 3 * u * t**2 * x3 + t**3 * x4
                        by = u**3 * y1 + 3 * u**2 * t * y2 + 3 * u * t**2 * y3 + t**3 * y4
                        vertices.append((bx, by))
                else:
                    vertices.append((x4, y4))
                i += 6
            else:
                i += 1
        else:
            # Unknown command fallback: consume numeric pairs safely
            if i + 1 < n and _is_num(path[i]) and _is_num(path[i + 1]):
                vertices.append((float(path[i]) * scale, float(path[i + 1]) * scale))
                i += 2
            else:
                i += 1

    return vertices


def parse_complex_polygon_rings(path: Any, scale: float = 1.0) -> list[list[tuple[float, float]]]:
    """Parse either a single polygon path or a TPcbComplexPolygon (list of sub-paths)."""
    if not isinstance(path, list) or not path:
        return []
    if isinstance(path[0], list):
        rings = [parse_poly_path_vertices(sub, scale=scale) for sub in path if isinstance(sub, list)]
        return [r for r in rings if len(r) >= 3]
    verts = parse_poly_path_vertices(path, scale=scale)
    return [verts] if len(verts) >= 3 else []


def parse_parallel_polygon_rings(path: Any, scale: float = 1.0) -> list[list[tuple[float, float]]]:
    """Parse parallel independent polygon rings (used by FILL, LAYER_FILL, and TPourFill)."""
    return parse_complex_polygon_rings(path, scale=scale)


def _extract_pad_shape(pad_body: dict[str, Any], total_angle_deg: float = 0.0) -> tuple[str, float, float, float, float, float]:
    """Return `(shape, radius, half_w, half_h, angle_deg, corner_radius)` for a TPcbPad."""
    dp = pad_body.get("defaultPad")
    if isinstance(dp, dict):
        ptype = str(dp.get("padType") or "").upper()
        w = dp.get("width")
        h = dp.get("height")
        if isinstance(w, (int, float)) and isinstance(h, (int, float)) and float(w) > 0 and float(h) > 0:
            hw = 0.5 * float(w)
            hh = 0.5 * float(h)
            if ptype == "ELLIPSE":
                if abs(hw - hh) <= 1e-3:
                    return ("circle", hw, hw, hh, total_angle_deg, 0.0)
                return ("oval", max(hw, hh), hw, hh, total_angle_deg, 0.0)
            if ptype == "OVAL":
                return ("oval", max(hw, hh), hw, hh, total_angle_deg, 0.0)
            if ptype == "RECT":
                cr = float(dp.get("radius") or 0.0)
                return ("rect", math.hypot(hw, hh), hw, hh, total_angle_deg, cr)
            return ("rect", math.hypot(hw, hh), hw, hh, total_angle_deg, 0.0)
        if ptype == "POLYGON" and isinstance(dp.get("path"), list):
            verts = parse_poly_path_vertices(dp["path"])
            if verts:
                r = max(math.hypot(vx, vy) for vx, vy in verts)
                return ("circle", max(1.0, r), r, r, total_angle_deg, 0.0)
    hole = pad_body.get("hole")
    if isinstance(hole, dict):
        hd = hole.get("diameter", hole.get("width"))
        if isinstance(hd, (int, float)) and float(hd) > 0:
            r = float(hd) * 0.6
            return ("circle", r, r, r, total_angle_deg, 0.0)
    return ("circle", 15.0, 15.0, 15.0, total_angle_deg, 0.0)


def _extract_pad_radius(pad_body: dict[str, Any]) -> float:
    """Compute bounding radius (mil) from a TPcbPad's defaultPad / hole fields."""
    _, radius, _, _, _, _ = _extract_pad_shape(pad_body)
    return radius


def extract_component_pads(doc: EpcbDocument) -> list[dict[str, Any]]:
    """Transform embedded FOOTPRINT PADs into board coordinates via COMPONENT + ATTR + PAD_NET.

    Verified against live JLCEDA Pro v4.1.140:
    - Bottom-mounted components (`layerId == 2`) mirror local Y (`ly = -ly`) before CCW rotation by `angle`.
    - Pad layers flip `1 <-> 2` on bottom-mounted components (unless overridden by `layerIdReplacements`),
      while multi-layer (`12`) through-hole pads map to `board_layer = 0` (all layers).
    """
    footprints: dict[str, list[dict[str, Any]]] = {}
    for sec in doc.sections:
        if sec.doc_type.upper() == "FOOTPRINT":
            pads = []
            for r in sec.records:
                if r.type.upper() == "PAD":
                    pads.append({"local_id": r.id, "body": r.body})
            if pads:
                footprints[sec.uuid] = pads

    if not footprints:
        return []

    comp_fp: dict[str, str] = {}
    for r in doc.iter_pcb_records("ATTR"):
        if r.body.get("key") == "Footprint" and r.body.get("parentId") and r.body.get("value"):
            comp_fp[str(r.body["parentId"])] = str(r.body["value"])

    # Map (comp_id, local_pad_id) -> net_name AND (comp_id, pad_num) -> net_name via PAD_NET
    pad_net_by_local: dict[tuple[str, str], str] = {}
    pad_net_by_num: dict[tuple[str, str], str] = {}
    for r in doc.iter_pcb_records("PAD_NET"):
        if r.id.startswith("["):
            try:
                arr = json.loads(r.id)
                if isinstance(arr, list) and len(arr) >= 4:
                    cid = str(arr[1])
                    pnum = str(arr[2])
                    lid = str(arr[3])
                    net = str(r.body.get("padNet") or "")
                    pad_net_by_local[(cid, lid)] = net
                    if pnum:
                        pad_net_by_num[(cid, pnum)] = net
            except json.JSONDecodeError:
                pass

    results: list[dict[str, Any]] = []
    for comp in doc.iter_pcb_records("COMPONENT"):
        fp_uuid = comp_fp.get(comp.id)
        if not fp_uuid or fp_uuid not in footprints:
            continue
        cx = float(comp.body.get("x", 0.0))
        cy = float(comp.body.get("y", 0.0))
        angle_deg = float(comp.body.get("angle", 0.0))
        comp_layer = int(comp.body.get("layerId", LAYER_TOP))
        repl = comp.body.get("layerIdReplacements")
        rad = math.radians(angle_deg)
        cos_a, sin_a = math.cos(rad), math.sin(rad)

        for pinfo in footprints[fp_uuid]:
            pb = pinfo["body"]
            lx = float(pb.get("centerX", 0.0))
            ly = float(pb.get("centerY", 0.0))
            if comp_layer == LAYER_BOTTOM:
                # Verified against live JLCEDA Pro v4.1.140: bottom-side mirror flips local Y
                ly = -ly
            bx = cx + lx * cos_a - ly * sin_a
            by = cy + lx * sin_a + ly * cos_a

            pad_layer_raw = int(pb.get("layerId", LAYER_TOP))
            if isinstance(repl, dict) and str(pad_layer_raw) in repl:
                mapped_layer = int(repl[str(pad_layer_raw)])
                board_layer = 0 if mapped_layer == LAYER_MULTI else mapped_layer
            elif isinstance(repl, dict) and pad_layer_raw in repl:
                mapped_layer = int(repl[pad_layer_raw])
                board_layer = 0 if mapped_layer == LAYER_MULTI else mapped_layer
            elif pad_layer_raw == LAYER_MULTI:
                board_layer = 0
            elif comp_layer == LAYER_BOTTOM:
                if pad_layer_raw == LAYER_TOP:
                    board_layer = LAYER_BOTTOM
                elif pad_layer_raw == LAYER_BOTTOM:
                    board_layer = LAYER_TOP
                else:
                    board_layer = pad_layer_raw
            else:
                board_layer = pad_layer_raw

            pad_local_angle = float(pb.get("padAngle", 0.0))
            total_angle = (angle_deg - pad_local_angle) if comp_layer == LAYER_BOTTOM else (angle_deg + pad_local_angle)

            pnum = str(pb.get("num") or "")
            net = pad_net_by_local.get(
                (comp.id, pinfo["local_id"]),
                pad_net_by_num.get((comp.id, pnum), str(pb.get("netName") or "")),
            )
            shape, radius, hw, hh, ang, cr = _extract_pad_shape(pb, total_angle_deg=total_angle)
            results.append(
                {
                    "record_id": f"{comp.id}:{pinfo['local_id']}",
                    "comp_id": comp.id,
                    "local_id": pinfo["local_id"],
                    "num": pnum,
                    "net_name": net,
                    "layer_id": board_layer,
                    "cx": bx,
                    "cy": by,
                    "radius": radius,
                    "shape": shape,
                    "half_w": hw,
                    "half_h": hh,
                    "angle_deg": ang,
                    "corner_radius": cr,
                }
            )
    return results


class SpatialObstacleIndex:
    """Uniform-grid spatial index for fast PCB clearance & collision queries."""

    def __init__(self, cell_size: float = 100.0) -> None:
        self.cell_size = cell_size
        self._seg_cells: dict[tuple[int, int, int], list[ObstacleSegment]] = defaultdict(list)
        self._cir_cells: dict[tuple[int, int, int], list[ObstacleCircle]] = defaultdict(list)
        self._poly_cells: dict[tuple[int, int, int], list[ObstaclePolygon]] = defaultdict(list)
        self.segments: list[ObstacleSegment] = []
        self.circles: list[ObstacleCircle] = []
        self.polygons: list[ObstaclePolygon] = []

    def _cell_range(self, box: BBox) -> tuple[int, int, int, int]:
        inv = 1.0 / self.cell_size
        return (
            math.floor(box.min_x * inv),
            math.floor(box.max_x * inv),
            math.floor(box.min_y * inv),
            math.floor(box.max_y * inv),
        )

    def add_segment(self, obs: ObstacleSegment) -> None:
        self.segments.append(obs)
        x0, x1, y0, y1 = self._cell_range(obs.bbox)
        for gx in range(x0, x1 + 1):
            for gy in range(y0, y1 + 1):
                self._seg_cells[(obs.layer_id, gx, gy)].append(obs)

    def add_circle(self, obs: ObstacleCircle) -> None:
        self.circles.append(obs)
        x0, x1, y0, y1 = self._cell_range(obs.bbox)
        for gx in range(x0, x1 + 1):
            for gy in range(y0, y1 + 1):
                self._cir_cells[(obs.layer_id, gx, gy)].append(obs)

    def add_polygon(self, obs: ObstaclePolygon) -> None:
        self.polygons.append(obs)
        x0, x1, y0, y1 = self._cell_range(obs.bbox)
        for gx in range(x0, x1 + 1):
            for gy in range(y0, y1 + 1):
                self._poly_cells[(obs.layer_id, gx, gy)].append(obs)

    def check_segment_clearance(
        self,
        x1: float,
        y1: float,
        x2: float,
        y2: float,
        layer_id: int,
        half_width: float,
        min_clearance: float,
        ignore_net: str | None = None,
        ignore_record_ids: set[str] | None = None,
        same_net_clearance: float | None = None,
    ) -> tuple[bool, str | None]:
        """Return (is_clear, blocking_obstacle_desc).

        When `same_net_clearance` is set, non-ignored trace segments belonging to `ignore_net`
        are STILL checked against `same_net_clearance`.
        """
        query_box = BBox(
            min(x1, x2), min(y1, y2), max(x1, x2), max(y1, y2)
        ).expanded(half_width + max(min_clearance, same_net_clearance or 0.0) + 50.0)
        gx0, gx1, gy0, gy1 = self._cell_range(query_box)
        ignored = ignore_record_ids or set()

        seen_seg: set[int] = set()
        for lid in (layer_id, 0):
            for gx in range(gx0, gx1 + 1):
                for gy in range(gy0, gy1 + 1):
                    for obs in self._seg_cells.get((lid, gx, gy), ()):
                        oid = id(obs)
                        if oid in seen_seg:
                            continue
                        seen_seg.add(oid)
                        if obs.record_id in ignored:
                            continue
                        is_same_net = bool(ignore_net and obs.net_name and obs.net_name == ignore_net)
                        if is_same_net:
                            if same_net_clearance is None:
                                continue
                            clr = same_net_clearance
                        else:
                            clr = min_clearance
                        dist = segment_distance(x1, y1, x2, y2, obs.x1, obs.y1, obs.x2, obs.y2)
                        req = half_width + obs.half_width + clr
                        if dist < req - 1e-6:
                            return (
                                False,
                                f"{obs.kind}:{obs.net_name or obs.record_id} (dist={dist:.2f} < req={req:.2f} mil)",
                            )

        seen_cir: set[int] = set()
        for lid in (layer_id, 0):
            for gx in range(gx0, gx1 + 1):
                for gy in range(gy0, gy1 + 1):
                    for obs in self._cir_cells.get((lid, gx, gy), ()):
                        oid = id(obs)
                        if oid in seen_cir:
                            continue
                        seen_cir.add(oid)
                        if obs.record_id in ignored:
                            continue
                        if ignore_net and obs.net_name and obs.net_name == ignore_net:
                            continue
                        if obs.shape == "rect" and obs.half_w > 0.0 and obs.half_h > 0.0:
                            surf_dist = segment_to_oriented_box_distance(
                                x1, y1, x2, y2,
                                obs.cx, obs.cy, obs.half_w, obs.half_h,
                                obs.angle_deg, obs.corner_radius,
                            )
                            req = half_width + min_clearance
                            if surf_dist < req - 1e-6:
                                return (
                                    False,
                                    f"{obs.kind}:{obs.net_name or obs.record_id} (dist={surf_dist:.2f} < req={req:.2f} mil)",
                                )
                        elif obs.shape == "oval" and obs.half_w > 0.0 and obs.half_h > 0.0:
                            surf_dist = segment_to_capsule_distance(
                                x1, y1, x2, y2,
                                obs.cx, obs.cy, obs.half_w, obs.half_h,
                                obs.angle_deg,
                            )
                            req = half_width + min_clearance
                            if surf_dist < req - 1e-6:
                                return (
                                    False,
                                    f"{obs.kind}:{obs.net_name or obs.record_id} (dist={surf_dist:.2f} < req={req:.2f} mil)",
                                )
                        else:
                            dist = point_to_segment_distance(obs.cx, obs.cy, x1, y1, x2, y2)
                            req = half_width + obs.radius + min_clearance
                            if dist < req - 1e-6:
                                return (
                                    False,
                                    f"{obs.kind}:{obs.net_name or obs.record_id} (dist={dist:.2f} < req={req:.2f} mil)",
                                )

        # Keepout / cutout polygon interior & boundary check
        seen_poly: set[int] = set()
        mx, my = 0.5 * (x1 + x2), 0.5 * (y1 + y2)
        for lid in (layer_id, 0):
            for gx in range(gx0, gx1 + 1):
                for gy in range(gy0, gy1 + 1):
                    for poly in self._poly_cells.get((lid, gx, gy), ()):
                        pid = id(poly)
                        if pid in seen_poly:
                            continue
                        seen_poly.add(pid)
                        if poly.record_id in ignored:
                            continue
                        if ignore_net and poly.net_name and poly.net_name == ignore_net:
                            continue
                        if not query_box.intersects(poly.bbox):
                            continue
                        if (
                            point_in_complex_polygon(x1, y1, poly.rings)
                            or point_in_complex_polygon(x2, y2, poly.rings)
                            or point_in_complex_polygon(mx, my, poly.rings)
                        ):
                            return False, f"{poly.kind}:{poly.record_id} (inside prohibit/cutout region)"
                        req = half_width + min_clearance
                        for ring in poly.rings:
                            rn = len(ring)
                            for k in range(rn):
                                rx1, ry1 = ring[k]
                                rx2, ry2 = ring[(k + 1) % rn]
                                dist = segment_distance(x1, y1, x2, y2, rx1, ry1, rx2, ry2)
                                if dist < req - 1e-6:
                                    return (
                                        False,
                                        f"{poly.kind}:{poly.record_id} (dist={dist:.2f} < req={req:.2f} mil)",
                                    )

        return True, None


def _extract_blind_via_layer_spans(doc: EpcbDocument) -> tuple[list[int], dict[str, tuple[int, int]]]:
    """Extract copper layer stackup order and blind/buried via rule layer spans from LAYER_PHYS & RULE."""
    copper_order: list[tuple[float, int]] = []
    for idx, rec in enumerate(doc.iter_pcb_records("LAYER_PHYS")):
        if rec.id.startswith("["):
            try:
                arr = json.loads(rec.id)
                if isinstance(arr, list) and len(arr) >= 2 and isinstance(arr[1], int):
                    lid = int(arr[1])
                    if lid in (1, 2) or (15 <= lid <= 46):
                        zi = rec.body.get("zIndex")
                        copper_order.append((float(zi) if isinstance(zi, (int, float)) else float(idx), lid))
            except json.JSONDecodeError:
                pass
    ordered_lids = [lid for _, lid in sorted(copper_order)]

    spans: dict[str, tuple[int, int]] = {}
    for rec in doc.iter_pcb_records("RULE"):
        if not rec.id.startswith("["):
            continue
        try:
            arr = json.loads(rec.id)
        except json.JSONDecodeError:
            continue
        if not (isinstance(arr, list) and len(arr) >= 3 and str(arr[1]).upper() == "BLIND"):
            continue
        ctx = rec.body.get("ruleContext") or {}
        blinds = (ctx.get("blinds") or {}).get("content") or []
        for item in blinds:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or arr[2] or "")
            sl = item.get("startLayer")
            el = item.get("endLayer")
            if name and isinstance(sl, int) and isinstance(el, int):
                spans[name] = (sl, el)
    return ordered_lids, spans


def _via_active_layers(
    via_body: dict[str, Any],
    ordered_copper: list[int],
    blind_spans: dict[str, tuple[int, int]],
) -> list[int]:
    """Return `[0]` for through-hole vias or explicit copper layer list for blind/buried vias."""
    vtype = str(via_body.get("viaType") or "NORMAL").upper()
    sl = via_body.get("startLayer")
    el = via_body.get("endLayer")
    if (sl is None or el is None) and vtype not in ("NORMAL", "THROUGH", ""):
        rname = str(via_body.get("ruleName") or "")
        if rname in blind_spans:
            sl, el = blind_spans[rname]
    if isinstance(sl, int) and isinstance(el, int):
        if ordered_copper and sl in ordered_copper and el in ordered_copper:
            i0, i1 = ordered_copper.index(sl), ordered_copper.index(el)
            lo, hi = min(i0, i1), max(i0, i1)
            return ordered_copper[lo : hi + 1]
        return sorted({sl, el})
    return [0]


def _add_component_footprint_pads(doc: EpcbDocument, idx: SpatialObstacleIndex) -> None:
    """Transform embedded FOOTPRINT PADs into board coordinates and index with exact pad shapes."""
    for p in extract_component_pads(doc):
        idx.add_circle(
            ObstacleCircle(
                kind="pad",
                record_id=p["record_id"],
                net_name=p["net_name"],
                layer_id=p["layer_id"],
                cx=p["cx"],
                cy=p["cy"],
                radius=p["radius"],
                shape=p["shape"],
                half_w=p["half_w"],
                half_h=p["half_h"],
                angle_deg=p["angle_deg"],
                corner_radius=p["corner_radius"],
            )
        )


def build_obstacle_index(doc: EpcbDocument, cell_size: float = 100.0) -> SpatialObstacleIndex:
    """Build a SpatialObstacleIndex from LINE, ARC, VIA, PAD, COMPONENT footprints, BOARD, POLY, FILL cutouts, and REGION keepouts."""
    idx = SpatialObstacleIndex(cell_size=cell_size)

    for rec in doc.iter_pcb_records("LINE"):
        body = rec.body
        idx.add_segment(
            ObstacleSegment(
                kind="trace",
                record_id=rec.id,
                net_name=str(body.get("netName") or ""),
                layer_id=int(body.get("layerId", LAYER_TOP)),
                x1=float(body["startX"]),
                y1=float(body["startY"]),
                x2=float(body["endX"]),
                y2=float(body["endY"]),
                half_width=float(body.get("width", 10.0)) * 0.5,
            )
        )

    for rec in doc.iter_pcb_records("ARC"):
        body = rec.body
        lid = int(body.get("layerId", LAYER_TOP))
        is_outline = lid == LAYER_OUTLINE
        pts = tessellate_arc(
            float(body["startX"]),
            float(body["startY"]),
            float(body["endX"]),
            float(body["endY"]),
            float(body.get("angle", 0.0)),
        )
        hw = float(body.get("width", 10.0)) * 0.5
        net = "" if is_outline else str(body.get("netName") or "")
        for i in range(len(pts) - 1):
            idx.add_segment(
                ObstacleSegment(
                    kind="outline" if is_outline else "trace",
                    record_id=f"{rec.id}#a{i}" if is_outline else rec.id,
                    net_name=net,
                    layer_id=0 if is_outline else lid,
                    x1=pts[i][0],
                    y1=pts[i][1],
                    x2=pts[i + 1][0],
                    y2=pts[i + 1][1],
                    half_width=hw,
                )
            )

    ordered_copper, blind_spans = _extract_blind_via_layer_spans(doc)
    for rec in doc.iter_pcb_records("VIA"):
        body = rec.body
        cx = body.get("centerX", body.get("x"))
        cy = body.get("centerY", body.get("y"))
        if cx is None or cy is None:
            continue
        diam = float(body.get("viaDiameter", body.get("diameter", body.get("outerDiameter", 24.0))))
        for vlid in _via_active_layers(body, ordered_copper, blind_spans):
            idx.add_circle(
                ObstacleCircle(
                    kind="via",
                    record_id=rec.id,
                    net_name=str(body.get("netName") or ""),
                    layer_id=vlid,
                    cx=float(cx),
                    cy=float(cy),
                    radius=diam * 0.5,
                )
            )

    for rec in doc.iter_pcb_records("PAD"):
        body = rec.body
        cx = body.get("centerX", body.get("x"))
        cy = body.get("centerY", body.get("y"))
        if cx is None or cy is None:
            continue
        lid = int(body.get("layerId", LAYER_MULTI))
        ang = float(body.get("padAngle", 0.0))
        shape, radius, hw, hh, ang_out, cr = _extract_pad_shape(body, total_angle_deg=ang)
        idx.add_circle(
            ObstacleCircle(
                kind="pad",
                record_id=rec.id,
                net_name=str(body.get("netName") or ""),
                layer_id=0 if lid == LAYER_MULTI else lid,
                cx=float(cx),
                cy=float(cy),
                radius=radius,
                shape=shape,
                half_w=hw,
                half_h=hh,
                angle_deg=ang_out,
                corner_radius=cr,
            )
        )

    _add_component_footprint_pads(doc, idx)

    # TPcbBoard singleton outline (uses first outer ring)
    for rec in doc.iter_pcb_records("BOARD"):
        rings = parse_complex_polygon_rings(rec.body.get("path"))
        if not rings:
            continue
        outer = rings[0]
        n = len(outer)
        for i in range(n):
            x1, y1 = outer[i]
            x2, y2 = outer[(i + 1) % n]
            if math.hypot(x2 - x1, y2 - y1) <= 1e-6:
                continue
            idx.add_segment(
                ObstacleSegment(
                    kind="outline",
                    record_id=f"{rec.id}#e{i}",
                    net_name="",
                    layer_id=0,
                    x1=x1,
                    y1=y1,
                    x2=x2,
                    y2=y2,
                    half_width=5.0,
                )
            )

    for rec in doc.iter_pcb_records("POLY"):
        body = rec.body
        if int(body.get("layerId", 0)) != LAYER_OUTLINE:
            continue
        verts = parse_poly_path_vertices(body.get("path", []))
        width = float(body.get("width", 10.0))
        for i in range(len(verts) - 1):
            x1, y1 = verts[i]
            x2, y2 = verts[i + 1]
            if math.hypot(x2 - x1, y2 - y1) <= 1e-6:
                continue
            idx.add_segment(
                ObstacleSegment(
                    kind="outline",
                    record_id=f"{rec.id}#e{i}",
                    net_name="",
                    layer_id=0,
                    x1=x1,
                    y1=y1,
                    x2=x2,
                    y2=y2,
                    half_width=width * 0.5,
                )
            )

    # TPcbFill with layerId == 12 (MULTI) represents board slot/cutout regions (parallel independent rings!)
    for rec in doc.iter_pcb_records("FILL"):
        body = rec.body
        if int(body.get("layerId", 0)) != LAYER_MULTI:
            continue
        rings = parse_parallel_polygon_rings(body.get("path"))
        for k, ring in enumerate(rings):
            box = BBox(
                min(p[0] for p in ring),
                min(p[1] for p in ring),
                max(p[0] for p in ring),
                max(p[1] for p in ring),
            )
            idx.add_polygon(
                ObstaclePolygon(
                    kind="cutout",
                    record_id=f"{rec.id}#s{k}",
                    layer_id=0,
                    rings=(tuple(ring),),
                    bbox=box,
                )
            )

    # TPcbRegion keepout / prohibit routing zones
    for rec in doc.iter_pcb_records("REGION"):
        body = rec.body
        if str(body.get("regionType", "")).upper() != "PROHIBIT":
            continue
        prohibits = {str(p).upper() for p in (body.get("prohibitType") or [])}
        if "TRACK" not in prohibits:
            continue
        rings = parse_complex_polygon_rings(body.get("path"))
        if not rings:
            continue
        all_pts = [pt for r in rings for pt in r]
        box = BBox(
            min(p[0] for p in all_pts),
            min(p[1] for p in all_pts),
            max(p[0] for p in all_pts),
            max(p[1] for p in all_pts),
        )
        lid = int(body.get("layerId", LAYER_MULTI))
        idx.add_polygon(
            ObstaclePolygon(
                kind="keepout",
                record_id=rec.id,
                layer_id=0 if lid == LAYER_MULTI else lid,
                rings=tuple(tuple(r) for r in rings),
                bbox=box,
            )
        )

    return idx
