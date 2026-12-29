"""Deterministic obstacle-avoiding 45-degree meander & skew optimizer.

Key capabilities:
- SI-optimal compact lobe selection (searches minimum feasible lobes first to minimize discontinuities)
- Strict intra-lobe leg clearance (>= max(3W, W + min_clearance)) and endpoint-guarded same-net clearance
- Smooth small-deficit chamfer scaling with overshoot rejection and exact signed error reporting
- Multi-window additive meander packing across obstacle-split and void-split trace segments
- Reference-plane cutout/split void avoidance using LAYER_PHYS.zIndex stackup planes
- Parallelism-checked, orientation-invariant, overlap-restricted concentric coupled diff-pair meandering
- Integrated differential-pair-aware equal-length group tuning and batch `tune_all_groups`
- Both physical length (`mode="length"`) and stackup-calibrated ToF (`mode="delay"`) matching
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any

from tracetune.analyzer import (
    DEFAULT_MICROSTRIP_MIL_PER_PS,
    DEFAULT_STRIPLINE_MIL_PER_PS,
    analyze_board,
    extract_layer_velocities,
)
from tracetune.codec import EpcbDocument, EpcbRecord
from tracetune.constraints import (
    ReferencePlaneRegion,
    extract_reference_planes,
    measure_segment_uncovered_run,
    point_is_covered_by_ref_plane,
)
from tracetune.geometry import (
    SpatialObstacleIndex,
    build_obstacle_index,
    segment_distance,
    segments_intersect,
)

SQRT2 = math.sqrt(2.0)
TAN_22_5 = SQRT2 - 1.0  # tan(22.5 deg) = sqrt(2) - 1
_SMALL_AMP_GAIN = 2.0 - 1.8 * (2.0 - SQRT2)  # exact dL/dh when c = 0.45*h (~0.9455844)


@dataclass
class MeanderConfig:
    """Physical and geometric constraints for 45-degree meander generation."""

    mode: str = "length"  # "length" (mil) | "delay" (ps via LAYER_PHYS stackup velocity)
    target_group_skew_mil: float = 5.0
    target_diff_skew_mil: float = 2.0
    target_group_skew_ps: float = 1.0
    min_clearance_mil: float = 6.0
    min_self_gap_ratio: float = 3.0  # 3W spacing between adjacent meander legs
    max_amplitude_mil: float = 80.0
    end_margin_mil: float = 15.0  # Keep straight lead-in/out near pads/corners
    chamfer_ratio: float = 0.25


@dataclass
class NetTuningOutcome:
    net_name: str
    before_length_mil: float
    target_length_mil: float
    after_length_mil: float
    added_length_mil: float
    remaining_shortfall_mil: float
    segments_tuned: int
    status: str  # "MATCHED" | "PARTIAL_SPACE_LIMITED" | "LOCKED_OR_NO_RUN"
    diagnostics: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "net_name": self.net_name,
            "before_length_mil": round(self.before_length_mil, 3),
            "target_length_mil": round(self.target_length_mil, 3),
            "after_length_mil": round(self.after_length_mil, 3),
            "added_length_mil": round(self.added_length_mil, 3),
            "remaining_shortfall_mil": round(self.remaining_shortfall_mil, 3),
            "segments_tuned": self.segments_tuned,
            "status": self.status,
            "diagnostics": self.diagnostics,
        }


@dataclass
class TuningSummary:
    group_name: str
    target_length_mil: float
    before_skew_mil: float
    after_skew_mil: float
    outcomes: list[NetTuningOutcome]
    mode: str = "length"
    before_skew_ps: float = 0.0
    after_skew_ps: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "group_name": self.group_name,
            "mode": self.mode,
            "target_length_mil": round(self.target_length_mil, 3),
            "before_skew_mil": round(self.before_skew_mil, 3),
            "after_skew_mil": round(self.after_skew_mil, 3),
            "before_skew_ps": round(self.before_skew_ps, 3),
            "after_skew_ps": round(self.after_skew_ps, 3),
            "outcomes": [o.to_dict() for o in self.outcomes],
        }


@dataclass
class _RefPlaneContext:
    """Reference plane lookup per signal layer for void-avoiding meander placement."""

    by_sig_layer: dict[int, list[ReferencePlaneRegion]]
    cutouts: list[tuple[tuple[float, float], ...]]

    @classmethod
    def from_doc(cls, doc: EpcbDocument) -> _RefPlaneContext:
        planes_by_layer, layer_pairs, cutouts = extract_reference_planes(doc)
        by_sig: dict[int, list[ReferencePlaneRegion]] = {}
        for sig_lid, ref_lid in layer_pairs:
            regs = planes_by_layer.get(ref_lid, [])
            if regs:
                by_sig.setdefault(sig_lid, []).extend(regs)
        return cls(by_sig_layer=by_sig, cutouts=cutouts)

    def has_ref_plane(self, layer_id: int) -> bool:
        return bool(self.by_sig_layer.get(layer_id))

    def point_covered(self, px: float, py: float, layer_id: int) -> bool:
        regs = self.by_sig_layer.get(layer_id)
        if not regs:
            return True
        return point_is_covered_by_ref_plane(px, py, regs, self.cutouts)

    def polyline_uncovered_mil(self, pts: list[tuple[float, float]], layer_id: int) -> float:
        regs = self.by_sig_layer.get(layer_id)
        if not regs or len(pts) < 2:
            return 0.0
        total = 0.0
        for i in range(len(pts) - 1):
            unc, _, _ = measure_segment_uncovered_run(
                pts[i][0], pts[i][1], pts[i + 1][0], pts[i + 1][1],
                regs, cutouts=self.cutouts, sample_step_mil=10.0,
            )
            total += unc
        return total


def _dedup_points(pts: list[tuple[float, float]]) -> list[tuple[float, float]]:
    if not pts:
        return []
    cleaned: list[tuple[float, float]] = [pts[0]]
    for p in pts[1:]:
        if math.hypot(p[0] - cleaned[-1][0], p[1] - cleaned[-1][1]) > 1e-4:
            cleaned.append(p)
    return cleaned


def _lobe_local_points(
    s0: float,
    amplitude: float,
    lobe_span: float,
    chamfer: float,
    sgn: float,
) -> list[tuple[float, float]]:
    """Return local (s, n) points for one 45-degree chamfered meander lobe."""
    c = min(chamfer, amplitude * 0.45, lobe_span * 0.24)
    w_top = max(0.0, lobe_span - 4.0 * c)
    h = amplitude * sgn
    hc = c * sgn
    pts: list[tuple[float, float]] = [
        (s0, 0.0),
        (s0 + c, hc),
    ]
    if abs(amplitude - 2.0 * c) > 1e-4:
        pts.append((s0 + c, h - hc))
    pts.append((s0 + 2.0 * c, h))
    if w_top > 1e-4:
        pts.append((s0 + 2.0 * c + w_top, h))
    if abs(amplitude - 2.0 * c) > 1e-4:
        pts.append((s0 + 3.0 * c + w_top, h - hc))
    pts.append((s0 + 3.0 * c + w_top, hc))
    pts.append((s0 + 4.0 * c + w_top, 0.0))
    return pts


def _solve_lobe_amplitude(per_lobe: float, c_est: float, h_lo: float = 1.0) -> tuple[float, float]:
    """Solve exact (amplitude, chamfer) for one 45-deg lobe adding `per_lobe` mil.

    Smoothly scales chamfer `c = min(c_est, 0.45 * h)` down to `h_lo = 1.0` mil
    so small deficits match cleanly without overshooting.
    """
    h_knee = c_est / 0.45
    dl_knee = _SMALL_AMP_GAIN * h_knee
    if per_lobe <= dl_knee:
        h = max(h_lo, per_lobe / _SMALL_AMP_GAIN)
        c = min(c_est, 0.45 * h)
    else:
        h = max(h_lo, 0.5 * (per_lobe + 4.0 * (2.0 - SQRT2) * c_est))
        c = c_est
    return h, c


def _generate_45deg_meander_points(
    x1: float,
    y1: float,
    x2: float,
    y2: float,
    num_lobes: int,
    amplitude: float,
    lobe_span: float,
    gap_between_lobes: float,
    chamfer: float,
    side: float,
    alternate: bool = True,
    s_start_override: float | None = None,
) -> list[tuple[float, float]]:
    """Build exact 45-degree chamfered meander polyline from (x1, y1) to (x2, y2)."""
    dx, dy = x2 - x1, y2 - y1
    seg_len = math.hypot(dx, dy)
    tx, ty = dx / seg_len, dy / seg_len
    nx, ny = -ty, tx

    total_span = num_lobes * lobe_span + max(0, num_lobes - 1) * gap_between_lobes
    s_start = s_start_override if s_start_override is not None else 0.5 * (seg_len - total_span)

    def to_world(s: float, n: float) -> tuple[float, float]:
        return (round(x1 + s * tx + n * nx, 4), round(y1 + s * ty + n * ny, 4))

    pts: list[tuple[float, float]] = [(round(x1, 4), round(y1, 4))]
    cur_s = s_start
    for k in range(num_lobes):
        sgn = side * ((-1.0) ** k) if alternate else side
        for s_loc, n_loc in _lobe_local_points(cur_s, amplitude, lobe_span, chamfer, sgn):
            pts.append(to_world(s_loc, n_loc))
        cur_s += lobe_span + gap_between_lobes
    pts.append((round(x2, 4), round(y2, 4)))
    return _dedup_points(pts)


def _polyline_length(pts: list[tuple[float, float]]) -> float:
    return sum(
        math.hypot(pts[i + 1][0] - pts[i][0], pts[i + 1][1] - pts[i][1])
        for i in range(len(pts) - 1)
    )


def _check_polyline_self_clearance(
    pts: list[tuple[float, float]],
    min_center_dist: float,
) -> tuple[bool, str | None]:
    """Verify a candidate meander polyline has zero self-intersections and satisfies intra-lobe/inter-lobe clearance."""
    n_segs = len(pts) - 1
    if n_segs < 3:
        return True, None
    seg_lens = [
        math.hypot(pts[i + 1][0] - pts[i][0], pts[i + 1][1] - pts[i][1])
        for i in range(n_segs)
    ]
    prefix = [0.0]
    for sl in seg_lens:
        prefix.append(prefix[-1] + sl)

    for i in range(n_segs):
        ax1, ay1 = pts[i]
        ax2, ay2 = pts[i + 1]
        for j in range(i + 2, n_segs):
            bx1, by1 = pts[j]
            bx2, by2 = pts[j + 1]
            if segments_intersect(ax1, ay1, ax2, ay2, bx1, by1, bx2, by2):
                return False, f"self-intersection between segments {i} and {j}"
            # Arc-length separation along the polyline between end of seg i and start of seg j:
            # skip convex short-chamfer neighbors separated by < min_center_dist along the path.
            arc_sep = prefix[j] - prefix[i + 1]
            if arc_sep >= min_center_dist - 1e-6:
                d = segment_distance(ax1, ay1, ax2, ay2, bx1, by1, bx2, by2)
                if d < min_center_dist - 1e-4:
                    return False, f"self-clearance violation ({d:.2f} < {min_center_dist:.2f} mil)"
    return True, None


@dataclass(frozen=True)
class _IncidentSegment:
    record_id: str
    shared_x: float
    shared_y: float
    other_x: float
    other_y: float
    half_width: float
    at_start: bool  # True if connected to rec's start endpoint, False if connected to rec's end


def _incident_same_net_segments(
    doc: EpcbDocument,
    rec: EpcbRecord,
    chain_radius: float = 0.0,
) -> list[_IncidentSegment]:
    """Return same-net same-layer segments touching rec's start or end endpoint.

    When `chain_radius > 0`, also includes same-net segments reachable from rec's start/end
    within geodesic path length `< chain_radius` (e.g., the next segment past a short 45-deg
    chamfer at a mitered corner), tagged to that same endpoint so untouched lead-in/lead-out
    segments are not falsely blocked by their own 45-deg corner while all interior meander
    segments remain strictly clearance-checked.
    """
    net = str(rec.body.get("netName") or "")
    lid = int(rec.body.get("layerId", 1))
    x1, y1 = float(rec.body["startX"]), float(rec.body["startY"])
    x2, y2 = float(rec.body["endX"]), float(rec.body["endY"])

    same_layer: list[tuple[str, float, float, float, float, float]] = []
    for other in doc.iter_pcb_records("LINE"):
        if other.id == rec.id:
            continue
        if str(other.body.get("netName") or "") != net:
            continue
        if int(other.body.get("layerId", 1)) != lid:
            continue
        ox1, oy1 = float(other.body["startX"]), float(other.body["startY"])
        ox2, oy2 = float(other.body["endX"]), float(other.body["endY"])
        hw = float(other.body.get("width", 5.0)) * 0.5
        same_layer.append((other.id, ox1, oy1, ox2, oy2, hw))

    out: list[_IncidentSegment] = []
    seen: set[tuple[str, bool]] = set()
    # BFS from each endpoint (P0, P1) along same-net segments up to geodesic distance < chain_radius
    for at_start, ex, ey in ((True, x1, y1), (False, x2, y2)):
        frontier: list[tuple[float, float, float]] = [(ex, ey, 0.0)]
        visited_ids: set[str] = set()
        while frontier:
            fx, fy, dist_so_far = frontier.pop(0)
            for oid, ox1, oy1, ox2, oy2, hw in same_layer:
                if oid in visited_ids:
                    continue
                hit_p1 = math.hypot(ox1 - fx, oy1 - fy) <= 0.5
                hit_p2 = math.hypot(ox2 - fx, oy2 - fy) <= 0.5
                if not (hit_p1 or hit_p2):
                    continue
                visited_ids.add(oid)
                if (oid, at_start) not in seen:
                    seen.add((oid, at_start))
                    sx, sy = (ox1, oy1) if hit_p1 else (ox2, oy2)
                    qx, qy = (ox2, oy2) if hit_p1 else (ox1, oy1)
                    # Record shared endpoint as rec's actual endpoint (ex, ey) for guard distance
                    out.append(_IncidentSegment(oid, ex, ey, qx, qy, hw, at_start))
                    seg_l = math.hypot(qx - sx, qy - sy)
                    if chain_radius > 0.0 and dist_so_far + seg_l < chain_radius:
                        frontier.append((qx, qy, dist_so_far + seg_l))
    return out


def _incident_same_net_ids(doc: EpcbDocument, rec: EpcbRecord) -> set[str]:
    """Return record IDs of `rec` plus same-net segments touching rec's endpoints."""
    return {rec.id} | {inc.record_id for inc in _incident_same_net_segments(doc, rec)}


