"""Deterministic obstacle-avoiding 45-degree meander & skew optimizer."""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any

from tracetune.analyzer import analyze_board
from tracetune.codec import EpcbDocument, EpcbRecord
from tracetune.geometry import SpatialObstacleIndex, build_obstacle_index

SQRT2 = math.sqrt(2.0)


@dataclass
class MeanderConfig:
    """Physical and geometric constraints for 45-degree meander generation."""

    target_group_skew_mil: float = 5.0
    target_diff_skew_mil: float = 2.0
    min_clearance_mil: float = 6.0
    min_self_gap_ratio: float = 3.0  # 3W spacing between adjacent meander legs
    max_amplitude_mil: float = 80.0
    end_margin_mil: float = 15.0  # Keep straight lead-in/out near pads/corners
    chamfer_ratio: float = 0.25  # Corner chamfer as fraction of lobe amplitude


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

    def to_dict(self) -> dict[str, Any]:
        return {
            "group_name": self.group_name,
            "target_length_mil": round(self.target_length_mil, 3),
            "before_skew_mil": round(self.before_skew_mil, 3),
            "after_skew_mil": round(self.after_skew_mil, 3),
            "outcomes": [o.to_dict() for o in self.outcomes],
        }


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
    side: float,  # +1.0 or -1.0 (alternating or single-side)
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

    def pt(s: float, n: float) -> tuple[float, float]:
        return (round(x1 + s * tx + n * nx, 4), round(y1 + s * ty + n * ny, 4))

    c = min(chamfer, amplitude * 0.45, lobe_span * 0.24)
    w_top = max(0.0, lobe_span - 4.0 * c)

    pts: list[tuple[float, float]] = [(round(x1, 4), round(y1, 4))]
    cur_s = s_start
    for k in range(num_lobes):
        sgn = side * ((-1.0) ** k) if alternate else side
        h = amplitude * sgn
        hc = c * sgn
        pts.append(pt(cur_s, 0.0))
        pts.append(pt(cur_s + c, hc))
        if abs(amplitude - 2.0 * c) > 1e-4:
            pts.append(pt(cur_s + c, h - hc))
        pts.append(pt(cur_s + 2.0 * c, h))
        if w_top > 1e-4:
            pts.append(pt(cur_s + 2.0 * c + w_top, h))
        if abs(amplitude - 2.0 * c) > 1e-4:
            pts.append(pt(cur_s + 3.0 * c + w_top, h - hc))
        pts.append(pt(cur_s + 3.0 * c + w_top, hc))
        pts.append(pt(cur_s + 4.0 * c + w_top, 0.0))
        cur_s += lobe_span + gap_between_lobes

    pts.append((round(x2, 4), round(y2, 4)))

    # Deduplicate consecutive identical points
    cleaned: list[tuple[float, float]] = [pts[0]]
    for p in pts[1:]:
        if math.hypot(p[0] - cleaned[-1][0], p[1] - cleaned[-1][1]) > 1e-4:
            cleaned.append(p)
    return cleaned


def _polyline_length(pts: list[tuple[float, float]]) -> float:
    return sum(
        math.hypot(pts[i + 1][0] - pts[i][0], pts[i + 1][1] - pts[i][1])
        for i in range(len(pts) - 1)
    )


