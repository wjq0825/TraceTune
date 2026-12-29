"""High-speed PCB SI/geometry constraint checker (3W crosstalk, corners, split planes, coupling, stubs)."""

from __future__ import annotations

import json
import math
from collections import defaultdict
from dataclasses import dataclass
from typing import Any

from tracetune.analyzer import BoardAnalysisReport, TraceSegment, extract_layer_velocities
from tracetune.codec import EpcbDocument
from tracetune.geometry import (
    LAYER_MULTI,
    LAYER_OUTLINE,
    extract_component_pads,
    parse_complex_polygon_rings,
    parse_parallel_polygon_rings,
    point_in_complex_polygon,
    point_in_polygon,
    point_in_polygon_evenodd,
    segment_distance,
)
from tracetune.topology import analyze_net_topologies

_POWER_GROUND_EXACT = frozenset(
    {
        "GND", "AGND", "DGND", "PGND", "SGND", "CGND", "VSS", "AVSS", "DVSS",
        "VCC", "VDD", "AVCC", "DVCC", "AVDD", "DVDD", "VBUS", "VBAT", "VIN", "VOUT",
        "3V3", "3.3V", "+3V3", "+3.3V", "5V", "+5V", "12V", "+12V", "1V8", "1.8V",
        "1V2", "1.2V", "2V5", "2.5V", "1V5", "1.5V", "0V9", "0.9V", "VREF", "VTT",
    }
)
_POWER_GROUND_PREFIXES = ("GND_", "AGND_", "DGND_", "PGND_", "VSS_", "VCC_", "VDD_", "PWR_", "+3V3", "+5V", "+12V", "+1V")


def is_power_or_ground_net(net_name: str) -> bool:
    """Return True if a net name represents a ground/power rail or guard net."""
    u = net_name.strip().upper()
    if not u:
        return True
    if u in _POWER_GROUND_EXACT:
        return True
    if any(u.startswith(p) for p in _POWER_GROUND_PREFIXES):
        return True
    if u.endswith("_GND") or u.endswith("_VCC") or u.endswith("_VDD"):
        return True
    return False


@dataclass
class ConstraintViolation:
    rule: str  # "3W_CROSSTALK" | "SHARP_CORNER" | "EXCESS_SKEW" | "DIFF_PAIR_SKEW" | ...
    severity: str  # "ERROR" | "WARNING"
    net_names: list[str]
    layer_id: int | None
    x: float | None
    y: float | None
    measured: float
    limit: float
    unit: str
    message: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule": self.rule,
            "severity": self.severity,
            "net_names": self.net_names,
            "layer_id": self.layer_id,
            "x": round(self.x, 3) if self.x is not None else None,
            "y": round(self.y, 3) if self.y is not None else None,
            "measured": round(self.measured, 3),
            "limit": round(self.limit, 3),
            "unit": self.unit,
            "message": self.message,
        }


def _parallel_overlap_interval(a: TraceSegment, b: TraceSegment) -> tuple[float, float] | None:
    """Return overlapping longitudinal interval [lo, hi] along segment A if nearly parallel, else None."""
    ax, ay = a.end_x - a.start_x, a.end_y - a.start_y
    bx, by = b.end_x - b.start_x, b.end_y - b.start_y
    la = math.hypot(ax, ay)
    lb = math.hypot(bx, by)
    if la < 1e-6 or lb < 1e-6:
        return None
    cos_theta = abs((ax * bx + ay * by) / (la * lb))
    if cos_theta < 0.985:  # > ~10 degrees apart -> not parallel
        return None
    ux, uy = ax / la, ay / la
    p1 = (b.start_x - a.start_x) * ux + (b.start_y - a.start_y) * uy
    p2 = (b.end_x - a.start_x) * ux + (b.end_y - a.start_y) * uy
    lo = max(0.0, min(p1, p2))
    hi = min(la, max(p1, p2))
    if hi <= lo:
        return None
    return (lo, hi)


def _parallel_overlap_length(a: TraceSegment, b: TraceSegment) -> float:
    """Compute parallel overlap length between two nearly-parallel segments."""
    iv = _parallel_overlap_interval(a, b)
    return 0.0 if iv is None else (iv[1] - iv[0])


def _merge_intervals(intervals: list[tuple[float, float]]) -> list[tuple[float, float]]:
    if not intervals:
        return []
    ordered = sorted(intervals, key=lambda x: x[0])
    merged: list[tuple[float, float]] = [ordered[0]]
    for lo, hi in ordered[1:]:
        prev_lo, prev_hi = merged[-1]
        if lo <= prev_hi + 1e-6:
            merged[-1] = (prev_lo, max(prev_hi, hi))
        else:
            merged.append((lo, hi))
    return merged


