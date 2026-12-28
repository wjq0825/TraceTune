"""High-speed PCB SI/geometry constraint checker (3W crosstalk, corners, layer hops)."""

from __future__ import annotations

import math
from collections import defaultdict
from dataclasses import dataclass
from typing import Any

from tracetune.analyzer import BoardAnalysisReport, TraceSegment
from tracetune.codec import EpcbDocument
from tracetune.geometry import parse_poly_path_vertices, point_in_polygon, segment_distance
from tracetune.topology import analyze_net_topologies


@dataclass
class ConstraintViolation:
    rule: str  # "3W_CROSSTALK" | "SHARP_CORNER" | "EXCESS_SKEW" | "DIFF_PAIR_SKEW"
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


def _parallel_overlap_length(a: TraceSegment, b: TraceSegment) -> float:
    """Compute parallel overlap length between two nearly-parallel segments."""
    ax, ay = a.end_x - a.start_x, a.end_y - a.start_y
    bx, by = b.end_x - b.start_x, b.end_y - b.start_y
    la = math.hypot(ax, ay)
    lb = math.hypot(bx, by)
    if la < 1e-6 or lb < 1e-6:
        return 0.0
    cos_theta = abs((ax * bx + ay * by) / (la * lb))
    if cos_theta < 0.985:  # > ~10 degrees apart -> not parallel
        return 0.0
    ux, uy = ax / la, ay / la
    # Project B onto A's axis
    p1 = (b.start_x - a.start_x) * ux + (b.start_y - a.start_y) * uy
    p2 = (b.end_x - a.start_x) * ux + (b.end_y - a.start_y) * uy
    lo = max(0.0, min(p1, p2))
    hi = min(la, max(p1, p2))
    return max(0.0, hi - lo)


def check_3w_crosstalk(
    doc: EpcbDocument,
    report: BoardAnalysisReport,
    min_parallel_mil: float = 50.0,
    w_factor: float = 3.0,
) -> list[ConstraintViolation]:
    """Detect parallel different-net traces violating the 3W center-to-center spacing rule."""
    by_layer: dict[int, list[TraceSegment]] = defaultdict(list)
    for rec in doc.iter_pcb_records("LINE"):
        net_name = str(rec.body.get("netName") or "")
        if not net_name:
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
    for layer_id, segs in sorted(by_layer.items()):
        n = len(segs)
        for i in range(n):
            a = segs[i]
            da = report.net_stats.get(a.net_name)
            for j in range(i + 1, n):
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
    """Detect 90-degree or acute corners on same-net same-layer trace junctions."""
    # Map (net, layer, quantized_point) -> list of outgoing unit vectors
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
        if len(vecs) != 2:
            continue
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
    return violations