def _check_segment_vs_incident(
    sx1: float,
    sy1: float,
    sx2: float,
    sy2: float,
    half_width: float,
    min_clearance: float,
    inc: _IncidentSegment,
    is_attached_lead: bool,
    end_guard_radius: float,
) -> tuple[bool, str | None]:
    """Endpoint-guarded clearance check against an incident same-net segment.

    Exempts an incident segment ONLY within the endpoint guard radius (`<= end_guard_radius`)
    around the shared junction on the directly attached lead-in/lead-out segment, so U-turns
    and folded hairpins can NEVER self-collide!
    """
    req = half_width + inc.half_width + min_clearance
    dx = inc.other_x - inc.shared_x
    dy = inc.other_y - inc.shared_y
    inc_len = math.hypot(dx, dy)
    if inc_len <= 1e-6:
        return True, None

    if is_attached_lead:
        # Exempt only the portion of `inc` inside the endpoint guard radius around the junction
        guard = max(end_guard_radius, req + 0.5)
        if inc_len <= guard:
            return True, None
        t0 = guard / inc_len
        tx1 = inc.shared_x + t0 * dx
        ty1 = inc.shared_y + t0 * dy
        dist = segment_distance(sx1, sy1, sx2, sy2, tx1, ty1, inc.other_x, inc.other_y)
        if dist < req - 1e-6:
            return False, f"incident-same-net:{inc.record_id} (dist={dist:.2f} < req={req:.2f} mil)"
        return True, None

    # Interior meander segment (or opposite end): check against full incident segment,
    # exempting only if the checked segment itself lies strictly inside the endpoint guard disk.
    d_end1 = math.hypot(sx1 - inc.shared_x, sy1 - inc.shared_y)
    d_end2 = math.hypot(sx2 - inc.shared_x, sy2 - inc.shared_y)
    if d_end1 <= end_guard_radius and d_end2 <= end_guard_radius:
        return True, None

    dist = segment_distance(sx1, sy1, sx2, sy2, inc.shared_x, inc.shared_y, inc.other_x, inc.other_y)
    if dist < req - 1e-6:
        return False, f"incident-same-net:{inc.record_id} (dist={dist:.2f} < req={req:.2f} mil)"
    return True, None


def _polyline_is_clear(
    pts: list[tuple[float, float]],
    layer_id: int,
    half_width: float,
    min_clearance: float,
    net_name: str,
    ignored_ids: set[str],
    obstacles: SpatialObstacleIndex,
    incident_segs: list[_IncidentSegment] | None = None,
    end_guard_radius: float = 15.0,
) -> tuple[bool, str | None]:
    # 1. Self-clearance of the generated meander polyline itself
    ok_self, self_reason = _check_polyline_self_clearance(pts, 2.0 * half_width + min_clearance)
    if not ok_self:
        return False, self_reason

    n_segs = len(pts) - 1
    inc_list = incident_segs or []
    full_ignored = ignored_ids | {inc.record_id for inc in inc_list}

    for i in range(n_segs):
        sx1, sy1 = pts[i]
        sx2, sy2 = pts[i + 1]
        ok, reason = obstacles.check_segment_clearance(
            sx1,
            sy1,
            sx2,
            sy2,
            layer_id=layer_id,
            half_width=half_width,
            min_clearance=min_clearance,
            ignore_net=net_name,
            ignore_record_ids=full_ignored,
            same_net_clearance=min_clearance,
        )
        if not ok:
            return False, reason

        for inc in inc_list:
            attached = (i == 0 and inc.at_start) or (i == n_segs - 1 and not inc.at_start)
            ok_inc, inc_reason = _check_segment_vs_incident(
                sx1, sy1, sx2, sy2, half_width, min_clearance, inc, attached, end_guard_radius
            )
            if not ok_inc:
                return False, inc_reason

    return True, None