def check_3w_crosstalk(
    doc: EpcbDocument,
    report: BoardAnalysisReport,
    min_parallel_mil: float = 50.0,
    w_factor: float = 3.0,
    cell_size: float = 100.0,
) -> list[ConstraintViolation]:
    """Detect parallel different-net signal traces violating the 3W center-to-center spacing rule.

    Skips GND/power guard traces and uses uniform-grid spatial hashing for near-O(N) scaling.
    """
    by_layer: dict[int, list[TraceSegment]] = defaultdict(list)
    for rec in doc.iter_pcb_records("LINE"):
        net_name = str(rec.body.get("netName") or "")
        if not net_name or is_power_or_ground_net(net_name):
            continue
        seg = TraceSegment(
            record_id=rec.id,
            net_name=net_name,
            layer_id=int(rec.body.get("layerId", 1)),
            start_x=float(rec.body["startX"]),
            start_y=float(rec.body["startY"]),
            end_x=float(rec.body["endX"]),
            end_y=float(rec.body["endY"]),
            width=float(rec.body.get("width", 10.0)),
            locked=bool(rec.body.get("locked", False)),
        )
        by_layer[seg.layer_id].append(seg)

    violations: list[ConstraintViolation] = []
    inv_cell = 1.0 / max(10.0, cell_size)

    for layer_id, segs in sorted(by_layer.items()):
        # Spatial grid bucketing to avoid O(N^2) blowup on dense multi-thousand-segment boards
        grid: dict[tuple[int, int], list[int]] = defaultdict(list)
        max_w = max((s.width for s in segs), default=5.0)
        pad = w_factor * max_w + 5.0
        for idx, s in enumerate(segs):
            gx0 = math.floor((min(s.start_x, s.end_x) - pad) * inv_cell)
            gx1 = math.floor((max(s.start_x, s.end_x) + pad) * inv_cell)
            gy0 = math.floor((min(s.start_y, s.end_y) - pad) * inv_cell)
            gy1 = math.floor((max(s.start_y, s.end_y) + pad) * inv_cell)
            for gx in range(gx0, gx1 + 1):
                for gy in range(gy0, gy1 + 1):
                    grid[(gx, gy)].append(idx)

        seen_pairs: set[tuple[int, int]] = set()
        for bucket in grid.values():
            bn = len(bucket)
            if bn < 2:
                continue
            for bi in range(bn):
                i = bucket[bi]
                a = segs[i]
                da = report.net_stats.get(a.net_name)
                for bj in range(bi + 1, bn):
                    j = bucket[bj]
                    pair = (i, j) if i < j else (j, i)
                    if pair in seen_pairs:
                        continue
                    seen_pairs.add(pair)
                    b = segs[j]
                    if a.net_name == b.net_name:
                        continue
                    db = report.net_stats.get(b.net_name)
                    # Differential pair partners are intentionally tightly coupled.
                    if (
                        da
                        and db
                        and da.differential_name
                        and da.differential_name == db.differential_name
                    ):
                        continue
                    req_center = w_factor * max(a.width, b.width)
                    # Fast AABB reject before exact segment distance
                    if (
                        max(a.start_x, a.end_x) + req_center < min(b.start_x, b.end_x)
                        or max(b.start_x, b.end_x) + req_center < min(a.start_x, a.end_x)
                        or max(a.start_y, a.end_y) + req_center < min(b.start_y, b.end_y)
                        or max(b.start_y, b.end_y) + req_center < min(a.start_y, a.end_y)
                    ):
                        continue
                    dist = segment_distance(
                        a.start_x, a.start_y, a.end_x, a.end_y,
                        b.start_x, b.start_y, b.end_x, b.end_y,
                    )
                    if dist >= req_center:
                        continue
                    overlap = _parallel_overlap_length(a, b)
                    if overlap >= min_parallel_mil:
                        mx = 0.25 * (a.start_x + a.end_x + b.start_x + b.end_x)
                        my = 0.25 * (a.start_y + a.end_y + b.start_y + b.end_y)
                        violations.append(
                            ConstraintViolation(
                                rule="3W_CROSSTALK",
                                severity="WARNING",
                                net_names=sorted([a.net_name, b.net_name]),
                                layer_id=layer_id,
                                x=mx,
                                y=my,
                                measured=dist,
                                limit=req_center,
                                unit="mil",
                                message=(
                                    f"Parallel run {overlap:.1f} mil on L{layer_id} has center spacing "
                                    f"{dist:.2f} mil < {w_factor:.0f}W ({req_center:.2f} mil)"
                                ),
                            )
                        )
    return violations


def check_sharp_corners(
    doc: EpcbDocument, min_angle_deg: float = 100.0
) -> list[ConstraintViolation]:
    """Detect 90-degree or acute corners on same-net same-layer junctions (including acute T-junction acid traps)."""
    junctions: dict[tuple[str, int, int, int], list[tuple[float, float, float, float]]] = defaultdict(list)
    for rec in doc.iter_pcb_records("LINE"):
        net_name = str(rec.body.get("netName") or "")
        if not net_name:
            continue
        layer_id = int(rec.body.get("layerId", 1))
        x1, y1 = float(rec.body["startX"]), float(rec.body["startY"])
        x2, y2 = float(rec.body["endX"]), float(rec.body["endY"])
        length = math.hypot(x2 - x1, y2 - y1)
        if length < 1e-4:
            continue
        ux, uy = (x2 - x1) / length, (y2 - y1) / length
        k1 = (net_name, layer_id, round(x1 * 100), round(y1 * 100))
        k2 = (net_name, layer_id, round(x2 * 100), round(y2 * 100))
        junctions[k1].append((ux, uy, x1, y1))
        junctions[k2].append((-ux, -uy, x2, y2))

    violations: list[ConstraintViolation] = []
    for (net_name, layer_id, _, _), vecs in sorted(junctions.items()):
        if len(vecs) < 2:
            continue
        if len(vecs) == 2:
            (u1x, u1y, px, py), (u2x, u2y, _, _) = vecs
            dot = max(-1.0, min(1.0, u1x * u2x + u1y * u2y))
            angle = math.degrees(math.acos(dot))
            if angle < min_angle_deg:
                sev = "ERROR" if angle < 85.0 else "WARNING"
                violations.append(
                    ConstraintViolation(
                        rule="SHARP_CORNER",
                        severity=sev,
                        net_names=[net_name],
                        layer_id=layer_id,
                        x=px,
                        y=py,
                        measured=angle,
                        limit=min_angle_deg,
                        unit="deg",
                        message=f"Sharp trace corner ({angle:.1f} deg < {min_angle_deg:.0f} deg) on {net_name} L{layer_id}",
                    )
                )
        else:
            # T-junction or star junction: flag acute acid traps (< 85 deg) between any two outgoing branches
            min_ang = 180.0
            px, py = vecs[0][2], vecs[0][3]
            for i in range(len(vecs)):
                for j in range(i + 1, len(vecs)):
                    dot = max(-1.0, min(1.0, vecs[i][0] * vecs[j][0] + vecs[i][1] * vecs[j][1]))
                    ang = math.degrees(math.acos(dot))
                    if ang < min_ang:
                        min_ang = ang
            if min_ang < 85.0:
                violations.append(
                    ConstraintViolation(
                        rule="SHARP_CORNER",
                        severity="ERROR",
                        net_names=[net_name],
                        layer_id=layer_id,
                        x=px,
                        y=py,
                        measured=min_ang,
                        limit=85.0,
                        unit="deg",
                        message=f"Acute T-junction acid trap ({min_ang:.1f} deg < 85 deg) on {net_name} L{layer_id}",
                    )
                )
    return violations


