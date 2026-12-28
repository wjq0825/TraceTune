"""2D computational geometry primitives and spatial obstacle index for PCB routing."""

from __future__ import annotations

import math
from collections import defaultdict
from dataclasses import dataclass

from tracetune.codec import EpcbDocument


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
    """Linear obstacle (trace segment or board-outline edge) on a layer."""

    kind: str  # "trace" | "outline"
    record_id: str
    net_name: str
    layer_id: int  # 0 means all layers (e.g. board outline)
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
    """Circular obstacle (via or circular pad) spanning one or all layers."""

    kind: str  # "via" | "pad"
    record_id: str
    net_name: str
    layer_id: int  # 0 means through-hole (all layers)
    cx: float
    cy: float
    radius: float

    @property
    def bbox(self) -> BBox:
        return BBox(
            self.cx - self.radius,
            self.cy - self.radius,
            self.cx + self.radius,
            self.cy + self.radius,
        )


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


def point_in_polygon(px: float, py: float, polygon: list[tuple[float, float]]) -> bool:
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


def parse_poly_path_vertices(path: list[object]) -> list[tuple[float, float]]:
    """Extract (x, y) vertices from a JLCEDA POLY `path` array like [x0, y0, 'L', x1, y1, ...]."""
    vertices: list[tuple[float, float]] = []
    i = 0
    n = len(path)
    while i < n:
        token = path[i]
        if isinstance(token, str):
            i += 1
            continue
        if i + 1 < n and isinstance(path[i + 1], (int, float)):
            vertices.append((float(token), float(path[i + 1])))
            i += 2
        else:
            i += 1
    return vertices


class SpatialObstacleIndex:
    """Uniform-grid spatial index for fast PCB clearance & collision queries."""

    def __init__(self, cell_size: float = 100.0) -> None:
        self.cell_size = cell_size
        self._seg_cells: dict[tuple[int, int, int], list[ObstacleSegment]] = defaultdict(list)
        self._cir_cells: dict[tuple[int, int, int], list[ObstacleCircle]] = defaultdict(list)
        self.segments: list[ObstacleSegment] = []
        self.circles: list[ObstacleCircle] = []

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
    ) -> tuple[bool, str | None]:
        """Return (is_clear, blocking_obstacle_desc)."""
        query_box = BBox(
            min(x1, x2), min(y1, y2), max(x1, x2), max(y1, y2)
        ).expanded(half_width + min_clearance + 50.0)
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
                        if ignore_net and obs.net_name and obs.net_name == ignore_net:
                            continue
                        dist = segment_distance(x1, y1, x2, y2, obs.x1, obs.y1, obs.x2, obs.y2)
                        req = half_width + obs.half_width + min_clearance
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
                        dist = point_to_segment_distance(obs.cx, obs.cy, x1, y1, x2, y2)
                        req = half_width + obs.radius + min_clearance
                        if dist < req - 1e-6:
                            return (
                                False,
                                f"{obs.kind}:{obs.net_name or obs.record_id} (dist={dist:.2f} < req={req:.2f} mil)",
                            )

        return True, None


def build_obstacle_index(doc: EpcbDocument, cell_size: float = 100.0) -> SpatialObstacleIndex:
    """Build a SpatialObstacleIndex from LINE, VIA, and board-outline POLY records."""
    idx = SpatialObstacleIndex(cell_size=cell_size)

    for rec in doc.iter_pcb_records("LINE"):
        body = rec.body
        idx.add_segment(
            ObstacleSegment(
                kind="trace",
                record_id=rec.id,
                net_name=str(body.get("netName") or ""),
                layer_id=int(body.get("layerId", 1)),
                x1=float(body["startX"]),
                y1=float(body["startY"]),
                x2=float(body["endX"]),
                y2=float(body["endY"]),
                half_width=float(body.get("width", 10.0)) * 0.5,
            )
        )

    for rec in doc.iter_pcb_records("VIA"):
        body = rec.body
        cx = body.get("centerX", body.get("x"))
        cy = body.get("centerY", body.get("y"))
        if cx is None or cy is None:
            continue
        diam = float(body.get("viaDiameter", body.get("diameter", body.get("outerDiameter", 24.0))))
        idx.add_circle(
            ObstacleCircle(
                kind="via",
                record_id=rec.id,
                net_name=str(body.get("netName") or ""),
                layer_id=0,  # through-hole blocks all layers
                cx=float(cx),
                cy=float(cy),
                radius=diam * 0.5,
            )
        )

    for rec in doc.iter_pcb_records("POLY"):
        body = rec.body
        if int(body.get("layerId", 0)) != 11:  # 11 = BOARD_OUTLINE
            continue
        verts = parse_poly_path_vertices(body.get("path", []))
        width = float(body.get("width", 10.0))
        for i in range(len(verts) - 1):
            x1, y1 = verts[i]
            x2, y2 = verts[i + 1]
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

    return idx