def _find_open_windows(
    x1: float,
    y1: float,
    x2: float,
    y2: float,
    layer_id: int,
    half_width: float,
    min_clearance: float,
    net_name: str,
    ignored_ids: set[str],
    obstacles: SpatialObstacleIndex,
    end_margin: float,
    incident_segs: list[_IncidentSegment] | None = None,
    ref_ctx: _RefPlaneContext | None = None,
    avoid_ref_voids: bool = False,
    probe_height: float = 25.0,
    step: float = 15.0,
) -> list[tuple[float, float]]:
    """Scan along a segment to discover disjoint unobstructed sub-intervals [s_a, s_b]."""
    dx, dy = x2 - x1, y2 - y1
    seg_len = math.hypot(dx, dy)
    tx, ty = dx / seg_len, dy / seg_len
    nx, ny = -ty, tx

    s_min = end_margin
    s_max = seg_len - end_margin
    if s_max <= s_min:
        return []

    inc_list = incident_segs or []
    full_ignored = ignored_ids | {inc.record_id for inc in inc_list}

    def _probe_ok(px: float, py: float, qx: float, qy: float) -> bool:
        ok, _ = obstacles.check_segment_clearance(
            px, py, qx, qy,
            layer_id=layer_id, half_width=half_width, min_clearance=min_clearance,
            ignore_net=net_name, ignore_record_ids=full_ignored, same_net_clearance=min_clearance,
        )
        if not ok:
            return False
        for inc in inc_list:
            ok_inc, _ = _check_segment_vs_incident(
                px, py, qx, qy, half_width, min_clearance, inc, False, end_margin
            )
            if not ok_inc:
                return False
        if avoid_ref_voids and ref_ctx is not None and ref_ctx.has_ref_plane(layer_id):
            mx, my = 0.5 * (px + qx), 0.5 * (py + qy)
            if not (
                ref_ctx.point_covered(px, py, layer_id)
                and ref_ctx.point_covered(mx, my, layer_id)
                and ref_ctx.point_covered(qx, qy, layer_id)
            ):
                return False
        return True

    disjoint: list[tuple[float, float]] = []
    cur_start: float | None = None
    s = s_min
    while s <= s_max + 1e-6:
        px, py = x1 + s * tx, y1 + s * ty
        ok_pos = _probe_ok(px, py, px + probe_height * nx, py + probe_height * ny)
        ok_neg = _probe_ok(px, py, px - probe_height * nx, py - probe_height * ny)
        if ok_pos or ok_neg:
            if cur_start is None:
                cur_start = s
        else:
            if cur_start is not None and (s - cur_start) >= 20.0:
                disjoint.append((round(cur_start, 2), round(s - step, 2)))
            cur_start = None
        s += step
    if cur_start is not None and (s_max - cur_start) >= 20.0:
        disjoint.append((round(cur_start, 2), round(s_max, 2)))

    return [w for w in disjoint if w[1] > w[0]]