@dataclass(frozen=True)
class ReferencePlaneRegion:
    """Normalized reference plane polygon region on a copper layer."""

    layer_id: int
    mode: str  # "complex" | "parallel" | "evenodd"
    rings: tuple[tuple[tuple[float, float], ...], ...]
    min_x: float
    min_y: float
    max_x: float
    max_y: float

    def contains(self, px: float, py: float) -> bool:
        if px < self.min_x or px > self.max_x or py < self.min_y or py > self.max_y:
            return False
        if self.mode == "parallel":
            return any(point_in_polygon(px, py, r) for r in self.rings)
        if self.mode == "evenodd":
            return point_in_polygon_evenodd(px, py, self.rings)
        return point_in_complex_polygon(px, py, self.rings)


def _ring_bbox(ring: list[tuple[float, float]]) -> tuple[float, float, float, float]:
    xs = [p[0] for p in ring]
    ys = [p[1] for p in ring]
    return (min(xs), min(ys), max(xs), max(ys))


def _make_plane_region(layer_id: int, mode: str, rings: list[list[tuple[float, float]]]) -> ReferencePlaneRegion | None:
    valid = [r for r in rings if len(r) >= 3]
    if not valid:
        return None
    all_pts = [p for r in valid for p in r]
    return ReferencePlaneRegion(
        layer_id=layer_id,
        mode=mode,
        rings=tuple(tuple(r) for r in valid),
        min_x=min(p[0] for p in all_pts),
        min_y=min(p[1] for p in all_pts),
        max_x=max(p[0] for p in all_pts),
        max_y=max(p[1] for p in all_pts),
    )


def _is_antipad_hole(
    hole_ring: list[tuple[float, float]],
    drill_sites: list[tuple[float, float, float]],
) -> bool:
    """Return True if a POURED inner hole is a normal circular/rounded antipad around a VIA or through-hole PAD."""
    if not drill_sites or len(hole_ring) < 3:
        return False
    x0, y0, x1, y1 = _ring_bbox(hole_ring)
    w, h = x1 - x0, y1 - y0
    if max(w, h) > 150.0:
        return False
    cx, cy = 0.5 * (x0 + x1), 0.5 * (y0 + y1)
    hole_r = 0.5 * max(w, h)
    for dx, dy, dr in drill_sites:
        if math.hypot(cx - dx, cy - dy) <= max(12.0, dr) and hole_r <= dr + 35.0:
            return True
    return False


def _is_closed_polygon(verts: list[tuple[float, float]]) -> bool:
    if len(verts) < 4:
        return False
    return math.hypot(verts[0][0] - verts[-1][0], verts[0][1] - verts[-1][1]) <= 1.0


def _copper_stackup_order(doc: EpcbDocument) -> list[int]:
    """Return copper layer IDs sorted by official LAYER_PHYS.zIndex."""
    rows: list[tuple[float, int]] = []
    for idx, rec in enumerate(doc.iter_pcb_records("LAYER_PHYS")):
        if not rec.id.startswith("["):
            continue
        try:
            arr = json.loads(rec.id)
        except json.JSONDecodeError:
            continue
        if isinstance(arr, list) and len(arr) >= 2 and isinstance(arr[1], int):
            lid = int(arr[1])
            if lid in (1, 2) or (15 <= lid <= 46):
                zi = rec.body.get("zIndex")
                rows.append((float(zi) if isinstance(zi, (int, float)) else float(idx), lid))
    return [lid for _, lid in sorted(rows)]