def check_split_plane_crossings(
    doc: EpcbDocument,
    signal_layer_id: int = 1,
    ref_layer_id: int = 2,
    sample_step_mil: float = 10.0,
    min_gap_crossing_mil: float = 20.0,
) -> list[ConstraintViolation]:
    """Detect high-speed signal traces crossing a split/gap in an adjacent reference plane."""
    ref_polys: list[list[tuple[float, float]]] = []
    for rtype in ("POUR", "POLY"):
        for rec in doc.iter_pcb_records(rtype):
            if int(rec.body.get("layerId", 0)) != ref_layer_id:
                continue
            path = rec.body.get("path", [])
            if isinstance(path, list) and path and isinstance(path[0], list):
                # Complex polygon (TPcbPour): outer ring is first sub-array
                verts = parse_poly_path_vertices(path[0])
            else:
                verts = parse_poly_path_vertices(path)
            if len(verts) >= 3:
                ref_polys.append(verts)

    if not ref_polys:
        return []

    violations: list[ConstraintViolation] = []
    for rec in doc.iter_pcb_records("LINE"):
        if int(rec.body.get("layerId", 1)) != signal_layer_id:
            continue
        net_name = str(rec.body.get("netName") or "")
        if not net_name or net_name.upper() in ("GND", "AGND", "DGND", "PGND"):
            continue
        x1, y1 = float(rec.body["startX"]), float(rec.body["startY"])
        x2, y2 = float(rec.body["endX"]), float(rec.body["endY"])
        seg_len = math.hypot(x2 - x1, y2 - y1)
        if seg_len < min_gap_crossing_mil:
            continue

        steps = max(2, int(math.ceil(seg_len / sample_step_mil)))
        dt = seg_len / steps
        uncovered_run = 0.0
        max_uncovered = 0.0
        gap_mid: tuple[float, float] | None = None
        run_pts: list[tuple[float, float]] = []

        for k in range(steps + 1):
            t = k / steps
            px = x1 + t * (x2 - x1)
            py = y1 + t * (y2 - y1)
            covered = any(point_in_polygon(px, py, poly) for poly in ref_polys)
            if not covered:
                uncovered_run += dt
                run_pts.append((px, py))
                if uncovered_run > max_uncovered:
                    max_uncovered = uncovered_run
                    gap_mid = run_pts[len(run_pts) // 2]
            else:
                uncovered_run = 0.0
                run_pts.clear()

        if max_uncovered >= min_gap_crossing_mil and gap_mid is not None:
            violations.append(
                ConstraintViolation(
                    rule="SPLIT_PLANE_CROSSING",
                    severity="ERROR",
                    net_names=[net_name],
                    layer_id=signal_layer_id,
                    x=gap_mid[0],
                    y=gap_mid[1],
                    measured=max_uncovered,
                    limit=min_gap_crossing_mil,
                    unit="mil",
                    message=(
                        f"Net '{net_name}' on L{signal_layer_id} crosses a reference-plane split on "
                        f"L{ref_layer_id} for {max_uncovered:.1f} mil at ({gap_mid[0]:.1f}, {gap_mid[1]:.1f})"
                    ),
                )
            )
    return violations


def check_diff_pair_coupling(
    doc: EpcbDocument,
    report: BoardAnalysisReport,
    max_gap_w_factor: float = 3.5,
    min_coupled_ratio: float = 0.70,
) -> list[ConstraintViolation]:
    """Verify differential pair P/N coupled spacing and coupled-length ratio."""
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
        for sa in segs_a:
            max_gap = max_gap_w_factor * sa.width
            best_ov = 0.0
            for sb in segs_b:
                if sa.layer_id != sb.layer_id:
                    continue
                dist = segment_distance(
                    sa.start_x, sa.start_y, sa.end_x, sa.end_y,
                    sb.start_x, sb.start_y, sb.end_x, sb.end_y,
                )
                if dist <= max_gap:
                    best_ov = max(best_ov, _parallel_overlap_length(sa, sb))
            coupled_len += min(sa.length_mil, best_ov)

        ratio = coupled_len / total_a
        if ratio < min_coupled_ratio:
            violations.append(
                ConstraintViolation(
                    rule="DIFF_PAIR_UNCOUPLED",
                    severity="WARNING",
                    net_names=[n_a, n_b],
                    layer_id=segs_a[0].layer_id,
                    x=0.5 * (segs_a[0].start_x + segs_a[0].end_x),
                    y=0.5 * (segs_a[0].start_y + segs_a[0].end_y),
                    measured=ratio * 100.0,
                    limit=min_coupled_ratio * 100.0,
                    unit="%",
                    message=(
                        f"Differential pair '{dp.group_name}' coupled ratio {ratio * 100.0:.1f}% "
                        f"is below {min_coupled_ratio * 100.0:.0f}% (max center gap {max_gap_w_factor:.1f}W)"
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
        if net_name.upper() in ("GND", "AGND", "DGND", "PGND", "VCC", "3V3", "5V"):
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


def run_all_constraint_checks(
    doc: EpcbDocument,
    report: BoardAnalysisReport,
    max_group_skew_mil: float = 5.0,
    max_diff_skew_mil: float = 2.0,
) -> list[ConstraintViolation]:
    """Run skew, 3W crosstalk, sharp corner, split-plane, diff-pair coupling, and stub checks."""
    violations: list[ConstraintViolation] = []

    for grp in report.equal_length_groups:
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