def _plan_single_window(
    x1: float,
    y1: float,
    x2: float,
    y2: float,
    win_a: float,
    win_b: float,
    needed_mil: float,
    width: float,
    layer_id: int,
    net_name: str,
    ignored_ids: set[str],
    cfg: MeanderConfig,
    obstacles: SpatialObstacleIndex,
    incident_segs: list[_IncidentSegment] | None = None,
    ref_ctx: _RefPlaneContext | None = None,
    orig_uncovered_mil: float = 0.0,
    prefer_end: bool = False,
    tolerance_mil: float = 5.0,
) -> tuple[list[tuple[float, float]] | None, float, str | None, float]:
    """Plan SI-optimal compact meander inside one [win_a, win_b] interval (min lobes first).

    Returns `(pts, added_mil, last_blocker, extra_uncovered_mil)`.
    """
    seg_len = math.hypot(x2 - x1, y2 - y1)
    min_gap = max(cfg.min_self_gap_ratio * width, width + cfg.min_clearance_mil)
    c_est = max(1.0, width)
    # P0 #4 fix: vertical leg center-to-center distance = lobe_span - 2*c >= max(min_gap, 4*w)
    lobe_span = max(min_gap + 2.0 * c_est, 4.0 * width + 2.0 * c_est)
    usable = win_b - win_a
    if usable < lobe_span:
        return None, 0.0, None, 0.0

    max_lobes = max(1, int((usable + min_gap) // (lobe_span + min_gap)))
    h_lo = 1.0
    end_guard = cfg.end_margin_mil

    best_pts: list[tuple[float, float]] | None = None
    best_added = 0.0
    best_err = needed_mil
    best_extra_unc = float("inf")
    best_lobes = 10**9
    last_blocker: str | None = None

    def _eval_candidate(
        cand: list[tuple[float, float]],
        n_lobes: int,
    ) -> tuple[bool, float, float, str | None]:
        ok, reason = _polyline_is_clear(
            cand, layer_id, width * 0.5, cfg.min_clearance_mil, net_name,
            ignored_ids, obstacles, incident_segs=incident_segs, end_guard_radius=end_guard,
        )
        if not ok:
            return False, 0.0, 0.0, reason
        added = _polyline_length(cand) - seg_len
        # Reject candidates that overshoot and worsen error (abs(added - needed) >= needed)
        if added <= 0.1 or abs(added - needed_mil) >= needed_mil - 1e-6:
            return False, added, 0.0, "overshoots deficit"
        extra_unc = 0.0
        if ref_ctx is not None and ref_ctx.has_ref_plane(layer_id):
            cand_unc = ref_ctx.polyline_uncovered_mil(cand, layer_id)
            extra_unc = max(0.0, cand_unc - orig_uncovered_mil)
        return True, added, extra_unc, None

    def _is_better(
        added: float,
        extra_unc: float,
        n_lobes: int,
    ) -> bool:
        nonlocal best_pts, best_err, best_extra_unc, best_lobes
        err = abs(added - needed_mil)
        if best_pts is None:
            return True
        # Strictly prefer void-free placements over split-plane crossings
        void_curr = extra_unc > 1.0
        void_best = best_extra_unc > 1.0
        if void_curr != void_best:
            return not void_curr
        if void_curr and abs(extra_unc - best_extra_unc) > 5.0:
            return extra_unc < best_extra_unc
        # Prefer strictly smaller error; tie-break by fewer lobes (SI-optimal)
        if err < best_err - 0.5:
            return True
        if abs(err - best_err) <= 0.5 and n_lobes < best_lobes:
            return True
        return False

    # Search from MINIMUM feasible lobes upward to minimize SI discontinuities & segment count
    for num_lobes in range(1, max_lobes + 1):
        per_lobe = needed_mil / num_lobes
        h_ideal, c_ideal = _solve_lobe_amplitude(per_lobe, c_est, h_lo=h_lo)
        if h_ideal > cfg.max_amplitude_mil and num_lobes < max_lobes:
            continue

        total_span = num_lobes * lobe_span + max(0, num_lobes - 1) * min_gap
        if prefer_end:
            # Place compact intra-pair phase-match bumps near one end to preserve a long coupled run
            s_positions = [win_b - total_span, win_a, win_a + 0.5 * (usable - total_span)]
        else:
            s_positions = [win_a + 0.5 * (usable - total_span)]
        h_hi = min(cfg.max_amplitude_mil, max(h_lo, h_ideal))

        for s_start in s_positions:
            for alternate in (True, False):
                for side in (1.0, -1.0):
                    pts = _generate_45deg_meander_points(
                        x1, y1, x2, y2, num_lobes, h_hi, lobe_span, min_gap, c_ideal, side, alternate,
                        s_start_override=s_start,
                    )
                    ok, added, extra_unc, reason = _eval_candidate(pts, num_lobes)
                    if ok and extra_unc <= 1.0:
                        if abs(added - needed_mil) <= 0.05:
                            return pts, added, None, 0.0
                        if _is_better(added, extra_unc, num_lobes):
                            best_pts, best_added, best_err, best_extra_unc, best_lobes = (
                                pts, added, abs(added - needed_mil), extra_unc, num_lobes
                            )
                    else:
                        if ok and _is_better(added, extra_unc, num_lobes):
                            best_pts, best_added, best_err, best_extra_unc, best_lobes = (
                                pts, added, abs(added - needed_mil), extra_unc, num_lobes
                            )
                        if reason:
                            last_blocker = reason
                        # Binary search maximum collision-free & void-free amplitude in [h_lo, h_hi]
                        lo, hi = h_lo, h_hi
                        found_pts = None
                        found_added = 0.0
                        found_extra = float("inf")
                        for _ in range(10):
                            mid = 0.5 * (lo + hi)
                            c_mid = min(c_est, 0.45 * mid)
                            cand = _generate_45deg_meander_points(
                                x1, y1, x2, y2, num_lobes, mid, lobe_span, min_gap,
                                c_mid, side, alternate, s_start_override=s_start,
                            )
                            c_ok, c_added, c_extra, _ = _eval_candidate(cand, num_lobes)
                            if c_ok and c_extra <= 1.0:
                                found_pts = cand
                                found_added = c_added
                                found_extra = c_extra
                                lo = mid
                            else:
                                hi = mid
                        if found_pts is not None and _is_better(found_added, found_extra, num_lobes):
                            best_pts, best_added, best_err, best_extra_unc, best_lobes = (
                                found_pts, found_added, abs(found_added - needed_mil), found_extra, num_lobes
                            )

    if best_pts is not None and abs(best_added - needed_mil) > max(tolerance_mil, 0.5) and best_added > needed_mil:
        # Never return a large-overshoot candidate that breaks tolerance
        if abs(best_added - needed_mil) >= needed_mil:
            return None, 0.0, last_blocker, 0.0

    return best_pts, best_added, last_blocker, (0.0 if best_pts is None else best_extra_unc)


def _plan_multi_window_meander(
    x1: float,
    y1: float,
    x2: float,
    y2: float,
    windows: list[tuple[float, float]],
    needed_mil: float,
    width: float,
    layer_id: int,
    net_name: str,
    ignored_ids: set[str],
    cfg: MeanderConfig,
    obstacles: SpatialObstacleIndex,
    incident_segs: list[_IncidentSegment] | None = None,
    ref_ctx: _RefPlaneContext | None = None,
    orig_uncovered_mil: float = 0.0,
    tolerance_mil: float = 5.0,
) -> tuple[list[tuple[float, float]] | None, float, float]:
    """Pack meanders additively across multiple disjoint open windows along one segment."""
    if len(windows) < 2:
        return None, 0.0, 0.0

    dx, dy = x2 - x1, y2 - y1
    seg_len = math.hypot(dx, dy)
    tx, ty = dx / seg_len, dy / seg_len

    ordered = sorted(windows, key=lambda w: w[0])
    remaining = needed_mil
    stitched: list[tuple[float, float]] = [(round(x1, 4), round(y1, 4))]
    total_added = 0.0

    for win_a, win_b in ordered:
        if remaining <= 0.5:
            break
        pts, added, _, _ = _plan_single_window(
            x1, y1, x2, y2, win_a, win_b, remaining,
            width, layer_id, net_name, ignored_ids, cfg, obstacles,
            incident_segs=incident_segs, ref_ctx=ref_ctx,
            orig_uncovered_mil=orig_uncovered_mil, tolerance_mil=tolerance_mil,
        )
        if pts is not None and added > 0.5:
            for px, py in pts[1:-1]:
                proj = (px - x1) * tx + (py - y1) * ty
                if win_a - 1.0 <= proj <= win_b + 1.0:
                    stitched.append((px, py))
            total_added += added
            remaining = max(0.0, needed_mil - total_added)

    stitched.append((round(x2, 4), round(y2, 4)))
    cleaned = _dedup_points(stitched)
    if total_added <= 0.5:
        return None, 0.0, 0.0
    ok, _ = _polyline_is_clear(
        cleaned, layer_id, width * 0.5, cfg.min_clearance_mil, net_name,
        ignored_ids, obstacles, incident_segs=incident_segs, end_guard_radius=cfg.end_margin_mil,
    )
    if not ok:
        return None, 0.0, 0.0
    actual_added = _polyline_length(cleaned) - seg_len
    if abs(actual_added - needed_mil) >= needed_mil - 1e-6:
        return None, 0.0, 0.0
    extra_unc = 0.0
    if ref_ctx is not None and ref_ctx.has_ref_plane(layer_id):
        extra_unc = max(0.0, ref_ctx.polyline_uncovered_mil(cleaned, layer_id) - orig_uncovered_mil)
    return cleaned, actual_added, extra_unc


def _plan_segment_meander(
    doc: EpcbDocument,
    rec: EpcbRecord,
    needed_mil: float,
    cfg: MeanderConfig,
    obstacles: SpatialObstacleIndex,
    ref_ctx: _RefPlaneContext | None = None,
    prefer_end: bool = False,
    tolerance_mil: float = 5.0,
) -> tuple[list[tuple[float, float]] | None, float, str | None]:
    """Find best SI-optimal collision-free and void-avoiding 45-degree meander for a single LINE record."""
    body = rec.body
    x1, y1 = float(body["startX"]), float(body["startY"])
    x2, y2 = float(body["endX"]), float(body["endY"])
    width = float(body.get("width", 5.0))
    layer_id = int(body.get("layerId", 1))
    net_name = str(body.get("netName") or "")

    seg_len = math.hypot(x2 - x1, y2 - y1)
    min_gap = max(cfg.min_self_gap_ratio * width, width + cfg.min_clearance_mil)
    c_est = max(1.0, width)
    lobe_span = max(min_gap + 2.0 * c_est, 4.0 * width + 2.0 * c_est)

    chain_r = width + cfg.min_clearance_mil + 0.5
    incident_segs = _incident_same_net_segments(doc, rec, chain_radius=chain_r)
    eff_end_margin = cfg.end_margin_mil
    if incident_segs:
        # Ensure interior meander segments clear 90-deg incident segments at endpoints
        max_inc_hw = max(inc.half_width for inc in incident_segs)
        eff_end_margin = max(eff_end_margin, width * 0.5 + max_inc_hw + cfg.min_clearance_mil + 1.0)

    if seg_len - 2.0 * eff_end_margin < lobe_span:
        return None, 0.0, f"Segment {rec.id} too short ({seg_len:.1f} mil)"

    ignored_ids = {rec.id}
    orig_unc = ref_ctx.polyline_uncovered_mil([(x1, y1), (x2, y2)], layer_id) if ref_ctx else 0.0

    # Discover void-free windows first (when an adjacent reference plane exists), then general open windows
    cand_windows: list[tuple[float, float]] = []
    void_free_windows: list[tuple[float, float]] = []
    if ref_ctx is not None and ref_ctx.has_ref_plane(layer_id):
        void_free_windows = _find_open_windows(
            x1, y1, x2, y2, layer_id, width * 0.5, cfg.min_clearance_mil,
            net_name, ignored_ids, obstacles, eff_end_margin,
            incident_segs=incident_segs, ref_ctx=ref_ctx, avoid_ref_voids=True,
        )
        for w in sorted(void_free_windows, key=lambda iv: iv[1] - iv[0], reverse=True):
            if w not in cand_windows:
                cand_windows.append(w)

    disjoint_windows = _find_open_windows(
        x1, y1, x2, y2, layer_id, width * 0.5, cfg.min_clearance_mil,
        net_name, ignored_ids, obstacles, eff_end_margin,
        incident_segs=incident_segs, ref_ctx=ref_ctx, avoid_ref_voids=False,
    )
    for w in sorted(disjoint_windows, key=lambda iv: iv[1] - iv[0], reverse=True):
        if w not in cand_windows:
            cand_windows.append(w)

    full_span = (eff_end_margin, seg_len - eff_end_margin)
    if full_span not in cand_windows:
        cand_windows.append(full_span)

    best_pts: list[tuple[float, float]] | None = None
    best_added = 0.0
    best_err = needed_mil
    best_extra_unc = float("inf")
    last_blocker: str | None = None

    def _adopt_if_better(pts: list[tuple[float, float]], added: float, extra_unc: float) -> None:
        nonlocal best_pts, best_added, best_err, best_extra_unc
        err = abs(added - needed_mil)
        if best_pts is None:
            best_pts, best_added, best_err, best_extra_unc = pts, added, err, extra_unc
            return
        void_curr = extra_unc > 1.0
        void_best = best_extra_unc > 1.0
        if void_curr != void_best:
            if not void_curr:
                best_pts, best_added, best_err, best_extra_unc = pts, added, err, extra_unc
            return
        if err < best_err - 0.25:
            best_pts, best_added, best_err, best_extra_unc = pts, added, err, extra_unc

    for win_a, win_b in cand_windows:
        pts, added, blocker, extra_unc = _plan_single_window(
            x1, y1, x2, y2, win_a, win_b, needed_mil,
            width, layer_id, net_name, ignored_ids, cfg, obstacles,
            incident_segs=incident_segs, ref_ctx=ref_ctx,
            orig_uncovered_mil=orig_unc, prefer_end=prefer_end, tolerance_mil=tolerance_mil,
        )
        if blocker:
            last_blocker = blocker
        if pts is not None and added > 0.1:
            _adopt_if_better(pts, added, extra_unc)
            if best_extra_unc <= 1.0 and best_err <= 0.5:
                return best_pts, best_added, None

    # Multi-window additive packing across disjoint windows (prefer void-free windows first!)
    for mw_list in (void_free_windows, disjoint_windows):
        if (best_err > 1.0 or best_extra_unc > 1.0) and len(mw_list) >= 2:
            mw_pts, mw_added, mw_extra = _plan_multi_window_meander(
                x1, y1, x2, y2, mw_list, needed_mil,
                width, layer_id, net_name, ignored_ids, cfg, obstacles,
                incident_segs=incident_segs, ref_ctx=ref_ctx,
                orig_uncovered_mil=orig_unc, tolerance_mil=tolerance_mil,
            )
            if mw_pts is not None and mw_added > 0.1:
                _adopt_if_better(mw_pts, mw_added, mw_extra)

    return best_pts, best_added, last_blocker


def _write_polyline_replacement(doc: EpcbDocument, orig_rec: EpcbRecord, pts: list[tuple[float, float]]) -> None:
    new_recs: list[EpcbRecord] = []
    base_tk = doc.next_ticket()
    for i in range(len(pts) - 1):
        new_body = dict(orig_rec.body)
        new_body["startX"] = pts[i][0]
        new_body["startY"] = pts[i][1]
        new_body["endX"] = pts[i + 1][0]
        new_body["endY"] = pts[i + 1][1]
        new_recs.append(
            EpcbRecord(
                type="LINE",
                ticket=base_tk + i,
                id=doc.generate_id(),
                body=new_body,
                dirty=True,
            )
        )
    doc.replace_pcb_record(orig_rec.id, new_recs)


def _tune_single_ended_net(
    doc: EpcbDocument,
    member_net_name: str,
    before_len: float,
    before_tof: float,
    target_len: float,
    target_tof: float,
    cfg: MeanderConfig,
    layer_velocities: dict[int, float],
    obstacles: SpatialObstacleIndex,
    ref_ctx: _RefPlaneContext,
    tolerance_mil: float,
    is_delay_mode: bool,
    prefer_end: bool = False,
) -> tuple[NetTuningOutcome, SpatialObstacleIndex]:
    """Tune one single-ended net toward target_len (or target_tof in delay mode) with exact signed error."""
    ref_vel = DEFAULT_MICROSTRIP_MIL_PER_PS
    if is_delay_mode:
        deficit_ps = target_tof - before_tof
        deficit = deficit_ps * ref_vel
        already_ok = abs(deficit_ps) <= cfg.target_group_skew_ps or deficit_ps <= 0.0
    else:
        deficit_ps = 0.0
        deficit = target_len - before_len
        already_ok = abs(deficit) <= tolerance_mil or deficit <= 0.0

    if already_ok:
        err_mil = abs(target_tof - before_tof) * ref_vel if is_delay_mode else abs(target_len - before_len)
        return (
            NetTuningOutcome(
                net_name=member_net_name,
                before_length_mil=before_len,
                target_length_mil=target_len if not is_delay_mode else before_len,
                after_length_mil=before_len,
                added_length_mil=0.0,
                remaining_shortfall_mil=err_mil,
                segments_tuned=0,
                status="MATCHED",
            ),
            obstacles,
        )

    cand_recs = [
        r
        for r in doc.iter_pcb_records("LINE")
        if str(r.body.get("netName") or "") == member_net_name
        and not bool(r.body.get("locked", False))
    ]
    cand_recs.sort(
        key=lambda r: math.hypot(
            float(r.body["endX"]) - float(r.body["startX"]),
            float(r.body["endY"]) - float(r.body["startY"]),
        ),
        reverse=True,
    )

    if not cand_recs:
        return (
            NetTuningOutcome(
                net_name=member_net_name,
                before_length_mil=before_len,
                target_length_mil=target_len,
                after_length_mil=before_len,
                added_length_mil=0.0,
                remaining_shortfall_mil=abs(deficit),
                segments_tuned=0,
                status="LOCKED_OR_NO_RUN",
                diagnostics=["All trace segments are locked or no routable segments found"],
            ),
            obstacles,
        )

    signed_rem_mil = deficit
    signed_rem_ps = deficit_ps
    total_added = 0.0
    total_added_ps = 0.0
    tuned_count = 0
    diags: list[str] = []

    for rec in cand_recs:
        lid = int(rec.body.get("layerId", 1))
        vel = layer_velocities.get(
            lid, DEFAULT_MICROSTRIP_MIL_PER_PS if lid in (1, 2) else DEFAULT_STRIPLINE_MIL_PER_PS
        )
        if is_delay_mode:
            if signed_rem_ps <= cfg.target_group_skew_ps * 0.5:
                break
            needed_here = signed_rem_ps * vel
            tol_here = cfg.target_group_skew_ps * vel
        else:
            if signed_rem_mil <= tolerance_mil * 0.5:
                break
            needed_here = signed_rem_mil
            tol_here = tolerance_mil

        pts, added, blocker = _plan_segment_meander(
            doc, rec, needed_here, cfg, obstacles,
            ref_ctx=ref_ctx, prefer_end=prefer_end, tolerance_mil=tol_here,
        )
        if pts is None or added <= 0.1:
            if blocker:
                diags.append(f"Segment {rec.id} blocked by {blocker}")
            continue

        _write_polyline_replacement(doc, rec, pts)
        obstacles = build_obstacle_index(doc)
        total_added += added
        total_added_ps += added / vel
        if is_delay_mode:
            signed_rem_ps = target_tof - (before_tof + total_added_ps)
            signed_rem_mil = signed_rem_ps * vel
        else:
            signed_rem_mil = target_len - (before_len + total_added)
        tuned_count += 1

    after_len = before_len + total_added
    after_tof = before_tof + total_added_ps
    # P0 #4 fix: compute TRUE signed error abs(after - target); never clamp overshoot to 0.0!
    if is_delay_mode:
        abs_err_ps = abs(after_tof - target_tof)
        matched = abs_err_ps <= cfg.target_group_skew_ps
        abs_err_mil = abs_err_ps * ref_vel
        reported_target = after_len + (target_tof - after_tof) * ref_vel
    else:
        abs_err_mil = abs(after_len - target_len)
        matched = abs_err_mil <= tolerance_mil
        reported_target = target_len

    return (
        NetTuningOutcome(
            net_name=member_net_name,
            before_length_mil=before_len,
            target_length_mil=reported_target,
            after_length_mil=after_len,
            added_length_mil=total_added,
            remaining_shortfall_mil=abs_err_mil,
            segments_tuned=tuned_count,
            status="MATCHED" if matched else "PARTIAL_SPACE_LIMITED",
            diagnostics=diags,
        ),
        obstacles,
    )


def _generate_concentric_coupled_pair(
    x1_a: float,
    y1_a: float,
    x2_a: float,
    y2_a: float,
    x1_b: float,
    y1_b: float,
    x2_b: float,
    y2_b: float,
    num_lobes: int,
    amplitude: float,
    lobe_span: float,
    gap_between_lobes: float,
    chamfer: float,
    side: float,
    alternate: bool = True,
    s_start_override: float | None = None,
) -> tuple[list[tuple[float, float]], list[tuple[float, float]]]:
    """Generate mathematically exact concentric parallel 45-deg meander polylines for P & N.

    P0 #3 guarantees:
    - Verifies parallelism (`|dot(u_a, u_b)| >= 0.99`); raises ValueError if non-parallel.
    - Detects reversed B orientation (`dot < 0`), aligns B with A before meandering,
      and restores B's original start->end orientation on return.
    - Restricts all meanders strictly within the overlapping longitudinal interval `[ov_lo, ov_hi]`.
    - Guarantees exact perpendicular center-to-center spacing `G` on every horizontal,
      vertical, and 45-degree chamfer segment with ZERO P-vs-N crossing or pinching.
    """
    dx_a, dy_a = x2_a - x1_a, y2_a - y1_a
    seg_len_a = math.hypot(dx_a, dy_a)
    dx_b, dy_b = x2_b - x1_b, y2_b - y1_b
    seg_len_b = math.hypot(dx_b, dy_b)
    if seg_len_a <= 1e-6 or seg_len_b <= 1e-6:
        raise ValueError("Degenerate zero-length differential pair segment")

    tx, ty = dx_a / seg_len_a, dy_a / seg_len_a
    ubx, uby = dx_b / seg_len_b, dy_b / seg_len_b
    dot = tx * ubx + ty * uby
    if abs(dot) < 0.99:
        raise ValueError(f"Differential pair segments are not parallel (|dot|={abs(dot):.4f} < 0.99)")

    b_reversed = dot < 0.0
    if b_reversed:
        bx1, by1, bx2, by2 = x2_b, y2_b, x1_b, y1_b
    else:
        bx1, by1, bx2, by2 = x1_b, y1_b, x2_b, y2_b

    nx, ny = -ty, tx
    # Signed normal offset and longitudinal projections of aligned B in A's local frame
    s_b0 = (bx1 - x1_a) * tx + (by1 - y1_a) * ty
    s_b1 = (bx2 - x1_a) * tx + (by2 - y1_a) * ty
    n_b0 = (bx1 - x1_a) * nx + (by1 - y1_a) * ny
    n_b1 = (bx2 - x1_a) * nx + (by2 - y1_a) * ny
    n_b = 0.5 * (n_b0 + n_b1)
    G = abs(n_b)
    b_dir = 1.0 if n_b >= 0 else -1.0

    # Strict overlapping longitudinal interval [ov_lo, ov_hi] along A's tangent axis
    ov_lo = max(0.0, min(s_b0, s_b1))
    ov_hi = min(seg_len_a, max(s_b0, s_b1))
    ov_len = ov_hi - ov_lo

    # Outer 45-deg miter stays non-degenerate iff c > (2 - sqrt(2)) * G
    min_c = (2.0 - SQRT2) * G + 0.6
    c = max(min_c, min(chamfer, amplitude * 0.45, lobe_span * 0.23))
    w_top = max(0.0, lobe_span - 4.0 * c)
    d = TAN_22_5 * G

    # Outer lobe extends by +d on both sides of [s0, s0 + lobe_span]
    eff_span = lobe_span + 2.0 * d
    eff_gap = max(gap_between_lobes, 2.0 * G + 2.0)
    total_span = num_lobes * eff_span + max(0, num_lobes - 1) * eff_gap
    if total_span > ov_len + 1e-6:
        raise ValueError(
            f"Concentric meander span {total_span:.2f} mil exceeds longitudinal overlap {ov_len:.2f} mil"
        )

    if s_start_override is not None:
        s_start = s_start_override
    else:
        s_start = ov_lo + 0.5 * (ov_len - total_span) + d

    def to_world_a(s: float, n: float) -> tuple[float, float]:
        return (round(x1_a + s * tx + n * nx, 4), round(y1_a + s * ty + n * ny, 4))

    pts_a: list[tuple[float, float]] = [(round(x1_a, 4), round(y1_a, 4))]
    pts_b: list[tuple[float, float]] = [(round(bx1, 4), round(by1, 4))]

    cur_s = s_start
    for k in range(num_lobes):
        sgn = side * ((-1.0) ** k) if alternate else side
        b_is_outer = (sgn * b_dir) > 0.0

        n_in = 0.0 if b_is_outer else n_b
        n_out = n_b if b_is_outer else 0.0

        h_in = amplitude
        in_pts = [
            (cur_s, n_in),
            (cur_s + c, n_in + sgn * c),
            (cur_s + c, n_in + sgn * (h_in - c)),
            (cur_s + 2.0 * c, n_in + sgn * h_in),
            (cur_s + 2.0 * c + w_top, n_in + sgn * h_in),
            (cur_s + 3.0 * c + w_top, n_in + sgn * (h_in - c)),
            (cur_s + 3.0 * c + w_top, n_in + sgn * c),
            (cur_s + 4.0 * c + w_top, n_in),
        ]
        out_pts = [
            (cur_s - d, n_out),
            (cur_s + c - G, n_in + sgn * (c + d)),
            (cur_s + c - G, n_in + sgn * (h_in - c + d)),
            (cur_s + 2.0 * c - d, n_out + sgn * h_in),
            (cur_s + 2.0 * c + w_top + d, n_out + sgn * h_in),
            (cur_s + 3.0 * c + w_top + G, n_in + sgn * (h_in - c + d)),
            (cur_s + 3.0 * c + w_top + G, n_in + sgn * (c + d)),
            (cur_s + 4.0 * c + w_top + d, n_out),
        ]

        if b_is_outer:
            for s_l, n_l in in_pts:
                pts_a.append(to_world_a(s_l, n_l))
            for s_l, n_l in out_pts:
                pts_b.append(to_world_a(s_l, n_l))
        else:
            for s_l, n_l in out_pts:
                pts_a.append(to_world_a(s_l, n_l))
            for s_l, n_l in in_pts:
                pts_b.append(to_world_a(s_l, n_l))

        cur_s += eff_span + eff_gap

    pts_a.append((round(x2_a, 4), round(y2_a, 4)))
    pts_b.append((round(bx2, 4), round(by2, 4)))
    clean_a = _dedup_points(pts_a)
    clean_b = _dedup_points(pts_b)
    if b_reversed:
        clean_b = list(reversed(clean_b))
    return clean_a, clean_b


def _pair_min_separation(pts_a: list[tuple[float, float]], pts_b: list[tuple[float, float]]) -> float:
    """Compute exact minimum Euclidean distance between all segments of polyline A and polyline B."""
    min_d = float("inf")
    for i in range(len(pts_a) - 1):
        ax1, ay1 = pts_a[i]
        ax2, ay2 = pts_a[i + 1]
        for j in range(len(pts_b) - 1):
            bx1, by1 = pts_b[j]
            bx2, by2 = pts_b[j + 1]
            d = segment_distance(ax1, ay1, ax2, ay2, bx1, by1, bx2, by2)
            if d < min_d:
                min_d = d
    return min_d


def _find_coupled_segment_runs(
    doc: EpcbDocument,
    net_p: str,
    net_n: str,
    cfg: MeanderConfig,
) -> list[tuple[EpcbRecord, EpcbRecord, float, float, float]]:
    """Discover parallel coupled (rp, rn) segment runs sorted by overlapping longitudinal length.

    Returns list of `(rp, rn, ov_lo, ov_hi, pair_gap)` in rp's tangent coordinates.
    Enforces P0 #3: `|dot(u_p, u_n)| >= 0.99`, uniform perpendicular gap `w < G <= 4*w`,
    and positive longitudinal overlap after end margins.
    """
    recs_p = [
        r for r in doc.iter_pcb_records("LINE")
        if str(r.body.get("netName") or "") == net_p and not bool(r.body.get("locked", False))
    ]
    recs_n = [
        r for r in doc.iter_pcb_records("LINE")
        if str(r.body.get("netName") or "") == net_n and not bool(r.body.get("locked", False))
    ]

    runs: list[tuple[EpcbRecord, EpcbRecord, float, float, float]] = []
    for rp in recs_p:
        x1p, y1p = float(rp.body["startX"]), float(rp.body["startY"])
        x2p, y2p = float(rp.body["endX"]), float(rp.body["endY"])
        lp = math.hypot(x2p - x1p, y2p - y1p)
        if lp < 2.0 * cfg.end_margin_mil:
            continue
        tx, ty = (x2p - x1p) / lp, (y2p - y1p) / lp
        nx, ny = -ty, tx
        wp = float(rp.body.get("width", 5.0))
        lid_p = int(rp.body.get("layerId", 1))

        for rn in recs_n:
            if int(rn.body.get("layerId", 1)) != lid_p:
                continue
            x1n, y1n = float(rn.body["startX"]), float(rn.body["startY"])
            x2n, y2n = float(rn.body["endX"]), float(rn.body["endY"])
            ln = math.hypot(x2n - x1n, y2n - y1n)
            if ln < 2.0 * cfg.end_margin_mil:
                continue
            uxn, uyn = (x2n - x1n) / ln, (y2n - y1n) / ln
            dot = tx * uxn + ty * uyn
            # P0 #3: require true parallelism (|dot| >= 0.99), allowing reversed orientation (dot <= -0.99)
            if abs(dot) < 0.99:
                continue

            if dot < 0.0:
                bx1, by1, bx2, by2 = x2n, y2n, x1n, y1n
            else:
                bx1, by1, bx2, by2 = x1n, y1n, x2n, y2n

            wn = float(rn.body.get("width", 5.0))
            w_max = max(wp, wn)
            n_b0 = (bx1 - x1p) * nx + (by1 - y1p) * ny
            n_b1 = (bx2 - x1p) * nx + (by2 - y1p) * ny
            if abs(n_b0 - n_b1) > max(1.0, 0.25 * w_max):
                continue
            gap = abs(0.5 * (n_b0 + n_b1))
            if not (w_max < gap <= 4.0 * w_max):
                continue

            s_n0 = (bx1 - x1p) * tx + (by1 - y1p) * ty
            s_n1 = (bx2 - x1p) * tx + (by2 - y1p) * ty
            ov_lo = max(0.0, min(s_n0, s_n1))
            ov_hi = min(lp, max(s_n0, s_n1))
            if ov_hi - ov_lo > 2.0 * cfg.end_margin_mil + 20.0:
                runs.append((rp, rn, ov_lo, ov_hi, gap))

    runs.sort(key=lambda item: item[3] - item[2], reverse=True)
    return runs


def tune_coupled_diff_pair(
    doc: EpcbDocument,
    diff_pair_name: str,
    target_length_mil: float,
    cfg: MeanderConfig | None = None,
    skip_stage1: bool = False,
    target_tof_ps: float | None = None,
) -> dict[str, Any]:
    """Synchronized concentric-offset coupled differential-pair length tuning.

    Stage 1: Match intra-pair skew (P vs N) to within `cfg.target_diff_skew_mil` on a compact end run.
    Stage 2: Apply concentric 45-degree meanders to parallel coupled P & N runs strictly inside
             their overlapping longitudinal interval (supporting reversed segment orientation!),
             preserving exact P-to-N spacing G with zero crossing and ~0 intra-pair skew.
    """
    cfg = cfg or MeanderConfig()
    s1_dict: dict[str, Any] | None = None
    if not skip_stage1:
        s1 = tune_equal_length_group(doc, diff_pair_name, cfg=cfg)
        s1_dict = s1.to_dict()

    rep = analyze_board(doc)
    layer_velocities = extract_layer_velocities(doc)
    dp = next((d for d in rep.differential_pairs if d.group_name == diff_pair_name), None)
    if dp is None or len(dp.members) != 2:
        raise ValueError(f"Differential pair '{diff_pair_name}' must have exactly 2 nets")

    net_p, net_n = dp.members[0].net_name, dp.members[1].net_name
    cur_len = dp.max_length_mil
    cur_tof = max(m.tof_ps for m in dp.members)
    use_delay = target_tof_ps is not None and cfg.mode.lower() == "delay"

    if use_delay:
        rem_ps = target_tof_ps - cur_tof
        if rem_ps <= cfg.target_group_skew_ps:
            return {
                "diff_pair": diff_pair_name,
                "stage1_intra_pair": s1_dict,
                "coupled_added_mil": 0.0,
                "after_length_mil": round(cur_len, 3),
                "after_intra_pair_skew_mil": round(dp.skew_mil, 3),
                "min_pair_center_gap_mil": None,
                "status": "MATCHED",
            }
    else:
        deficit_initial = target_length_mil - cur_len
        if deficit_initial <= cfg.target_group_skew_mil:
            return {
                "diff_pair": diff_pair_name,
                "stage1_intra_pair": s1_dict,
                "coupled_added_mil": 0.0,
                "after_length_mil": round(cur_len, 3),
                "after_intra_pair_skew_mil": round(dp.skew_mil, 3),
                "min_pair_center_gap_mil": None,
                "status": "MATCHED",
            }

    runs = _find_coupled_segment_runs(doc, net_p, net_n, cfg)
    if not runs:
        return {
            "diff_pair": diff_pair_name,
            "stage1_intra_pair": s1_dict,
            "coupled_added_mil": 0.0,
            "after_length_mil": round(cur_len, 3),
            "after_intra_pair_skew_mil": round(dp.skew_mil, 3),
            "min_pair_center_gap_mil": None,
            "status": "NO_COUPLED_RUN_FOUND",
        }

    ref_ctx = _RefPlaneContext.from_doc(doc)
    obstacles = build_obstacle_index(doc)
    total_added = 0.0
    total_added_ps = 0.0
    worst_min_sep: float | None = None
    used_p_ids: set[str] = set()
    used_n_ids: set[str] = set()

    for rp, rn, ov_lo, ov_hi, pair_gap in runs:
        if rp.id in used_p_ids or rn.id in used_n_ids:
            continue

        layer_id = int(rp.body.get("layerId", 1))
        vel = layer_velocities.get(
            layer_id, DEFAULT_MICROSTRIP_MIL_PER_PS if layer_id in (1, 2) else DEFAULT_STRIPLINE_MIL_PER_PS
        )
        if use_delay:
            assert target_tof_ps is not None
            rem_ps_now = target_tof_ps - (cur_tof + total_added_ps)
            if rem_ps_now <= cfg.target_group_skew_ps * 0.5:
                break
            deficit = rem_ps_now * vel
        else:
            deficit = target_length_mil - (cur_len + total_added)
            if deficit <= cfg.target_group_skew_mil * 0.5:
                break

        width = max(float(rp.body.get("width", 5.0)), float(rn.body.get("width", 5.0)))
        min_gap = max(cfg.min_self_gap_ratio * width, width + cfg.min_clearance_mil)
        min_c = (2.0 - SQRT2) * pair_gap + 0.8
        # Ensure inner lobe vertical legs satisfy >= min_gap AND outer miters stay non-degenerate
        lobe_span = max(min_gap + 2.0 * min_c, 4.5 * min_c, 6.0 * width)
        eff_gap = max(min_gap, 2.0 * pair_gap + 2.0)
        d = TAN_22_5 * pair_gap
        eff_span = lobe_span + 2.0 * d

        margin = max(cfg.end_margin_mil, d + 2.0)
        s_win_lo = ov_lo + margin
        s_win_hi = ov_hi - margin
        usable = s_win_hi - s_win_lo
        if usable < eff_span:
            continue

        max_lobes = max(1, int((usable + eff_gap) // (eff_span + eff_gap)))
        # Even lobe counts alternate inner/outer symmetrically; also include 1 for compact small deficits
        even_lobes = [n for n in range(2, max_lobes + 1, 2)]
        lobe_candidates = even_lobes + ([1] if 1 not in even_lobes else [])
        # Put 1 first if 2 lobes at minimum amplitude would overshoot deficit
        h_min_c = max(2.15 * min_c, 1.0)
        dl_min_1 = 2.0 * h_min_c - 4.0 * (2.0 - SQRT2) * min_c
        if deficit < 2.0 * dl_min_1 and 1 in lobe_candidates:
            lobe_candidates = [1] + [n for n in lobe_candidates if n != 1]

        chain_r = width + cfg.min_clearance_mil + 0.5
        inc_p = _incident_same_net_segments(doc, rp, chain_radius=chain_r)
        inc_n = _incident_same_net_segments(doc, rn, chain_radius=chain_r)
        ignore_for_p = {rp.id, rn.id} | {inc.record_id for inc in inc_p} | {inc.record_id for inc in inc_n}
        ignore_for_n = ignore_for_p
        orig_len_p = math.hypot(rp.body["endX"] - rp.body["startX"], rp.body["endY"] - rp.body["startY"])
        orig_unc_p = ref_ctx.polyline_uncovered_mil(
            [(float(rp.body["startX"]), float(rp.body["startY"])), (float(rp.body["endX"]), float(rp.body["endY"]))],
            layer_id,
        )
        orig_unc_n = ref_ctx.polyline_uncovered_mil(
            [(float(rn.body["startX"]), float(rn.body["startY"])), (float(rn.body["endX"]), float(rn.body["endY"]))],
            layer_id,
        )

        chosen: tuple[list[tuple[float, float]], list[tuple[float, float]], float, float, float] | None = None

        def _try_coupled(
            num_lobes: int,
            h_val: float,
            side: float,
            s_start: float,
        ) -> tuple[bool, list[tuple[float, float]], list[tuple[float, float]], float, float, float]:
            try:
                pts_p, pts_n = _generate_concentric_coupled_pair(
                    float(rp.body["startX"]), float(rp.body["startY"]),
                    float(rp.body["endX"]), float(rp.body["endY"]),
                    float(rn.body["startX"]), float(rn.body["startY"]),
                    float(rn.body["endX"]), float(rn.body["endY"]),
                    num_lobes, h_val, lobe_span, eff_gap, min_c, side,
                    alternate=(num_lobes % 2 == 0), s_start_override=s_start,
                )
            except ValueError:
                return False, [], [], 0.0, 0.0, 0.0

            min_sep = _pair_min_separation(pts_p, pts_n)
            if min_sep < pair_gap - 0.5:
                return False, [], [], 0.0, min_sep, 0.0

            ok_p, _ = _polyline_is_clear(
                pts_p, layer_id, width * 0.5, cfg.min_clearance_mil, net_p,
                ignore_for_p, obstacles, incident_segs=inc_p, end_guard_radius=cfg.end_margin_mil,
            )
            if not ok_p:
                return False, [], [], 0.0, min_sep, 0.0
            ok_n, _ = _polyline_is_clear(
                pts_n, layer_id, width * 0.5, cfg.min_clearance_mil, net_n,
                ignore_for_n, obstacles, incident_segs=inc_n, end_guard_radius=cfg.end_margin_mil,
            )
            if not ok_n:
                return False, [], [], 0.0, min_sep, 0.0

            added_p = _polyline_length(pts_p) - orig_len_p
            if added_p <= 0.1 or abs(added_p - deficit) >= deficit - 1e-6:
                return False, [], [], added_p, min_sep, 0.0

            extra_unc = (
                max(0.0, ref_ctx.polyline_uncovered_mil(pts_p, layer_id) - orig_unc_p)
                + max(0.0, ref_ctx.polyline_uncovered_mil(pts_n, layer_id) - orig_unc_n)
            )
            return True, pts_p, pts_n, added_p, min_sep, extra_unc

        for num_lobes in lobe_candidates:
            total_span = num_lobes * eff_span + max(0, num_lobes - 1) * eff_gap
            if total_span > usable + 1e-6:
                continue
            h_ideal = 0.5 * ((deficit / num_lobes) + 4.0 * (2.0 - SQRT2) * min_c)
            if h_ideal > cfg.max_amplitude_mil * 1.05 and num_lobes != lobe_candidates[-1]:
                continue
            h_hi = min(cfg.max_amplitude_mil, max(h_min_c, h_ideal))
            s_center = s_win_lo + 0.5 * (usable - total_span) + d
            s_positions = [s_center]
            if usable - total_span > 40.0:
                s_positions.extend([s_win_lo + d, s_win_hi - total_span + d])

            for s_start in s_positions:
                for side in (1.0, -1.0):
                    ok, pts_p, pts_n, added_p, min_sep, extra_unc = _try_coupled(num_lobes, h_hi, side, s_start)
                    if ok:
                        if chosen is None or (
                            (extra_unc <= 1.0 and chosen[4] > 1.0)
                            or ((extra_unc <= 1.0) == (chosen[4] <= 1.0) and abs(added_p - deficit) < abs(chosen[2] - deficit))
                        ):
                            chosen = (pts_p, pts_n, added_p, min_sep, extra_unc)
                        if extra_unc <= 1.0 and abs(added_p - deficit) <= 1.0:
                            break
                    else:
                        # Binary search collision-free amplitude in [h_min_c, h_hi]
                        lo, hi = h_min_c, h_hi
                        for _ in range(8):
                            mid = 0.5 * (lo + hi)
                            c_ok, cp, cn, c_add, c_sep, c_extra = _try_coupled(num_lobes, mid, side, s_start)
                            if c_ok and c_extra <= 1.0:
                                if chosen is None or (
                                    chosen[4] > 1.0 or abs(c_add - deficit) < abs(chosen[2] - deficit)
                                ):
                                    chosen = (cp, cn, c_add, c_sep, c_extra)
                                lo = mid
                            else:
                                hi = mid
                if chosen is not None and chosen[4] <= 1.0 and abs(chosen[2] - deficit) <= 1.0:
                    break
            if chosen is not None and chosen[4] <= 1.0 and abs(chosen[2] - deficit) <= 1.0:
                break

        if chosen is not None:
            pts_p, pts_n, added, min_sep, _ = chosen
            _write_polyline_replacement(doc, rp, pts_p)
            _write_polyline_replacement(doc, rn, pts_n)
            used_p_ids.add(rp.id)
            used_n_ids.add(rn.id)
            obstacles = build_obstacle_index(doc)
            total_added += added
            total_added_ps += added / vel
            worst_min_sep = min_sep if worst_min_sep is None else min(worst_min_sep, min_sep)

    after_rep = analyze_board(doc)
    after_dp = next(d for d in after_rep.differential_pairs if d.group_name == diff_pair_name)
    if use_delay:
        assert target_tof_ps is not None
        after_tof = max(m.tof_ps for m in after_dp.members)
        is_matched = abs(after_tof - target_tof_ps) <= cfg.target_group_skew_ps
    else:
        is_matched = abs(after_dp.max_length_mil - target_length_mil) <= cfg.target_group_skew_mil

    return {
        "diff_pair": diff_pair_name,
        "stage1_intra_pair": s1_dict,
        "coupled_added_mil": round(total_added, 3),
        "after_length_mil": round(after_dp.max_length_mil, 3),
        "after_intra_pair_skew_mil": round(after_dp.skew_mil, 3),
        "min_pair_center_gap_mil": round(worst_min_sep, 3) if worst_min_sep is not None else None,
        "status": "MATCHED" if is_matched else "PARTIAL_SPACE_LIMITED",
    }


def tune_equal_length_group(
    doc: EpcbDocument,
    group_name: str,
    cfg: MeanderConfig | None = None,
) -> TuningSummary:
    """Tune all unlocked nets in an equal-length group (or differential pair) in-place.

    P0 #2 upgrade:
    - When tuning an equal-length group containing differential pairs, automatically detects
      each member differential pair -> first performs compact end-local intra-pair phase
      matching (`<= target_diff_skew_mil`), then invokes `tune_coupled_diff_pair` to match
      the pair together in concentric lockstep to the group target (preserving P/N coupling!).
    - When tuning a standalone differential pair, places compact phase-matching bumps near
      an end of the run to preserve a long straight coupled corridor.
    - Supports `cfg.mode == "length"` (mil) and `cfg.mode == "delay"` (ps via LAYER_PHYS).
    """
    cfg = cfg or MeanderConfig()
    before_report = analyze_board(doc)
    layer_velocities = extract_layer_velocities(doc)

    target_group = next(
        (g for g in before_report.equal_length_groups if g.group_name == group_name),
        None,
    )
    if target_group is None:
        target_group = next(
            (g for g in before_report.differential_pairs if g.group_name == group_name),
            None,
        )
    if target_group is None:
        raise ValueError(f"Group or differential pair '{group_name}' not found")

    is_delay_mode = cfg.mode.lower() == "delay"
    target_len = target_group.max_length_mil
    target_tof = max(m.tof_ps for m in target_group.members)
    tolerance_mil = (
        cfg.target_diff_skew_mil
        if target_group.kind == "differential_pair"
        else cfg.target_group_skew_mil
    )

    ref_ctx = _RefPlaneContext.from_doc(doc)
    obstacles = build_obstacle_index(doc)
    outcomes_by_net: dict[str, NetTuningOutcome] = {}
    handled_nets: set[str] = set()

    # P0 #2: Detect member differential pairs inside an equal-length group and tune them as coupled units!
    if target_group.kind == "equal_length_group":
        member_names = {m.net_name for m in target_group.members}
        before_by_net = {m.net_name: m for m in target_group.members}

        for dp in before_report.differential_pairs:
            if len(dp.members) != 2:
                continue
            dp_nets = {m.net_name for m in dp.members}
            if not dp_nets.issubset(member_names):
                continue

            # Stage 1: Compact local intra-pair phase match on shorter partner (prefer_end=True)
            dp_max_len = dp.max_length_mil
            dp_max_tof = max(m.tof_ps for m in dp.members)
            stage1_segs: dict[str, int] = {m.net_name: 0 for m in dp.members}
            for dm in dp.members:
                needs_intra = (
                    (dp_max_tof - dm.tof_ps) > cfg.target_group_skew_ps * 0.5
                    if is_delay_mode
                    else (dp_max_len - dm.total_length_mil) > cfg.target_diff_skew_mil
                )
                if needs_intra:
                    out_s1, obstacles = _tune_single_ended_net(
                        doc,
                        dm.net_name,
                        dm.total_length_mil,
                        dm.tof_ps,
                        dp_max_len,
                        dp_max_tof,
                        cfg,
                        layer_velocities,
                        obstacles,
                        ref_ctx,
                        tolerance_mil=cfg.target_diff_skew_mil,
                        is_delay_mode=is_delay_mode,
                        prefer_end=True,
                    )
                    stage1_segs[dm.net_name] = out_s1.segments_tuned

            # Stage 2: Concentric coupled lockstep tuning to match the pair together to the group target!
            coupled_res = tune_coupled_diff_pair(
                doc,
                dp.group_name,
                target_length_mil=target_len,
                cfg=cfg,
                skip_stage1=True,
                target_tof_ps=target_tof if is_delay_mode else None,
            )
            obstacles = build_obstacle_index(doc)

            if coupled_res.get("status") == "NO_COUPLED_RUN_FOUND":
                # Fallback ONLY if pair had zero parallel coupled segments to begin with
                continue

            post_dp_rep = analyze_board(doc)
            ref_vel = DEFAULT_MICROSTRIP_MIL_PER_PS
            for dm in dp.members:
                orig = before_by_net[dm.net_name]
                cur = post_dp_rep.net_stats[dm.net_name]
                added = cur.total_length_mil - orig.total_length_mil
                if is_delay_mode:
                    err_ps = abs(cur.tof_ps - target_tof)
                    err_mil = err_ps * ref_vel
                    matched = err_ps <= cfg.target_group_skew_ps
                    rep_tgt = cur.total_length_mil + (target_tof - cur.tof_ps) * ref_vel
                else:
                    err_mil = abs(cur.total_length_mil - target_len)
                    matched = err_mil <= tolerance_mil
                    rep_tgt = target_len
                coupled_added = float(coupled_res.get("coupled_added_mil") or 0.0)
                seg_cnt = stage1_segs[dm.net_name] + (1 if coupled_added > 0.1 else 0)
                outcomes_by_net[dm.net_name] = NetTuningOutcome(
                    net_name=dm.net_name,
                    before_length_mil=orig.total_length_mil,
                    target_length_mil=rep_tgt,
                    after_length_mil=cur.total_length_mil,
                    added_length_mil=added,
                    remaining_shortfall_mil=err_mil,
                    segments_tuned=seg_cnt,
                    status="MATCHED" if matched else "PARTIAL_SPACE_LIMITED",
                    diagnostics=(
                        [f"Coupled concentric diff-pair match ({dp.group_name}, gap={coupled_res.get('min_pair_center_gap_mil')} mil)"]
                        if coupled_added > 0.1
                        else []
                    ),
                )
                handled_nets.add(dm.net_name)

    # Tune remaining single-ended nets (or shorter partner of a standalone differential pair)
    prefer_end_single = target_group.kind == "differential_pair"
    for member in target_group.members:
        if member.net_name in handled_nets:
            continue
        out, obstacles = _tune_single_ended_net(
            doc,
            member.net_name,
            member.total_length_mil,
            member.tof_ps,
            target_len,
            target_tof,
            cfg,
            layer_velocities,
            obstacles,
            ref_ctx,
            tolerance_mil=tolerance_mil,
            is_delay_mode=is_delay_mode,
            prefer_end=prefer_end_single,
        )
        outcomes_by_net[member.net_name] = out

    # Preserve original member ordering in summary outcomes
    outcomes = [outcomes_by_net[m.net_name] for m in target_group.members]

    after_report = analyze_board(doc)
    after_grp = next(
        (
            g
            for g in (after_report.equal_length_groups + after_report.differential_pairs)
            if g.group_name == group_name
        ),
        None,
    )
    after_skew = after_grp.skew_mil if after_grp else 0.0
    after_skew_ps = after_grp.skew_ps if after_grp else 0.0

    return TuningSummary(
        group_name=group_name,
        mode=cfg.mode,
        target_length_mil=target_len,
        before_skew_mil=target_group.skew_mil,
        after_skew_mil=after_skew,
        before_skew_ps=target_group.skew_ps,
        after_skew_ps=after_skew_ps,
        outcomes=outcomes,
    )


def tune_all_groups(
    doc: EpcbDocument,
    cfg: MeanderConfig | None = None,
) -> list[TuningSummary]:
    """Batch-tune all equal-length groups and standalone differential pairs without double-tuning.

    Equal-length groups are tuned first (automatically matching any member differential pairs
    via Stage 1 compact intra-pair match + Stage 2 concentric coupled lockstep meander),
    followed by any standalone differential pairs not belonging to an equal-length group.
    """
    cfg = cfg or MeanderConfig()
    rep = analyze_board(doc)

    covered_diff_pairs: set[str] = set()
    summaries: list[TuningSummary] = []

    for grp in rep.equal_length_groups:
        member_names = {m.net_name for m in grp.members}
        for dp in rep.differential_pairs:
            if {m.net_name for m in dp.members}.issubset(member_names):
                covered_diff_pairs.add(dp.group_name)
        summaries.append(tune_equal_length_group(doc, grp.group_name, cfg=cfg))

    for dp in rep.differential_pairs:
        if dp.group_name in covered_diff_pairs:
            continue
        summaries.append(tune_equal_length_group(doc, dp.group_name, cfg=cfg))

    return summaries


def tune_group_two_stage(
    doc: EpcbDocument,
    group_name: str,
    cfg: MeanderConfig | None = None,
) -> dict[str, Any]:
    """Two-stage high-speed tuning (delegates to diff-pair-aware coupled `tune_equal_length_group`)."""
    cfg = cfg or MeanderConfig()
    initial = analyze_board(doc)
    grp = next((g for g in initial.equal_length_groups if g.group_name == group_name), None)

    stage1_summaries: list[dict[str, Any]] = []
    if grp is not None:
        member_names = {m.net_name for m in grp.members}
        for dp in initial.differential_pairs:
            dp_nets = {m.net_name for m in dp.members}
            if dp_nets.issubset(member_names) and dp.skew_mil > cfg.target_diff_skew_mil:
                s1 = tune_equal_length_group(doc, dp.group_name, cfg=cfg)
                stage1_summaries.append(s1.to_dict())

    stage2 = tune_equal_length_group(doc, group_name, cfg=cfg)
    return {
        "group_name": group_name,
        "stage1_diff_pairs": stage1_summaries,
        "stage2_group": stage2.to_dict(),
    }