def extract_reference_planes(
    doc: EpcbDocument,
    signal_layer_id: int | None = None,
    ref_layer_id: int | None = None,
) -> tuple[dict[int, list[ReferencePlaneRegion]], list[tuple[int, int]], list[tuple[tuple[float, float], ...]]]:
    """Extract reference copper plane regions, adjacent (signal_layer, ref_layer) pairs, and board cutouts.

    Parses:
    - `POUR` (TPcbComplexPolygon outer + cutouts) and `POURED` (auto-detecting 10-mil vs 1-mil scale and filtering normal via/pad antipads)
    - `LAYER_FILL` (inner plane fills, parallel independent rings)
    - `FILL` (copper plane fills on non-12 layers; layerId == 12 slots collected as all-layer cutouts)
    - Closed GND/PWR `POLY` pours (ignoring open traces and outline layer 11)
    - Adjacency inferred from `LAYER_PHYS.zIndex` copper stackup order with standard fallback
    """
    planes_by_layer: dict[int, list[ReferencePlaneRegion]] = defaultdict(list)
    cutouts: list[tuple[tuple[float, float], ...]] = []

    # Collect VIA and through-hole PAD locations for POURED antipad filtering
    drill_sites: list[tuple[float, float, float]] = []
    for rec in doc.iter_pcb_records("VIA"):
        cx = rec.body.get("centerX", rec.body.get("x"))
        cy = rec.body.get("centerY", rec.body.get("y"))
        if cx is not None and cy is not None:
            diam = float(rec.body.get("viaDiameter", rec.body.get("diameter", 24.0)))
            drill_sites.append((float(cx), float(cy), diam * 0.5))
    for rec in doc.iter_pcb_records("PAD"):
        if int(rec.body.get("layerId", LAYER_MULTI)) != LAYER_MULTI:
            continue
        cx = rec.body.get("centerX", rec.body.get("x"))
        cy = rec.body.get("centerY", rec.body.get("y"))
        if cx is not None and cy is not None:
            dp = rec.body.get("defaultPad") or {}
            rad = 0.5 * max(float(dp.get("width", 40.0) or 40.0), float(dp.get("height", 40.0) or 40.0))
            drill_sites.append((float(cx), float(cy), rad))
    for p in extract_component_pads(doc):
        if p["layer_id"] == 0:
            drill_sites.append((p["cx"], p["cy"], max(p["half_w"], p["half_h"], p["radius"])))

    def _is_ref_plane_candidate(lid: int, net_name: str, is_plane_style: bool = False) -> bool:
        if lid == LAYER_OUTLINE or lid == LAYER_MULTI:
            return False
        if ref_layer_id is not None:
            return lid == ref_layer_id
        if is_plane_style:
            return True
        if is_power_or_ground_net(net_name):
            return True
        return lid in (15, 16, 17, 18) and bool(net_name)

    # Index parent POURs so POURED records know their layerId, netName, and coordinate scale
    pour_meta: dict[str, tuple[int, str, list[list[tuple[float, float]]], float]] = {}
    for rec in doc.iter_pcb_records("POUR"):
        lid = int(rec.body.get("layerId", 0))
        net = str(rec.body.get("netName") or "")
        if not _is_ref_plane_candidate(lid, net):
            continue
        rings = parse_complex_polygon_rings(rec.body.get("path"))
        if not rings:
            continue
        x0, y0, x1, y1 = _ring_bbox(rings[0])
        span = max(x1 - x0, y1 - y0)
        pour_meta[rec.id] = (lid, net, rings, span)

    # Parse POURED records (actual carved copper belonging to parent POUR)
    poured_parent_ids: set[str] = set()
    for rec in doc.iter_pcb_records("POURED"):
        parent_id = ""
        if rec.id.startswith("["):
            try:
                arr = json.loads(rec.id)
                if isinstance(arr, list) and len(arr) >= 2:
                    parent_id = str(arr[1])
            except json.JSONDecodeError:
                pass
        if parent_id not in pour_meta:
            continue
        lid, _net, _pour_rings, pour_span = pour_meta[parent_id]
        fills = rec.body.get("pourFill") or []
        added_any = False
        for item in fills:
            if not isinstance(item, dict) or not item.get("fill", True):
                continue
            raw_rings = parse_complex_polygon_rings(item.get("path"), scale=1.0)
            if not raw_rings:
                continue
            # Auto-detect real JLCEDA Pro 10-mil POURED pixel scale vs 1-mil POUR scale
            rx0, ry0, rx1, ry1 = _ring_bbox(raw_rings[0])
            rspan = max(rx1 - rx0, ry1 - ry0)
            scale = 10.0 if (pour_span > 1.0 and rspan > 1e-6 and 8.0 <= (pour_span / rspan) <= 12.5) else 1.0
            scaled_rings = parse_complex_polygon_rings(item.get("path"), scale=scale) if scale != 1.0 else raw_rings
            if not scaled_rings:
                continue
            # Keep outer ring + genuine cutout voids, filtering normal via/through-hole antipads
            filtered_rings = [scaled_rings[0]]
            for hole in scaled_rings[1:]:
                if not _is_antipad_hole(hole, drill_sites):
                    filtered_rings.append(hole)
            reg = _make_plane_region(lid, "evenodd", filtered_rings)
            if reg is not None:
                planes_by_layer[lid].append(reg)
                added_any = True
        if added_any:
            poured_parent_ids.add(parent_id)

    # Add POUR records that did not have a POURED override
    for pid, (lid, _net, rings, _span) in pour_meta.items():
        if pid in poured_parent_ids:
            continue
        reg = _make_plane_region(lid, "complex", rings)
        if reg is not None:
            planes_by_layer[lid].append(reg)

    # Parse LAYER_FILL records (inner plane splits / negative-plane copper fills)
    for rec in doc.iter_pcb_records("LAYER_FILL"):
        lid_from_id: int | None = None
        if rec.id.startswith("["):
            try:
                arr = json.loads(rec.id)
                if isinstance(arr, list) and len(arr) >= 2 and isinstance(arr[1], int):
                    lid_from_id = int(arr[1])
            except json.JSONDecodeError:
                pass
        for item in rec.body.get("fill") or []:
            if not isinstance(item, dict):
                continue
            lid = int(item.get("layerId", lid_from_id or 0))
            net = str(item.get("netName") or "")
            if not _is_ref_plane_candidate(lid, net, is_plane_style=True):
                continue
            rings = parse_parallel_polygon_rings(item.get("path"))
            reg = _make_plane_region(lid, "parallel", rings)
            if reg is not None:
                planes_by_layer[lid].append(reg)

    # Parse FILL records (layerId == 12 -> all-layer cutout slot; otherwise parallel copper plane fill)
    for rec in doc.iter_pcb_records("FILL"):
        lid = int(rec.body.get("layerId", 0))
        rings = parse_parallel_polygon_rings(rec.body.get("path"))
        if not rings:
            continue
        if lid == LAYER_MULTI:
            for r in rings:
                cutouts.append(tuple(r))
            continue
        net = str(rec.body.get("netName") or "")
        is_plane = str(rec.body.get("fillStyle") or "").upper() == "PLANE"
        if not _is_ref_plane_candidate(lid, net, is_plane_style=is_plane):
            continue
        reg = _make_plane_region(lid, "parallel", rings)
        if reg is not None:
            planes_by_layer[lid].append(reg)

    # Parse closed GND/PWR POLY pours (e.g. Case 2 2-layer GND split plane; ignore open lines!)
    for rec in doc.iter_pcb_records("POLY"):
        lid = int(rec.body.get("layerId", 0))
        net = str(rec.body.get("netName") or "")
        if lid == LAYER_OUTLINE or lid == LAYER_MULTI:
            continue
        if ref_layer_id is not None and lid != ref_layer_id:
            continue
        if ref_layer_id is None and not is_power_or_ground_net(net):
            continue
        rings = parse_complex_polygon_rings(rec.body.get("path"))
        if not rings or not _is_closed_polygon(rings[0]):
            continue
        reg = _make_plane_region(lid, "complex", rings)
        if reg is not None:
            planes_by_layer[lid].append(reg)

    # Infer (signal_layer, ref_layer) pairs using LAYER_PHYS.zIndex copper adjacency + standard fallback
    layer_pairs: list[tuple[int, int]] = []
    if signal_layer_id is not None and ref_layer_id is not None:
        if ref_layer_id in planes_by_layer:
            layer_pairs.append((signal_layer_id, ref_layer_id))
    elif planes_by_layer:
        copper_order = _copper_stackup_order(doc)
        seen_sig: set[int] = set()
        if len(copper_order) >= 2:
            for idx, lid in enumerate(copper_order):
                if lid in planes_by_layer and lid not in (1, 2):
                    # Pure plane inner layer might still carry no signal traces; neighbors reference it
                    pass
                adj_refs: list[int] = []
                for d in (-1, 1):
                    npos = idx + d
                    if 0 <= npos < len(copper_order) and copper_order[npos] in planes_by_layer:
                        adj_refs.append(copper_order[npos])
                if adj_refs:
                    for r_lid in adj_refs:
                        if r_lid != lid and (lid, r_lid) not in layer_pairs:
                            layer_pairs.append((lid, r_lid))
                    seen_sig.add(lid)

        # Standard fallback for layers present in document but omitted from LAYER_PHYS
        if 1 not in seen_sig:
            if 15 in planes_by_layer:
                layer_pairs.append((1, 15))
            elif 2 in planes_by_layer:
                layer_pairs.append((1, 2))
        if 2 not in seen_sig:
            if 16 in planes_by_layer:
                layer_pairs.append((2, 16))
            elif 15 in planes_by_layer and (1, 15) in layer_pairs and 2 not in planes_by_layer:
                pass
        if 16 not in seen_sig and 15 in planes_by_layer and 16 not in planes_by_layer:
            layer_pairs.append((16, 15))

    return dict(planes_by_layer), layer_pairs, cutouts


