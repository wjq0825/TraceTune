"""Analytical PCB stackup impedance (IPC-2141 / Hammerstad-Jensen), insertion loss, and timing margin engine.

Reads official JLCEDA Pro `LAYER_PHYS` records:
- id: `["LAYER_PHYS", layerId]`
- thickness: stored as `mm * 10` (0.1 mm units -> converted to mil)
- permittivity: dielectric constant Dk (Er)
- lossTangent: dielectric loss tangent (tan delta)
- zIndex: physical stackup ordering
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from typing import Any

from tracetune.analyzer import (
    MIL_TO_MM,
    SPEED_OF_LIGHT_MIL_PER_PS,
    _extract_layer_phys_stackup,
    analyze_board,
    compute_arc_length,
    microstrip_effective_er,
)
from tracetune.codec import EpcbDocument
from tracetune.geometry import segment_distance

MM_TO_MIL = 1.0 / MIL_TO_MM  # 39.37007874 mil/mm


@dataclass(frozen=True)
class LayerStackupSpec:
    layer_id: int
    is_outer: bool
    dielectric_h_mil: float  # Height to nearest reference plane (mil)
    copper_t_mil: float      # Copper thickness (mil), default 1 oz = 1.378 mil
    er: float                # Dielectric constant (Dk)
    loss_tangent: float      # tan(delta)

    def to_dict(self) -> dict[str, Any]:
        return {
            "layer_id": self.layer_id,
            "topology": "microstrip" if self.is_outer else "stripline",
            "dielectric_h_mil": round(self.dielectric_h_mil, 3),
            "copper_t_mil": round(self.copper_t_mil, 3),
            "er": round(self.er, 3),
            "loss_tangent": round(self.loss_tangent, 4),
        }


@dataclass(frozen=True)
class ImpedanceResult:
    net_name: str
    layer_id: int
    topology: str  # "microstrip" | "stripline"
    width_mil: float
    z0_ohm: float
    target_z0_ohm: float
    deviation_pct: float
    eff_er: float
    velocity_mil_per_ps: float
    loss_db_per_inch: float
    within_spec: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "net_name": self.net_name,
            "layer_id": self.layer_id,
            "topology": self.topology,
            "width_mil": round(self.width_mil, 3),
            "z0_ohm": round(self.z0_ohm, 2),
            "target_z0_ohm": round(self.target_z0_ohm, 2),
            "deviation_pct": round(self.deviation_pct, 2),
            "eff_er": round(self.eff_er, 3),
            "velocity_mil_per_ps": round(self.velocity_mil_per_ps, 3),
            "loss_db_per_inch": round(self.loss_db_per_inch, 4),
            "within_spec": self.within_spec,
        }


@dataclass(frozen=True)
class DiffImpedanceResult:
    diff_pair: str
    members: tuple[str, str]
    layer_id: int
    topology: str  # "microstrip" | "stripline"
    width_mil: float
    edge_gap_mil: float
    center_gap_mil: float
    z0_ohm: float
    zdiff_ohm: float
    target_zdiff_ohm: float
    deviation_pct: float
    within_spec: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "diff_pair": self.diff_pair,
            "members": list(self.members),
            "layer_id": self.layer_id,
            "topology": self.topology,
            "width_mil": round(self.width_mil, 3),
            "edge_gap_mil": round(self.edge_gap_mil, 3),
            "center_gap_mil": round(self.center_gap_mil, 3),
            "z0_ohm": round(self.z0_ohm, 2),
            "zdiff_ohm": round(self.zdiff_ohm, 2),
            "target_zdiff_ohm": round(self.target_zdiff_ohm, 2),
            "deviation_pct": round(self.deviation_pct, 2),
            "within_spec": self.within_spec,
        }


def microstrip_z0(w_mil: float, h_mil: float, t_mil: float, er: float) -> tuple[float, float]:
    """IPC-2141 / Wheeler / Hammerstad-Jensen microstrip Z0 (ohms) and effective Er."""
    w = max(0.5, float(w_mil))
    h = max(0.5, float(h_mil))
    t = max(0.0, float(t_mil))
    if t > 1e-6:
        w_eff = max(
            0.5,
            w
            + (t / math.pi)
            * math.log(
                4.0
                * math.e
                / math.sqrt((t / h) ** 2 + (t / (w * math.pi + 1.1 * t * math.pi)) ** 2)
            ),
        )
    else:
        w_eff = w
    u = w_eff / h
    eeff = microstrip_effective_er(w, h, t, er)
    # IPC-2141 / Hammerstad form
    if u <= 1.0:
        z0 = (60.0 / math.sqrt(eeff)) * math.log(8.0 / u + 0.25 * u)
    else:
        z0 = (120.0 * math.pi) / (math.sqrt(eeff) * (u + 1.393 + 0.667 * math.log(u + 1.444)))
    return z0, eeff


def stripline_z0(w_mil: float, b_mil: float, t_mil: float, er: float) -> tuple[float, float]:
    """IPC-2141 symmetric stripline characteristic impedance Z0 (ohms) and Er.

    `b_mil` is total plane-to-plane dielectric spacing (~2 * h_mil).
    Formula: Z0 = (60 / sqrt(Er)) * ln((4 * b) / (0.67 * pi * (0.8 * W + T)))
    """
    denom = max(1e-6, 0.67 * math.pi * max(0.2, 0.8 * w_mil + t_mil))
    arg = max(1.05, (4.0 * max(0.5, b_mil)) / denom)
    z0 = (60.0 / math.sqrt(max(1.0, er))) * math.log(arg)
    return z0, er


def differential_zdiff(z0_ohm: float, edge_gap_mil: float, h_mil: float, is_outer: bool) -> float:
    """Edge-coupled differential impedance Zdiff (ohms) from single-ended Z0 and edge-to-edge gap S.

    - Microstrip (`is_outer=True`):  Zdiff = 2 * Z0 * (1 - 0.48  * exp(-0.96 * S / h))
    - Stripline  (`is_outer=False`): Zdiff = 2 * Z0 * (1 - 0.347 * exp(-2.9  * S / b)), where b = 2*h
    """
    if is_outer:
        ratio = max(0.05, edge_gap_mil / max(0.5, h_mil))
        k = 0.48 * math.exp(-0.96 * ratio)
    else:
        b_mil = 2.0 * max(0.5, h_mil)
        ratio = max(0.05, edge_gap_mil / b_mil)
        k = 0.347 * math.exp(-2.9 * ratio)
    return 2.0 * z0_ohm * (1.0 - k)


def dielectric_loss_db_per_inch(freq_ghz: float, eff_er: float, loss_tangent: float) -> float:
    """Approximate dielectric attenuation in dB/inch at `freq_ghz`."""
    return 2.3 * freq_ghz * math.sqrt(max(1.0, eff_er)) * max(0.0, loss_tangent)


def extract_stackup_specs(
    doc: EpcbDocument,
    default_h_mil: float = 4.0,  # Typical JLCPCB JLC04161H-7628 4-layer prepreg (~0.1 mm = 3.94 mil)
    default_t_mil: float = 1.378,  # 1 oz copper
    default_er: float = 4.4,
    default_tan_d: float = 0.02,
) -> dict[int, LayerStackupSpec]:
    """Build per-layer physical stackup parameters from JLCEDA LAYER_PHYS & LAYER records.

    Handles both real JLCEDA Pro v4.1 stackups (copper layers with copper thickness in mil +
    adjacent SUBSTRATE layers with dielectric height in mil & permittivity, ignoring solder
    mask layers 5/6) and direct/synthetic LAYER_PHYS records (thickness in 0.1 mm units).
    """
    er_by_layer, h_by_layer, t_by_layer, tan_by_layer, avg_er, avg_tan = _extract_layer_phys_stackup(doc)
    if avg_er == 4.4 and not er_by_layer:
        avg_er = default_er
    if avg_tan == 0.02 and not tan_by_layer:
        avg_tan = default_tan_d

    candidate_layers = {1, 2, 15, 16, 17, 18} | set(er_by_layer.keys()) | set(h_by_layer.keys()) | set(t_by_layer.keys())
    specs: dict[int, LayerStackupSpec] = {}
    for lid in sorted(candidate_layers):
        er = er_by_layer.get(lid, avg_er)
        tan_d = tan_by_layer.get(lid, avg_tan)
        h_mil = h_by_layer.get(lid, default_h_mil)
        cu_t = t_by_layer.get(lid, default_t_mil if lid in (1, 2) else 0.689)
        specs[lid] = LayerStackupSpec(
            layer_id=lid,
            is_outer=(lid in (1, 2)),
            dielectric_h_mil=h_mil,
            copper_t_mil=cu_t,
            er=er,
            loss_tangent=tan_d,
        )
    return specs


def audit_board_impedance(
    doc: EpcbDocument,
    target_z0_ohm: float = 50.0,
    target_zdiff_ohm: float = 100.0,
    tolerance_pct: float = 10.0,
    freq_ghz: float = 1.6,
    data_rate_mtps: float = 1600.0,
) -> dict[str, Any]:
    """Compute per-net characteristic impedance Z0, insertion loss, and DDR timing margin."""
    specs = extract_stackup_specs(doc)
    report = analyze_board(doc)

    # Aggregate dominant trace width & layer per high-speed net (skip GND/power)
    net_layer_widths: dict[tuple[str, int], list[tuple[float, float]]] = {}
    segs_by_net: dict[str, list[tuple[int, float, float, float, float, float]]] = {}
    for rec in doc.iter_pcb_records("LINE"):
        net = str(rec.body.get("netName") or "")
        if not net or net.upper() in ("GND", "AGND", "DGND", "PGND", "VCC", "3V3", "5V"):
            continue
        lid = int(rec.body.get("layerId", 1))
        w = float(rec.body.get("width", 5.0))
        x1, y1 = float(rec.body["startX"]), float(rec.body["startY"])
        x2, y2 = float(rec.body["endX"]), float(rec.body["endY"])
        length = math.hypot(x2 - x1, y2 - y1)
        net_layer_widths.setdefault((net, lid), []).append((w, length))
        segs_by_net.setdefault(net, []).append((lid, x1, y1, x2, y2, w))

    for rec in doc.iter_pcb_records("ARC"):
        net = str(rec.body.get("netName") or "")
        if not net or net.upper() in ("GND", "AGND", "DGND", "PGND", "VCC", "3V3", "5V"):
            continue
        lid = int(rec.body.get("layerId", 1))
        w = float(rec.body.get("width", 5.0))
        length = compute_arc_length(
            float(rec.body["startX"]),
            float(rec.body["startY"]),
            float(rec.body["endX"]),
            float(rec.body["endY"]),
            float(rec.body.get("angle", 0.0)),
        )
        net_layer_widths.setdefault((net, lid), []).append((w, length))

    impedances: list[ImpedanceResult] = []
    for (net, lid), items in sorted(net_layer_widths.items()):
        total_l = sum(l for _, l in items) or 1.0
        avg_w = sum(w * l for w, l in items) / total_l
        spec = specs.get(lid, LayerStackupSpec(lid, lid in (1, 2), 4.0, 1.378, 4.4, 0.02))
        if spec.is_outer:
            z0, eeff = microstrip_z0(avg_w, spec.dielectric_h_mil, spec.copper_t_mil, spec.er)
        else:
            z0, eeff = stripline_z0(avg_w, 2.0 * spec.dielectric_h_mil, spec.copper_t_mil, spec.er)
        vel = SPEED_OF_LIGHT_MIL_PER_PS / math.sqrt(eeff)
        loss = dielectric_loss_db_per_inch(freq_ghz, eeff, spec.loss_tangent)
        dev_pct = ((z0 - target_z0_ohm) / target_z0_ohm) * 100.0
        impedances.append(
            ImpedanceResult(
                net_name=net,
                layer_id=lid,
                topology="microstrip" if spec.is_outer else "stripline",
                width_mil=avg_w,
                z0_ohm=z0,
                target_z0_ohm=target_z0_ohm,
                deviation_pct=dev_pct,
                eff_er=eeff,
                velocity_mil_per_ps=vel,
                loss_db_per_inch=loss,
                within_spec=(abs(dev_pct) <= tolerance_pct),
            )
        )

    # Compute coupled differential impedance Zdiff for every differential pair
    diff_impedances: list[DiffImpedanceResult] = []
    for dp in report.differential_pairs:
        if len(dp.members) != 2:
            continue
        na, nb = dp.members[0].net_name, dp.members[1].net_name
        sa_list = segs_by_net.get(na, [])
        sb_list = segs_by_net.get(nb, [])
        if not sa_list or not sb_list:
            continue

        # Accumulate overlap-weighted (edge_gap, center_gap, width, total_ov) per layer
        layer_coupled: dict[int, list[float]] = {}  # lid -> [sum_edge*ov, sum_c2c*ov, sum_w*ov, sum_ov]
        layer_fallback: dict[int, tuple[float, float]] = {}  # lid -> (min_c2c, avg_w)
        for lid_a, ax1, ay1, ax2, ay2, wa in sa_list:
            la = math.hypot(ax2 - ax1, ay2 - ay1)
            if la < 1e-6:
                continue
            ux, uy = (ax2 - ax1) / la, (ay2 - ay1) / la
            for lid_b, bx1, by1, bx2, by2, wb in sb_list:
                if lid_a != lid_b:
                    continue
                lb = math.hypot(bx2 - bx1, by2 - by1)
                if lb < 1e-6:
                    continue
                c2c = segment_distance(ax1, ay1, ax2, ay2, bx1, by1, bx2, by2)
                w_avg = 0.5 * (wa + wb)
                prev_fb = layer_fallback.get(lid_a)
                if c2c > w_avg * 0.5 and (prev_fb is None or c2c < prev_fb[0]):
                    layer_fallback[lid_a] = (c2c, w_avg)

                cos_t = abs((ux * (bx2 - bx1) + uy * (by2 - by1)) / lb)
                if cos_t < 0.985 or not (w_avg < c2c <= 6.0 * w_avg):
                    continue
                p1 = (bx1 - ax1) * ux + (by1 - ay1) * uy
                p2 = (bx2 - ax1) * ux + (by2 - ay1) * uy
                ov = max(0.0, min(la, max(p1, p2)) - max(0.0, min(p1, p2)))
                if ov <= 1e-6:
                    continue
                edge_gap = max(0.5, c2c - w_avg)
                acc = layer_coupled.setdefault(lid_a, [0.0, 0.0, 0.0, 0.0])
                acc[0] += edge_gap * ov
                acc[1] += c2c * ov
                acc[2] += w_avg * ov
                acc[3] += ov

        if layer_coupled:
            dom_lid, acc = max(layer_coupled.items(), key=lambda kv: kv[1][3])
            edge_gap_mil = acc[0] / acc[3]
            c2c_mil = acc[1] / acc[3]
            avg_w = acc[2] / acc[3]
        elif layer_fallback:
            dom_lid, (c2c_mil, avg_w) = min(layer_fallback.items(), key=lambda kv: kv[1][0])
            edge_gap_mil = max(0.5, c2c_mil - avg_w)
        else:
            continue

        spec = specs.get(dom_lid, LayerStackupSpec(dom_lid, dom_lid in (1, 2), 4.0, 1.378, 4.4, 0.02))
        if spec.is_outer:
            z0, _ = microstrip_z0(avg_w, spec.dielectric_h_mil, spec.copper_t_mil, spec.er)
        else:
            z0, _ = stripline_z0(avg_w, 2.0 * spec.dielectric_h_mil, spec.copper_t_mil, spec.er)
        zdiff = differential_zdiff(z0, edge_gap_mil, spec.dielectric_h_mil, spec.is_outer)
        dev_pct = ((zdiff - target_zdiff_ohm) / target_zdiff_ohm) * 100.0
        diff_impedances.append(
            DiffImpedanceResult(
                diff_pair=dp.group_name,
                members=(na, nb),
                layer_id=dom_lid,
                topology="microstrip" if spec.is_outer else "stripline",
                width_mil=avg_w,
                edge_gap_mil=edge_gap_mil,
                center_gap_mil=c2c_mil,
                z0_ohm=z0,
                zdiff_ohm=zdiff,
                target_zdiff_ohm=target_zdiff_ohm,
                deviation_pct=dev_pct,
                within_spec=(abs(dev_pct) <= tolerance_pct),
            )
        )

    # DDR / High-speed UI timing margin budget per equal-length group
    ui_ps = 1e6 / max(1.0, data_rate_mtps)  # e.g. 1600 MT/s -> 625 ps UI
    timing_budgets: list[dict[str, Any]] = []
    for grp in report.equal_length_groups:
        skew_pct_of_ui = (grp.skew_ps / ui_ps) * 100.0
        timing_budgets.append(
            {
                "group_name": grp.group_name,
                "data_rate_mtps": data_rate_mtps,
                "ui_ps": round(ui_ps, 2),
                "skew_ps": round(grp.skew_ps, 3),
                "skew_pct_of_ui": round(skew_pct_of_ui, 2),
                "timing_pass": skew_pct_of_ui <= 5.0,  # Industry rule: routing skew <= 5% UI
            }
        )

    used_layers = {r.layer_id for r in impedances} | {r.layer_id for r in diff_impedances}
    return {
        "target_z0_ohm": target_z0_ohm,
        "target_zdiff_ohm": target_zdiff_ohm,
        "tolerance_pct": tolerance_pct,
        "freq_ghz": freq_ghz,
        "stackup_layers": [specs[k].to_dict() for k in sorted(specs) if k in used_layers],
        "impedances": [r.to_dict() for r in impedances],
        "out_of_spec_count": sum(1 for r in impedances if not r.within_spec),
        "diff_impedances": [r.to_dict() for r in diff_impedances],
        "diff_out_of_spec_count": sum(1 for r in diff_impedances if not r.within_spec),
        "timing_budgets": timing_budgets,
    }