def _polyline_is_clear(
    pts: list[tuple[float, float]],
    layer_id: int,
    half_width: float,
    min_clearance: float,
    net_name: str,
    orig_record_id: str,
    obstacles: SpatialObstacleIndex,
) -> tuple[bool, str | None]:
    for i in range(len(pts) - 1):
        ok, reason = obstacles.check_segment_clearance(
            pts[i][0],
            pts[i][1],
            pts[i + 1][0],
            pts[i + 1][1],
            layer_id=layer_id,
            half_width=half_width,
            min_clearance=min_clearance,
            ignore_net=net_name,
            ignore_record_ids={orig_record_id},
        )
        if not ok:
            return False, reason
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
    orig_record_id: str,
    obstacles: SpatialObstacleIndex,
    end_margin: float,
    probe_height: float = 25.0,
    step: float = 15.0,
) -> list[tuple[float, float]]:
    """Scan along a segment to discover unobstructed sub-intervals [s_a, s_b] away from vias/traces."""
    dx, dy = x2 - x1, y2 - y1
    seg_len = math.hypot(dx, dy)
    tx, ty = dx / seg_len, dy / seg_len
    nx, ny = -ty, tx

    s_min = end_margin
    s_max = seg_len - end_margin
    if s_max <= s_min:
        return []

    windows: list[tuple[float, float]] = [(s_min, s_max)]
    cur_start: float | None = None
    s = s_min
    while s <= s_max + 1e-6:
        px, py = x1 + s * tx, y1 + s * ty
        ok_pos, _ = obstacles.check_segment_clearance(
            px, py, px + probe_height * nx, py + probe_height * ny,
            layer_id=layer_id, half_width=half_width, min_clearance=min_clearance,
            ignore_net=net_name, ignore_record_ids={orig_record_id},
        )
        ok_neg, _ = obstacles.check_segment_clearance(
            px, py, px - probe_height * nx, py - probe_height * ny,
            layer_id=layer_id, half_width=half_width, min_clearance=min_clearance,
            ignore_net=net_name, ignore_record_ids={orig_record_id},
        )
        if ok_pos or ok_neg:
            if cur_start is None:
                cur_start = s
        else:
            if cur_start is not None and (s - cur_start) >= 20.0:
                windows.append((cur_start, s - step))
            cur_start = None
        s += step
    if cur_start is not None and (s_max - cur_start) >= 20.0:
        windows.append((cur_start, s_max))

    # Deduplicate and sort largest sub-window first
    unique = list(dict.fromkeys((round(a, 2), round(b, 2)) for a, b in windows if b > a))
    unique.sort(key=lambda w: w[1] - w[0], reverse=True)
    return unique