def point_is_covered_by_ref_plane(
    px: float,
    py: float,
    ref_polys: list[ReferencePlaneRegion],
    cutouts: list[tuple[tuple[float, float], ...]] | None = None,
) -> bool:
    """Return True if (px, py) lies over solid reference plane copper and outside all-layer cutouts."""
    if cutouts:
        for slot in cutouts:
            if len(slot) >= 3 and point_in_polygon(px, py, slot):
                return False
    return any(reg.contains(px, py) for reg in ref_polys)


def measure_segment_uncovered_run(
    x1: float,
    y1: float,
    x2: float,
    y2: float,
    ref_polys: list[ReferencePlaneRegion],
    cutouts: list[tuple[tuple[float, float], ...]] | None = None,
    sample_step_mil: float = 10.0,
) -> tuple[float, float, tuple[float, float] | None]:
    """Measure `(total_uncovered_mil, max_contiguous_uncovered_mil, worst_gap_midpoint)` using exact midpoint sampling."""
    seg_len = math.hypot(x2 - x1, y2 - y1)
    if seg_len <= 1e-6:
        return 0.0, 0.0, None
    steps = max(2, int(math.ceil(seg_len / max(1.0, sample_step_mil))))
    dt = seg_len / steps
    total_uncovered = 0.0
    uncovered_run = 0.0
    max_uncovered = 0.0
    gap_mid: tuple[float, float] | None = None
    run_pts: list[tuple[float, float]] = []

    for k in range(steps):
        t = (k + 0.5) / steps  # exact midpoint of interval k -> zero +dt overcount
        px = x1 + t * (x2 - x1)
        py = y1 + t * (y2 - y1)
        if not point_is_covered_by_ref_plane(px, py, ref_polys, cutouts):
            total_uncovered += dt
            uncovered_run += dt
            run_pts.append((px, py))
            if uncovered_run > max_uncovered:
                max_uncovered = uncovered_run
                gap_mid = run_pts[len(run_pts) // 2]
        else:
            uncovered_run = 0.0
            run_pts.clear()

    return total_uncovered, max_uncovered, gap_mid


def check_split_plane_crossings(
    doc: EpcbDocument,
    signal_layer_id: int | None = None,
    ref_layer_id: int | None = None,
    sample_step_mil: float = 10.0,
    min_gap_crossing_mil: float = 20.0,
) -> list[ConstraintViolation]:
    """Detect high-speed signal traces crossing a split/gap or cutout void in an adjacent reference plane.

    Supports `POUR`, `POURED` (with automatic 10-mil scaling & antipad filtering), `LAYER_FILL`, `FILL`,
    closed GND/PWR `POLY`, and `LAYER_PHYS.zIndex` physical adjacency.
    """
    planes_by_layer, layer_pairs, cutouts = extract_reference_planes(
        doc, signal_layer_id=signal_layer_id, ref_layer_id=ref_layer_id
    )
    if not planes_by_layer or not layer_pairs:
        return []

    violations: list[ConstraintViolation] = []
    for sig_lid, r_lid in layer_pairs:
        ref_polys = planes_by_layer.get(r_lid, [])
        if not ref_polys:
            continue
        for rec in doc.iter_pcb_records("LINE"):
            if int(rec.body.get("layerId", 1)) != sig_lid:
                continue
            net_name = str(rec.body.get("netName") or "")
            if not net_name or is_power_or_ground_net(net_name):
                continue
            x1, y1 = float(rec.body["startX"]), float(rec.body["startY"])
            x2, y2 = float(rec.body["endX"]), float(rec.body["endY"])
            seg_len = math.hypot(x2 - x1, y2 - y1)
            if seg_len < min_gap_crossing_mil:
                continue

            _, max_uncovered, gap_mid = measure_segment_uncovered_run(
                x1, y1, x2, y2, ref_polys, cutouts=cutouts, sample_step_mil=sample_step_mil
            )
            if max_uncovered >= min_gap_crossing_mil and gap_mid is not None:
                violations.append(
                    ConstraintViolation(
                        rule="SPLIT_PLANE_CROSSING",
                        severity="ERROR",
                        net_names=[net_name],
                        layer_id=sig_lid,
                        x=gap_mid[0],
                        y=gap_mid[1],
                        measured=max_uncovered,
                        limit=min_gap_crossing_mil,
                        unit="mil",
                        message=(
                            f"Net '{net_name}' on L{sig_lid} crosses a reference-plane split/void on "
                            f"L{r_lid} for {max_uncovered:.1f} mil at ({gap_mid[0]:.1f}, {gap_mid[1]:.1f})"
                        ),
                    )
                )
    return violations


def check_diff_pair_coupling(
    doc: EpcbDocument,
    report: BoardAnalysisReport,
    max_gap_w_factor: float = 3.5,
    min_coupled_ratio: float = 0.70,
    max_uncoupled_length_mil: float = 150.0,
) -> list[ConstraintViolation]:
    """Verify differential pair P/N coupled-length ratio (using interval union) and max localized uncoupled length."""
    segs_by_net: dict[str, list[TraceSegment]] = defaultdict(list)
    for rec in doc.iter_pcb_records("LINE"):
        net_name = str(rec.body.get("netName") or "")
        if not net_name:
            continue
        segs_by_net[net_name].append(
            TraceSegment(
                record_id=rec.id,
                net_name=net_name,
                layer_id=int(rec.body.get("layerId", 1)),
                start_x=float(rec.body["startX"]),
                start_y=float(rec.body["startY"]),
                end_x=float(rec.body["endX"]),
                end_y=float(rec.body["endY"]),
                width=float(rec.body.get("width", 5.0)),
                locked=bool(rec.body.get("locked", False)),
            )
        )

    violations: list[ConstraintViolation] = []
    for dp in report.differential_pairs:
        if len(dp.members) != 2:
            continue
        n_a, n_b = dp.members[0].net_name, dp.members[1].net_name
        segs_a = segs_by_net.get(n_a, [])
        segs_b = segs_by_net.get(n_b, [])
        if not segs_a or not segs_b:
            continue

        total_a = sum(s.length_mil for s in segs_a)
        if total_a <= 1e-6:
            continue

        coupled_len = 0.0
        max_uncoupled_run = 0.0
        worst_pt: tuple[float, float, int] = (
            0.5 * (segs_a[0].start_x + segs_a[0].end_x),
            0.5 * (segs_a[0].start_y + segs_a[0].end_y),
            segs_a[0].layer_id,
        )

        # Also check localized separation on both P and N (e.g. if B detours away from A)
        for primary, partner in ((segs_a, segs_b), (segs_b, segs_a)):
            prim_total = sum(s.length_mil for s in primary)
            prim_coupled = 0.0
            for sa in primary:
                max_gap = max_gap_w_factor * sa.width
                ivs: list[tuple[float, float]] = []
                for sb in partner:
                    if sa.layer_id != sb.layer_id:
                        continue
                    dist = segment_distance(
                        sa.start_x, sa.start_y, sa.end_x, sa.end_y,
                        sb.start_x, sb.start_y, sb.end_x, sb.end_y,
                    )
                    if dist <= max_gap:
                        iv = _parallel_overlap_interval(sa, sb)
                        if iv is not None:
                            ivs.append(iv)
                merged = _merge_intervals(ivs)
                seg_coupled = sum(hi - lo for lo, hi in merged)
                prim_coupled += min(sa.length_mil, seg_coupled)

                # Compute contiguous uncoupled gaps along this segment
                cursor = 0.0
                for lo, hi in merged:
                    gap = lo - cursor
                    if gap > max_uncoupled_run:
                        max_uncoupled_run = gap
                        t = (cursor + 0.5 * gap) / max(1e-6, sa.length_mil)
                        worst_pt = (
                            sa.start_x + t * (sa.end_x - sa.start_x),
                            sa.start_y + t * (sa.end_y - sa.start_y),
                            sa.layer_id,
                        )
                    cursor = hi
                tail_gap = sa.length_mil - cursor
                if tail_gap > max_uncoupled_run:
                    max_uncoupled_run = tail_gap
                    t = (cursor + 0.5 * tail_gap) / max(1e-6, sa.length_mil)
                    worst_pt = (
                        sa.start_x + t * (sa.end_x - sa.start_x),
                        sa.start_y + t * (sa.end_y - sa.start_y),
                        sa.layer_id,
                    )

            if primary is segs_a:
                coupled_len = prim_coupled
                ratio_a = prim_coupled / max(1e-6, prim_total)
            else:
                ratio_b = prim_coupled / max(1e-6, prim_total)

        ratio = min(ratio_a, ratio_b)
        if ratio < min_coupled_ratio:
            violations.append(
                ConstraintViolation(
                    rule="DIFF_PAIR_UNCOUPLED",
                    severity="WARNING",
                    net_names=[n_a, n_b],
                    layer_id=worst_pt[2],
                    x=worst_pt[0],
                    y=worst_pt[1],
                    measured=ratio * 100.0,
                    limit=min_coupled_ratio * 100.0,
                    unit="%",
                    message=(
                        f"Differential pair '{dp.group_name}' coupled ratio {ratio * 100.0:.1f}% "
                        f"is below {min_coupled_ratio * 100.0:.0f}% (max uncoupled run {max_uncoupled_run:.1f} mil, "
                        f"max center gap {max_gap_w_factor:.1f}W)"
                    ),
                )
            )
        elif max_uncoupled_run > max_uncoupled_length_mil:
            violations.append(
                ConstraintViolation(
                    rule="DIFF_PAIR_UNCOUPLED",
                    severity="WARNING",
                    net_names=[n_a, n_b],
                    layer_id=worst_pt[2],
                    x=worst_pt[0],
                    y=worst_pt[1],
                    measured=max_uncoupled_run,
                    limit=max_uncoupled_length_mil,
                    unit="mil",
                    message=(
                        f"Differential pair '{dp.group_name}' has a {max_uncoupled_run:.1f} mil localized "
                        f"uncoupled run (> {max_uncoupled_length_mil:.0f} mil limit; overall coupled {ratio * 100.0:.1f}%)"
                    ),
                )
            )
    return violations


def check_stub_reflections(
    doc: EpcbDocument,
    max_stub_mil: float = 50.0,
) -> list[ConstraintViolation]:
    """Flag T-branch or Fly-by stub branches exceeding reflection-risk threshold."""
    topos = analyze_net_topologies(doc)
    violations: list[ConstraintViolation] = []
    for net_name, info in sorted(topos.items()):
        if is_power_or_ground_net(net_name):
            continue
        for sx, sy, lid, stub_len in info.stub_locations:
            if stub_len > max_stub_mil:
                violations.append(
                    ConstraintViolation(
                        rule="STUB_LENGTH_EXCEEDED",
                        severity="WARNING",
                        net_names=[net_name],
                        layer_id=lid,
                        x=sx,
                        y=sy,
                        measured=stub_len,
                        limit=max_stub_mil,
                        unit="mil",
                        message=(
                            f"Net '{net_name}' ({info.topology}) has a {stub_len:.1f} mil stub "
                            f"on L{lid} (> {max_stub_mil:.0f} mil reflection limit)"
                        ),
                    )
                )
    return violations


def _group_has_heterogeneous_velocities(
    members: list[Any],
    layer_velocities: dict[int, float],
) -> bool:
    """Return True if members of a group route on layers with materially different ToF velocities (>2%)."""
    used_layers: set[int] = set()
    for m in members:
        for lid, length in m.layer_lengths_mil.items():
            if length > 1e-3:
                used_layers.add(lid)
    if len(used_layers) < 2:
        return False
    vels = [layer_velocities[lid] for lid in used_layers if lid in layer_velocities]
    if len(vels) < 2:
        return False
    return (max(vels) - min(vels)) / max(1e-6, min(vels)) > 0.02


def run_all_constraint_checks(
    doc: EpcbDocument,
    report: BoardAnalysisReport,
    max_group_skew_mil: float = 5.0,
    max_diff_skew_mil: float = 2.0,
    mode: str = "auto",  # "auto" | "length" | "delay"
    max_group_skew_ps: float = 1.0,
    max_diff_skew_ps: float = 0.5,
) -> list[ConstraintViolation]:
    """Run skew, 3W crosstalk, sharp corner, split-plane, diff-pair coupling, and stub checks.

    `mode`:
    - `"length"`: always evaluate equal-length groups and diff pairs in mil.
    - `"delay"`: always evaluate equal-length groups and diff pairs in ToF ps.
    - `"auto"` (default): evaluate heterogeneous-velocity multi-layer groups (e.g. mixed microstrip + stripline)
      in ToF ps so delay-matched multi-layer buses are judged by true flight time, and uniform-velocity groups in mil.
    """
    violations: list[ConstraintViolation] = []
    mode_norm = mode.lower().strip()
    layer_velocities = extract_layer_velocities(doc) if mode_norm == "auto" else {}

    for grp in report.equal_length_groups:
        if mode_norm == "delay":
            if grp.skew_ps > max_group_skew_ps:
                violations.append(
                    ConstraintViolation(
                        rule="EXCESS_SKEW",
                        severity="ERROR",
                        net_names=[m.net_name for m in grp.members],
                        layer_id=None,
                        x=None,
                        y=None,
                        measured=grp.skew_ps,
                        limit=max_group_skew_ps,
                        unit="ps",
                        message=(
                            f"Equal-length group '{grp.group_name}' delay skew {grp.skew_ps:.2f} ps "
                            f"({grp.skew_mil:.2f} mil) exceeds limit {max_group_skew_ps:.2f} ps"
                        ),
                    )
                )
        elif mode_norm == "auto" and _group_has_heterogeneous_velocities(grp.members, layer_velocities):
            # Multi-layer heterogeneous-velocity bus: delay match passes cleanly;
            # length-only match with high ToF skew emits advisory WARNING; both failing emits ERROR.
            if grp.skew_ps > max_group_skew_ps:
                sev = "WARNING" if grp.skew_mil <= max_group_skew_mil else "ERROR"
                violations.append(
                    ConstraintViolation(
                        rule="EXCESS_SKEW",
                        severity=sev,
                        net_names=[m.net_name for m in grp.members],
                        layer_id=None,
                        x=None,
                        y=None,
                        measured=grp.skew_ps,
                        limit=max_group_skew_ps,
                        unit="ps",
                        message=(
                            f"Equal-length group '{grp.group_name}' delay skew {grp.skew_ps:.2f} ps "
                            f"({grp.skew_mil:.2f} mil) exceeds limit {max_group_skew_ps:.2f} ps"
                        ),
                    )
                )
        else:
            if grp.skew_mil > max_group_skew_mil:
                violations.append(
                    ConstraintViolation(
                        rule="EXCESS_SKEW",
                        severity="ERROR",
                        net_names=[m.net_name for m in grp.members],
                        layer_id=None,
                        x=None,
                        y=None,
                        measured=grp.skew_mil,
                        limit=max_group_skew_mil,
                        unit="mil",
                        message=(
                            f"Equal-length group '{grp.group_name}' skew {grp.skew_mil:.2f} mil "
                            f"({grp.skew_ps:.2f} ps) exceeds limit {max_group_skew_mil:.2f} mil"
                        ),
                    )
                )

    for dp in report.differential_pairs:
        if mode_norm == "delay":
            if dp.skew_ps > max_diff_skew_ps:
                violations.append(
                    ConstraintViolation(
                        rule="DIFF_PAIR_SKEW",
                        severity="ERROR",
                        net_names=[m.net_name for m in dp.members],
                        layer_id=None,
                        x=None,
                        y=None,
                        measured=dp.skew_ps,
                        limit=max_diff_skew_ps,
                        unit="ps",
                        message=(
                            f"Differential pair '{dp.group_name}' intra-pair delay skew {dp.skew_ps:.2f} ps "
                            f"({dp.skew_mil:.2f} mil) exceeds limit {max_diff_skew_ps:.2f} ps"
                        ),
                    )
                )
        elif mode_norm == "auto" and _group_has_heterogeneous_velocities(dp.members, layer_velocities):
            if dp.skew_ps > max_diff_skew_ps:
                sev = "WARNING" if dp.skew_mil <= max_diff_skew_mil else "ERROR"
                violations.append(
                    ConstraintViolation(
                        rule="DIFF_PAIR_SKEW",
                        severity=sev,
                        net_names=[m.net_name for m in dp.members],
                        layer_id=None,
                        x=None,
                        y=None,
                        measured=dp.skew_ps,
                        limit=max_diff_skew_ps,
                        unit="ps",
                        message=(
                            f"Differential pair '{dp.group_name}' intra-pair delay skew {dp.skew_ps:.2f} ps "
                            f"({dp.skew_mil:.2f} mil) exceeds limit {max_diff_skew_ps:.2f} ps"
                        ),
                    )
                )
        else:
            if dp.skew_mil > max_diff_skew_mil:
                violations.append(
                    ConstraintViolation(
                        rule="DIFF_PAIR_SKEW",
                        severity="ERROR",
                        net_names=[m.net_name for m in dp.members],
                        layer_id=None,
                        x=None,
                        y=None,
                        measured=dp.skew_mil,
                        limit=max_diff_skew_mil,
                        unit="mil",
                        message=(
                            f"Differential pair '{dp.group_name}' intra-pair skew {dp.skew_mil:.2f} mil "
                            f"({dp.skew_ps:.2f} ps) exceeds limit {max_diff_skew_mil:.2f} mil"
                        ),
                    )
                )

    violations.extend(check_3w_crosstalk(doc, report))
    violations.extend(check_sharp_corners(doc))
    violations.extend(check_split_plane_crossings(doc))
    violations.extend(check_diff_pair_coupling(doc, report))
    violations.extend(check_stub_reflections(doc))
    return violations