def _plan_segment_meander(
    rec: EpcbRecord,
    needed_mil: float,
    cfg: MeanderConfig,
    obstacles: SpatialObstacleIndex,
) -> tuple[list[tuple[float, float]] | None, float, str | None]:
    """Find best collision-free 45-degree meander for a single LINE record across open sub-windows."""
    body = rec.body
    x1, y1 = float(body["startX"]), float(body["startY"])
    x2, y2 = float(body["endX"]), float(body["endY"])
    width = float(body.get("width", 5.0))
    layer_id = int(body.get("layerId", 1))
    net_name = str(body.get("netName") or "")

    seg_len = math.hypot(x2 - x1, y2 - y1)
    min_gap = max(cfg.min_self_gap_ratio * width, width + cfg.min_clearance_mil)
    lobe_span = max(min_gap, 4.0 * width)
    if seg_len - 2.0 * cfg.end_margin_mil < lobe_span:
        return None, 0.0, f"Segment {rec.id} too short ({seg_len:.1f} mil)"

    windows = _find_open_windows(
        x1, y1, x2, y2, layer_id, width * 0.5, cfg.min_clearance_mil,
        net_name, rec.id, obstacles, cfg.end_margin_mil,
    )

    best_pts: list[tuple[float, float]] | None = None
    best_added = 0.0
    last_blocker: str | None = None

    for win_a, win_b in windows:
        usable = win_b - win_a
        if usable < lobe_span:
            continue
        max_lobes = max(1, int((usable + min_gap) // (lobe_span + min_gap)))

        for alternate in (True, False):
            for side in (1.0, -1.0):
                for num_lobes in range(max_lobes, 0, -1):
                    total_span = num_lobes * lobe_span + max(0, num_lobes - 1) * min_gap
                    s_start = win_a + 0.5 * (usable - total_span)
                    c_est = min(lobe_span * 0.2, 1.5 * width)
                    per_lobe = needed_mil / num_lobes
                    h_ideal = 0.5 * (per_lobe + 4.0 * (2.0 - SQRT2) * c_est)
                    h_hi = min(cfg.max_amplitude_mil, max(2.2 * c_est, h_ideal))
                    h_lo = max(2.2 * c_est, width * 1.5)
                    if h_hi < h_lo:
                        continue

                    pts = _generate_45deg_meander_points(
                        x1, y1, x2, y2, num_lobes, h_hi, lobe_span, min_gap, c_est, side, alternate,
                        s_start_override=s_start,
                    )
                    ok, reason = _polyline_is_clear(
                        pts, layer_id, width * 0.5, cfg.min_clearance_mil, net_name, rec.id, obstacles
                    )
                    if ok:
                        added = _polyline_length(pts) - seg_len
                        if best_pts is None or abs(added - needed_mil) < abs(best_added - needed_mil):
                            best_pts, best_added = pts, added
                        if abs(added - needed_mil) <= 0.5:
                            return best_pts, best_added, None
                    else:
                        last_blocker = reason
                        lo, hi = h_lo, h_hi
                        found_pts = None
                        found_added = 0.0
                        for _ in range(10):
                            mid = 0.5 * (lo + hi)
                            cand = _generate_45deg_meander_points(
                                x1, y1, x2, y2, num_lobes, mid, lobe_span, min_gap,
                                min(c_est, mid * 0.4), side, alternate, s_start_override=s_start,
                            )
                            c_ok, _ = _polyline_is_clear(
                                cand, layer_id, width * 0.5, cfg.min_clearance_mil, net_name, rec.id, obstacles
                            )
                            if c_ok:
                                found_pts = cand
                                found_added = _polyline_length(cand) - seg_len
                                lo = mid
                            else:
                                hi = mid
                        if found_pts is not None and found_added > best_added:
                            best_pts, best_added = found_pts, found_added

    return best_pts, best_added, last_blocker


def tune_equal_length_group(
    doc: EpcbDocument,
    group_name: str,
    cfg: MeanderConfig | None = None,
) -> TuningSummary:
    """Tune all unlocked nets in an equal-length group (or differential pair) in-place."""
    cfg = cfg or MeanderConfig()
    before_report = analyze_board(doc)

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

    target_len = target_group.max_length_mil
    tolerance = (
        cfg.target_diff_skew_mil
        if target_group.kind == "differential_pair"
        else cfg.target_group_skew_mil
    )

    obstacles = build_obstacle_index(doc)
    outcomes: list[NetTuningOutcome] = []

    for member in target_group.members:
        deficit = target_len - member.total_length_mil
        if deficit <= tolerance:
            outcomes.append(
                NetTuningOutcome(
                    net_name=member.net_name,
                    before_length_mil=member.total_length_mil,
                    target_length_mil=target_len,
                    after_length_mil=member.total_length_mil,
                    added_length_mil=0.0,
                    remaining_shortfall_mil=max(0.0, deficit),
                    segments_tuned=0,
                    status="MATCHED",
                )
            )
            continue

        # Candidate unlocked LINE records sorted longest-first
        cand_recs = [
            r
            for r in doc.iter_pcb_records("LINE")
            if str(r.body.get("netName") or "") == member.net_name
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
            outcomes.append(
                NetTuningOutcome(
                    net_name=member.net_name,
                    before_length_mil=member.total_length_mil,
                    target_length_mil=target_len,
                    after_length_mil=member.total_length_mil,
                    added_length_mil=0.0,
                    remaining_shortfall_mil=deficit,
                    segments_tuned=0,
                    status="LOCKED_OR_NO_RUN",
                    diagnostics=["All trace segments are locked or no routable segments found"],
                )
            )
            continue

        remaining = deficit
        total_added = 0.0
        tuned_count = 0
        diags: list[str] = []

        for rec in cand_recs:
            if remaining <= tolerance * 0.5:
                break
            pts, added, blocker = _plan_segment_meander(rec, remaining, cfg, obstacles)
            if pts is None or added <= 0.1:
                if blocker:
                    diags.append(f"Segment {rec.id} blocked by {blocker}")
                continue

            # Replace original LINE with new contiguous chain of LINE records
            new_recs: list[EpcbRecord] = []
            for i in range(len(pts) - 1):
                new_body = dict(rec.body)
                new_body["startX"] = pts[i][0]
                new_body["startY"] = pts[i][1]
                new_body["endX"] = pts[i + 1][0]
                new_body["endY"] = pts[i + 1][1]
                new_recs.append(
                    EpcbRecord(
                        type="LINE",
                        ticket=doc.next_ticket() + i,
                        id=doc.generate_id(),
                        body=new_body,
                        dirty=True,
                    )
                )
            doc.replace_pcb_record(rec.id, new_recs)
            # Refresh obstacle index so subsequent nets avoid our newly placed meanders
            obstacles = build_obstacle_index(doc)
            total_added += added
            remaining = max(0.0, deficit - total_added)
            tuned_count += 1

        after_len = member.total_length_mil + total_added
        status = "MATCHED" if remaining <= tolerance else "PARTIAL_SPACE_LIMITED"
        outcomes.append(
            NetTuningOutcome(
                net_name=member.net_name,
                before_length_mil=member.total_length_mil,
                target_length_mil=target_len,
                after_length_mil=after_len,
                added_length_mil=total_added,
                remaining_shortfall_mil=remaining,
                segments_tuned=tuned_count,
                status=status,
                diagnostics=diags,
            )
        )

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

    return TuningSummary(
        group_name=group_name,
        target_length_mil=target_len,
        before_skew_mil=target_group.skew_mil,
        after_skew_mil=after_skew,
        outcomes=outcomes,
    )


def tune_coupled_diff_pair(
    doc: EpcbDocument,
    diff_pair_name: str,
    target_length_mil: float,
    cfg: MeanderConfig | None = None,
) -> dict[str, Any]:
    """Synchronized coupled differential-pair length tuning preserving P/N spacing.

    Stage 1: Match intra-pair skew (P vs N) to within `cfg.target_diff_skew_mil`.
    Stage 2: Shift parallel coupled P & N segments in lockstep with identical 45-deg
             meander geometry so both legs reach `target_length_mil` while staying coupled.
    """
    cfg = cfg or MeanderConfig()
    # Stage 1: ensure P and N are phase-matched first
    s1 = tune_equal_length_group(doc, diff_pair_name, cfg=cfg)
    rep = analyze_board(doc)
    dp = next((d for d in rep.differential_pairs if d.group_name == diff_pair_name), None)
    if dp is None or len(dp.members) != 2:
        raise ValueError(f"Differential pair '{diff_pair_name}' must have exactly 2 nets")

    net_p, net_n = dp.members[0].net_name, dp.members[1].net_name
    cur_len = dp.max_length_mil
    deficit = target_length_mil - cur_len
    if deficit <= cfg.target_group_skew_mil:
        return {
            "diff_pair": diff_pair_name,
            "stage1_intra_pair": s1.to_dict(),
            "coupled_added_mil": 0.0,
            "after_length_mil": round(cur_len, 3),
            "status": "MATCHED",
        }

    # Find longest parallel coupled (rec_p, rec_n) pair on same layer
    recs_p = [
        r for r in doc.iter_pcb_records("LINE")
        if str(r.body.get("netName") or "") == net_p and not bool(r.body.get("locked", False))
    ]
    recs_n = [
        r for r in doc.iter_pcb_records("LINE")
        if str(r.body.get("netName") or "") == net_n and not bool(r.body.get("locked", False))
    ]

    best_pair: tuple[EpcbRecord, EpcbRecord, float] | None = None
    for rp in recs_p:
        lp = math.hypot(rp.body["endX"] - rp.body["startX"], rp.body["endY"] - rp.body["startY"])
        w = float(rp.body.get("width", 5.0))
        for rn in recs_n:
            if int(rp.body.get("layerId", 1)) != int(rn.body.get("layerId", 1)):
                continue
            ln = math.hypot(rn.body["endX"] - rn.body["startX"], rn.body["endY"] - rn.body["startY"])
            # Check center-to-center spacing at midpoints
            mxp = 0.5 * (rp.body["startX"] + rp.body["endX"])
            myp = 0.5 * (rp.body["startY"] + rp.body["endY"])
            mxn = 0.5 * (rn.body["startX"] + rn.body["endX"])
            myn = 0.5 * (rn.body["startY"] + rn.body["endY"])
            gap = math.hypot(mxp - mxn, myp - myn)
            if gap <= 4.0 * w:
                common_len = min(lp, ln)
                if best_pair is None or common_len > best_pair[2]:
                    best_pair = (rp, rn, common_len)

    if best_pair is None:
        return {
            "diff_pair": diff_pair_name,
            "stage1_intra_pair": s1.to_dict(),
            "coupled_added_mil": 0.0,
            "after_length_mil": round(cur_len, 3),
            "status": "NO_COUPLED_RUN_FOUND",
        }

    rp, rn, seg_len = best_pair
    width = float(rp.body.get("width", 5.0))
    layer_id = int(rp.body.get("layerId", 1))
    obstacles = build_obstacle_index(doc)
    pair_ids = {rp.id, rn.id}

    usable = seg_len - 2.0 * cfg.end_margin_mil
    min_gap = max(cfg.min_self_gap_ratio * width, width + cfg.min_clearance_mil) * 1.6
    lobe_span = max(min_gap, 5.0 * width)
    max_lobes = max(1, int((usable + min_gap) // (lobe_span + min_gap)))

    chosen: tuple[list[tuple[float, float]], list[tuple[float, float]], float] | None = None
    for side in (1.0, -1.0):
        for num_lobes in range(max_lobes, 0, -1):
            c_est = min(lobe_span * 0.2, 1.5 * width)
            h_ideal = 0.5 * ((deficit / num_lobes) + 4.0 * (2.0 - SQRT2) * c_est)
            h = min(cfg.max_amplitude_mil, max(2.2 * c_est, h_ideal))
            pts_p = _generate_45deg_meander_points(
                float(rp.body["startX"]), float(rp.body["startY"]),
                float(rp.body["endX"]), float(rp.body["endY"]),
                num_lobes, h, lobe_span, min_gap, c_est, side, alternate=False,
            )
            pts_n = _generate_45deg_meander_points(
                float(rn.body["startX"]), float(rn.body["startY"]),
                float(rn.body["endX"]), float(rn.body["endY"]),
                num_lobes, h, lobe_span, min_gap, c_est, side, alternate=False,
            )
            ok_p = all(
                obstacles.check_segment_clearance(
                    pts_p[i][0], pts_p[i][1], pts_p[i + 1][0], pts_p[i + 1][1],
                    layer_id=layer_id, half_width=width * 0.5, min_clearance=cfg.min_clearance_mil,
                    ignore_net=net_p, ignore_record_ids=pair_ids,
                )[0]
                for i in range(len(pts_p) - 1)
            )
            ok_n = all(
                obstacles.check_segment_clearance(
                    pts_n[i][0], pts_n[i][1], pts_n[i + 1][0], pts_n[i + 1][1],
                    layer_id=layer_id, half_width=width * 0.5, min_clearance=cfg.min_clearance_mil,
                    ignore_net=net_n, ignore_record_ids=pair_ids,
                )[0]
                for i in range(len(pts_n) - 1)
            )
            if ok_p and ok_n:
                added = _polyline_length(pts_p) - math.hypot(
                    rp.body["endX"] - rp.body["startX"], rp.body["endY"] - rp.body["startY"]
                )
                if chosen is None or abs(added - deficit) < abs(chosen[2] - deficit):
                    chosen = (pts_p, pts_n, added)
                if abs(added - deficit) <= 1.0:
                    break
        if chosen is not None and abs(chosen[2] - deficit) <= 1.0:
            break

    if chosen is None:
        return {
            "diff_pair": diff_pair_name,
            "stage1_intra_pair": s1.to_dict(),
            "coupled_added_mil": 0.0,
            "after_length_mil": round(cur_len, 3),
            "status": "PARTIAL_SPACE_LIMITED",
        }

    pts_p, pts_n, added = chosen
    for orig_rec, pts in ((rp, pts_p), (rn, pts_n)):
        new_recs: list[EpcbRecord] = []
        base_tk = doc.next_ticket()
        for i in range(len(pts) - 1):
            nb = dict(orig_rec.body)
            nb["startX"], nb["startY"] = pts[i][0], pts[i][1]
            nb["endX"], nb["endY"] = pts[i + 1][0], pts[i + 1][1]
            new_recs.append(
                EpcbRecord(type="LINE", ticket=base_tk + i, id=doc.generate_id(), body=nb, dirty=True)
            )
        doc.replace_pcb_record(orig_rec.id, new_recs)

    after_rep = analyze_board(doc)
    after_dp = next(d for d in after_rep.differential_pairs if d.group_name == diff_pair_name)
    return {
        "diff_pair": diff_pair_name,
        "stage1_intra_pair": s1.to_dict(),
        "coupled_added_mil": round(added, 3),
        "after_length_mil": round(after_dp.max_length_mil, 3),
        "after_intra_pair_skew_mil": round(after_dp.skew_mil, 3),
        "status": "MATCHED" if abs(after_dp.max_length_mil - target_length_mil) <= cfg.target_group_skew_mil else "PARTIAL_SPACE_LIMITED",
    }


def tune_group_two_stage(
    doc: EpcbDocument,
    group_name: str,
    cfg: MeanderConfig | None = None,
) -> dict[str, Any]:
    """Two-stage high-speed tuning:
    Stage 1: Intra-pair phase matching for every differential pair inside `group_name`.
    Stage 2: Inter-net equal-length group matching across the full group.
    """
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
