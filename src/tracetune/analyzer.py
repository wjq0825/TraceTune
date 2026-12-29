"""High-speed PCB geometry and constraint extraction from .epcb2 documents."""

from __future__ import annotations

import json
import math
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any

from tracetune.codec import EpcbDocument

MIL_TO_MM = 0.0254
MM_TO_MIL = 1.0 / MIL_TO_MM
SPEED_OF_LIGHT_MIL_PER_PS = 11.8028527  # c in vacuum (mil / ps)
# Default FR4 dielectric constant (Er ~ 4.4) when LAYER_PHYS is absent.
DEFAULT_ER = 4.4


def microstrip_effective_er(
    w_mil: float,
    h_mil: float,
    t_mil: float,
    er: float,
) -> float:
    """Hammerstad-Jensen / Wheeler microstrip effective dielectric constant Eeff."""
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
    return 0.5 * (er + 1.0) + 0.5 * (er - 1.0) / math.sqrt(1.0 + 12.0 / u)


DEFAULT_MICROSTRIP_MIL_PER_PS = SPEED_OF_LIGHT_MIL_PER_PS / math.sqrt(
    microstrip_effective_er(6.5, 4.0, 1.378, DEFAULT_ER)
)
DEFAULT_STRIPLINE_MIL_PER_PS = SPEED_OF_LIGHT_MIL_PER_PS / math.sqrt(DEFAULT_ER)


def compute_arc_length(
    start_x: float,
    start_y: float,
    end_x: float,
    end_y: float,
    angle_deg: float,
) -> float:
    """Exact arc length (mil) for JLCEDA TPcbArc (both DOT and CENT use central sweep angle)."""
    chord = math.hypot(end_x - start_x, end_y - start_y)
    ang = abs(float(angle_deg))
    if chord > 1e-6 and 0.0 < ang < 360.0:
        rad = math.radians(ang)
        sin_half = math.sin(rad * 0.5)
        if sin_half > 1e-9:
            return (chord / (2.0 * sin_half)) * rad
    return chord


def _is_copper_layer(lid: int) -> bool:
    return lid in (1, 2) or (15 <= lid <= 46)


def _extract_layer_phys_stackup(doc: EpcbDocument) -> tuple[dict[int, float], dict[int, float], dict[int, float], dict[int, float], float, float]:
    """Parse LAYER + LAYER_PHYS for copper layers, handling both real JLCEDA Pro v4.1
    (copper layers + separate SUBSTRATE layers in mil, excluding solder mask 5/6)
    and legacy/synthetic LAYER_PHYS (permittivity directly on copper layers, thickness in 0.1 mm).

    Returns `(er_by_layer, h_by_layer, t_by_layer, tan_by_layer, avg_er, avg_tan)`.
    """
    layer_types: dict[int, str] = {}
    for rec in doc.iter_pcb_records("LAYER"):
        lid = rec.body.get("layerId", rec.body.get("id"))
        if isinstance(lid, int):
            layer_types[lid] = str(rec.body.get("layerType") or "").upper()

    phys_rows: list[tuple[int | None, float, dict[str, Any]]] = []
    for idx, rec in enumerate(doc.iter_pcb_records("LAYER_PHYS")):
        lid: int | None = None
        if rec.id.startswith("["):
            try:
                arr = json.loads(rec.id)
                if isinstance(arr, list) and len(arr) >= 2 and isinstance(arr[1], int):
                    lid = int(arr[1])
            except json.JSONDecodeError:
                pass
        zi = rec.body.get("zIndex")
        z_val = float(zi) if isinstance(zi, (int, float)) else float(idx)
        phys_rows.append((lid, z_val, rec.body))

    def _get_er(body: dict[str, Any]) -> float | None:
        raw = body.get("permittivity", body.get("dielectricConstant", body.get("er", body.get("dk"))))
        if isinstance(raw, (int, float)) and 1.0 < float(raw) < 20.0:
            return float(raw)
        return None

    def _get_tan(body: dict[str, Any]) -> float | None:
        raw = body.get("lossTangent")
        if isinstance(raw, (int, float)) and 0.0 < float(raw) < 0.2:
            return float(raw)
        return None

    substrate_rows = [
        (lid, z, b)
        for lid, z, b in phys_rows
        if lid is not None and (layer_types.get(lid) == "SUBSTRATE" or lid >= 100)
    ]

    er_by_layer: dict[int, float] = {}
    h_by_layer: dict[int, float] = {}
    t_by_layer: dict[int, float] = {}
    tan_by_layer: dict[int, float] = {}

    if substrate_rows:
        # Real JLCEDA Pro stackup: copper layers hold copper thickness (mil) & permittivity=null;
        # SUBSTRATE layers hold dielectric thickness (mil) & permittivity (e.g. 4.5).
        # Exclude solder mask / silkscreen / paste layers (3..14) completely!
        sub_ers = [e for _, _, b in substrate_rows if (e := _get_er(b)) is not None]
        sub_tans = [t for _, _, b in substrate_rows if (t := _get_tan(b)) is not None]
        avg_er = sum(sub_ers) / len(sub_ers) if sub_ers else DEFAULT_ER
        avg_tan = sum(sub_tans) / len(sub_tans) if sub_tans else 0.02

        relevant = sorted(
            [
                (lid, z, b)
                for lid, z, b in phys_rows
                if lid is not None and (_is_copper_layer(lid) or layer_types.get(lid) == "SUBSTRATE" or lid >= 100)
            ],
            key=lambda x: x[1],
        )
        for pos, (lid, _z, b) in enumerate(relevant):
            if not _is_copper_layer(lid):
                continue
            raw_cu = b.get("thickness")
            if isinstance(raw_cu, (int, float)) and 0.2 <= float(raw_cu) <= 10.0:
                t_by_layer[lid] = float(raw_cu)
            # Find nearest adjacent SUBSTRATE neighbor(s) by zIndex
            adj_subs: list[dict[str, Any]] = []
            for d in (-1, 1):
                npos = pos + d
                if 0 <= npos < len(relevant):
                    nlid, _nz, nb = relevant[npos]
                    if layer_types.get(nlid) == "SUBSTRATE" or nlid >= 100:
                        adj_subs.append(nb)
            if adj_subs:
                ers = [e for sb in adj_subs if (e := _get_er(sb)) is not None]
                tans = [t for sb in adj_subs if (t := _get_tan(sb)) is not None]
                hs = [
                    max(2.0, min(65.0, float(sb["thickness"])))
                    for sb in adj_subs
                    if isinstance(sb.get("thickness"), (int, float)) and float(sb["thickness"]) > 0.5
                ]
                if ers:
                    er_by_layer[lid] = sum(ers) / len(ers)
                if tans:
                    tan_by_layer[lid] = sum(tans) / len(tans)
                if hs:
                    h_by_layer[lid] = min(hs)  # nearest reference plane height
        return er_by_layer, h_by_layer, t_by_layer, tan_by_layer, avg_er, avg_tan

    # Synthetic / direct LAYER_PHYS format (e.g., Case 4 & unit tests):
    # Skip non-copper/non-substrate layers (3..14) so solder mask never pollutes avg_er!
    er_values: list[float] = []
    tan_values: list[float] = []
    for lid, _z, b in phys_rows:
        if lid is not None and not _is_copper_layer(lid):
            continue
        er_f = _get_er(b)
        if er_f is not None:
            er_values.append(er_f)
            if lid is not None:
                er_by_layer[lid] = er_f
        tan_f = _get_tan(b)
        if tan_f is not None:
            tan_values.append(tan_f)
            if lid is not None:
                tan_by_layer[lid] = tan_f
        raw_th = b.get("thickness")
        if lid is not None and isinstance(raw_th, (int, float)) and float(raw_th) > 0.2:
            # Official TLayerPhys synthetic convention: 0.1 mm units (raw / 10 * MM_TO_MIL)
            h_mil = (float(raw_th) / 10.0) * MM_TO_MIL
            h_by_layer[lid] = max(2.0, min(65.0, h_mil))

    avg_er = sum(er_values) / len(er_values) if er_values else DEFAULT_ER
    avg_tan = sum(tan_values) / len(tan_values) if tan_values else 0.02
    return er_by_layer, h_by_layer, t_by_layer, tan_by_layer, avg_er, avg_tan


def extract_layer_velocities(doc: EpcbDocument) -> dict[int, float]:
    """Compute per-layer signal propagation velocity (mil/ps) from JLCEDA LAYER_PHYS records.

    Uses Hammerstad-Jensen microstrip Eeff on outer layers (L1/L2) unified with `impedance.py`,
    and full bulk dielectric Er on inner stripline layers (L15+).
    """
    er_by_layer, h_by_layer, t_by_layer, _tan_by_layer, avg_er, _avg_tan = _extract_layer_phys_stackup(doc)

    # Length-weighted representative outer-layer trace width for unified Hammerstad-Jensen Eeff
    width_acc: dict[int, tuple[float, float]] = {}
    for rec in doc.iter_pcb_records("LINE"):
        lid = int(rec.body.get("layerId", 1))
        if lid not in (1, 2):
            continue
        w = float(rec.body.get("width", 6.5))
        seg_l = math.hypot(
            float(rec.body["endX"]) - float(rec.body["startX"]),
            float(rec.body["endY"]) - float(rec.body["startY"]),
        )
        prev_wl, prev_l = width_acc.get(lid, (0.0, 0.0))
        width_acc[lid] = (prev_wl + w * seg_l, prev_l + seg_l)
    for rec in doc.iter_pcb_records("ARC"):
        lid = int(rec.body.get("layerId", 1))
        if lid not in (1, 2):
            continue
        w = float(rec.body.get("width", 6.5))
        seg_l = compute_arc_length(
            float(rec.body["startX"]),
            float(rec.body["startY"]),
            float(rec.body["endX"]),
            float(rec.body["endY"]),
            float(rec.body.get("angle", 0.0)),
        )
        prev_wl, prev_l = width_acc.get(lid, (0.0, 0.0))
        width_acc[lid] = (prev_wl + w * seg_l, prev_l + seg_l)

    def _outer_vel(lid: int, er_f: float) -> float:
        wl, tl = width_acc.get(lid, (0.0, 0.0))
        avg_w = (wl / tl) if tl > 1e-6 else 6.5
        h_mil = h_by_layer.get(lid, 4.0)
        t_mil = t_by_layer.get(lid, 1.378)
        eeff = microstrip_effective_er(avg_w, h_mil, t_mil, er_f)
        return SPEED_OF_LIGHT_MIL_PER_PS / math.sqrt(eeff)

    v_strip_default = SPEED_OF_LIGHT_MIL_PER_PS / math.sqrt(avg_er)

    velocities: dict[int, float] = {
        1: _outer_vel(1, er_by_layer.get(1, avg_er)),
        2: _outer_vel(2, er_by_layer.get(2, avg_er)),
    }
    # Official ELayerCode: 1=Top, 2=Bottom, 15..46=Inner1..Inner32
    for lid in range(15, 47):
        layer_er = er_by_layer.get(lid, avg_er)
        velocities[lid] = SPEED_OF_LIGHT_MIL_PER_PS / math.sqrt(layer_er)

    for lid, er_f in er_by_layer.items():
        if lid in (1, 2):
            velocities[lid] = _outer_vel(lid, er_f)
        else:
            velocities[lid] = SPEED_OF_LIGHT_MIL_PER_PS / math.sqrt(er_f)

    for rec in doc.iter_pcb_records("LAYER"):
        lid = rec.body.get("layerId", rec.body.get("id"))
        if isinstance(lid, int) and _is_copper_layer(lid) and lid not in velocities:
            velocities[lid] = _outer_vel(lid, avg_er) if lid in (1, 2) else v_strip_default
    return velocities


@dataclass
class TraceSegment:
    record_id: str
    net_name: str
    layer_id: int
    start_x: float
    start_y: float
    end_x: float
    end_y: float
    width: float
    locked: bool = False

    @property
    def length_mil(self) -> float:
        return math.hypot(self.end_x - self.start_x, self.end_y - self.start_y)

    @property
    def length_mm(self) -> float:
        return self.length_mil * MIL_TO_MM


@dataclass
class NetMetadata:
    name: str
    differential_name: str | None = None
    is_positive: bool = False
    equal_length_group: str | None = None


@dataclass
class NetLengthStats:
    net_name: str
    trace_length_mil: float
    pad_length_mil: float
    total_length_mil: float
    tof_ps: float
    segment_count: int
    layer_lengths_mil: dict[int, float] = field(default_factory=dict)
    differential_name: str | None = None
    is_positive: bool = False
    equal_length_group: str | None = None

    @property
    def total_length_mm(self) -> float:
        return self.total_length_mil * MIL_TO_MM

    def to_dict(self) -> dict[str, Any]:
        return {
            "net_name": self.net_name,
            "trace_length_mil": round(self.trace_length_mil, 3),
            "pad_length_mil": round(self.pad_length_mil, 3),
            "total_length_mil": round(self.total_length_mil, 3),
            "total_length_mm": round(self.total_length_mm, 4),
            "tof_ps": round(self.tof_ps, 3),
            "segment_count": self.segment_count,
            "layer_lengths_mil": {str(k): round(v, 3) for k, v in sorted(self.layer_lengths_mil.items())},
            "differential_name": self.differential_name,
            "is_positive": self.is_positive,
            "equal_length_group": self.equal_length_group,
        }


@dataclass
class GroupSkewReport:
    group_name: str
    kind: str  # "equal_length_group" | "differential_pair"
    members: list[NetLengthStats]
    min_length_mil: float
    max_length_mil: float
    skew_mil: float
    skew_ps: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "group_name": self.group_name,
            "kind": self.kind,
            "member_count": len(self.members),
            "min_length_mil": round(self.min_length_mil, 3),
            "max_length_mil": round(self.max_length_mil, 3),
            "skew_mil": round(self.skew_mil, 3),
            "skew_mm": round(self.skew_mil * MIL_TO_MM, 4),
            "skew_ps": round(self.skew_ps, 3),
            "members": [m.to_dict() for m in self.members],
        }


@dataclass
class BoardAnalysisReport:
    net_stats: dict[str, NetLengthStats]
    equal_length_groups: list[GroupSkewReport]
    differential_pairs: list[GroupSkewReport]
    total_segments: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "total_nets": len(self.net_stats),
            "total_segments": self.total_segments,
            "equal_length_groups": [g.to_dict() for g in self.equal_length_groups],
            "differential_pairs": [d.to_dict() for d in self.differential_pairs],
            "nets": [n.to_dict() for n in sorted(self.net_stats.values(), key=lambda x: x.net_name)],
        }


def _extract_net_name_from_id(rec_id: str, body: dict[str, Any]) -> str:
    if body.get("netName"):
        return str(body["netName"])
    if rec_id.startswith("["):
        try:
            arr = json.loads(rec_id)
            if isinstance(arr, list) and len(arr) >= 2:
                return str(arr[1])
        except json.JSONDecodeError:
            pass
    return rec_id


def _estimate_segment_tof_ps(seg: TraceSegment, layer_velocities: dict[int, float] | None = None) -> float:
    if layer_velocities and seg.layer_id in layer_velocities:
        vel = layer_velocities[seg.layer_id]
    else:
        vel = DEFAULT_MICROSTRIP_MIL_PER_PS if seg.layer_id in (1, 2) else DEFAULT_STRIPLINE_MIL_PER_PS
    return seg.length_mil / vel


def analyze_board(doc: EpcbDocument) -> BoardAnalysisReport:
    """Extract nets, trace lengths, stackup-calibrated ToF, and group/diff-pair skews from .epcb2."""
    layer_velocities = extract_layer_velocities(doc)
    net_meta: dict[str, NetMetadata] = {}
    for rec in doc.iter_pcb_records("NET"):
        name = _extract_net_name_from_id(rec.id, rec.body).strip()
        if not name:
            continue
        net_meta[name] = NetMetadata(
            name=name,
            differential_name=rec.body.get("differentialName") or None,
            is_positive=bool(rec.body.get("isPositiveNet", False)),
            equal_length_group=rec.body.get("equalLengthGroupName") or None,
        )

    pad_len_by_net: dict[str, float] = defaultdict(float)
    pad_delay_by_net: dict[str, float] = defaultdict(float)
    via_delay_by_net: dict[str, float] = defaultdict(float)

    for rec in doc.iter_pcb_records("PAD_NET"):
        net_name = rec.body.get("padNet")
        if not net_name:
            continue
        pad_len = rec.body.get("padLen")
        if isinstance(pad_len, (int, float)):
            pad_len_by_net[str(net_name)] += float(pad_len)
        prop_delay = rec.body.get("propagationDelay")
        if isinstance(prop_delay, (int, float)):
            pad_delay_by_net[str(net_name)] += float(prop_delay)

    # Standalone TPcbPad: official spec stores padLen x10 (divide by 10 to obtain mil)
    for rec in doc.iter_pcb_records("PAD"):
        net_name = rec.body.get("netName")
        if not net_name:
            continue
        pad_len = rec.body.get("padLen")
        if isinstance(pad_len, (int, float)) and float(pad_len) > 0.0:
            pad_len_by_net[str(net_name)] += float(pad_len) / 10.0
        prop_delay = rec.body.get("propagationDelay")
        if isinstance(prop_delay, (int, float)) and float(prop_delay) > 0.0:
            pad_delay_by_net[str(net_name)] += float(prop_delay)

    # Keep TPcbVia.propagationDelay separate from pad_delay_by_net so VIA delay never
    # suppresses PAD_NET.padLen / TPcbPad.padLen ToF conversion!
    for rec in doc.iter_pcb_records("VIA"):
        net_name = rec.body.get("netName")
        prop_delay = rec.body.get("propagationDelay")
        if net_name and isinstance(prop_delay, (int, float)):
            via_delay_by_net[str(net_name)] += float(prop_delay)

    # Include TPcbArc exact arc lengths (both DOT and CENT arcType) and segment counts
    arc_len_by_net: dict[str, list[tuple[int, float]]] = defaultdict(list)
    total_segments = 0
    for rec in doc.iter_pcb_records("ARC"):
        net_name = str(rec.body.get("netName") or "")
        if not net_name:
            continue
        arc_len = compute_arc_length(
            float(rec.body["startX"]),
            float(rec.body["startY"]),
            float(rec.body["endX"]),
            float(rec.body["endY"]),
            float(rec.body.get("angle", 0.0)),
        )
        arc_len_by_net[net_name].append((int(rec.body.get("layerId", 1)), arc_len))
        total_segments += 1

    segments_by_net: dict[str, list[TraceSegment]] = defaultdict(list)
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
        segments_by_net[net_name].append(seg)
        total_segments += 1

    all_nets = set(net_meta.keys()) | set(segments_by_net.keys()) | set(arc_len_by_net.keys())
    net_stats: dict[str, NetLengthStats] = {}
    for name in sorted(all_nets):
        segs = segments_by_net.get(name, [])
        arcs = arc_len_by_net.get(name, [])
        layer_lens: dict[int, float] = defaultdict(float)
        trace_len = 0.0
        tof_ps = pad_delay_by_net.get(name, 0.0) + via_delay_by_net.get(name, 0.0)
        for seg in segs:
            length = seg.length_mil
            trace_len += length
            layer_lens[seg.layer_id] += length
            tof_ps += _estimate_segment_tof_ps(seg, layer_velocities)
        for lid, arc_len in arcs:
            trace_len += arc_len
            layer_lens[lid] += arc_len
            vel = layer_velocities.get(
                lid, DEFAULT_MICROSTRIP_MIL_PER_PS if lid in (1, 2) else DEFAULT_STRIPLINE_MIL_PER_PS
            )
            tof_ps += arc_len / vel

        pad_len = pad_len_by_net.get(name, 0.0)
        if pad_len > 0 and pad_delay_by_net.get(name, 0.0) == 0.0:
            tof_ps += pad_len / DEFAULT_STRIPLINE_MIL_PER_PS

        meta = net_meta.get(name, NetMetadata(name=name))
        net_stats[name] = NetLengthStats(
            net_name=name,
            trace_length_mil=trace_len,
            pad_length_mil=pad_len,
            total_length_mil=trace_len + pad_len,
            tof_ps=tof_ps,
            segment_count=len(segs) + len(arcs),
            layer_lengths_mil=dict(layer_lens),
            differential_name=meta.differential_name,
            is_positive=meta.is_positive,
            equal_length_group=meta.equal_length_group,
        )

    eq_groups: dict[str, list[NetLengthStats]] = defaultdict(list)
    diff_pairs: dict[str, list[NetLengthStats]] = defaultdict(list)
    for st in net_stats.values():
        if st.equal_length_group:
            eq_groups[st.equal_length_group].append(st)
        if st.differential_name:
            diff_pairs[st.differential_name].append(st)

    def _build_group_reports(
        mapping: dict[str, list[NetLengthStats]], kind: str
    ) -> list[GroupSkewReport]:
        reports: list[GroupSkewReport] = []
        for gname, members in sorted(mapping.items()):
            ordered = sorted(members, key=lambda m: m.total_length_mil, reverse=True)
            lens = [m.total_length_mil for m in ordered]
            tofs = [m.tof_ps for m in ordered]
            reports.append(
                GroupSkewReport(
                    group_name=gname,
                    kind=kind,
                    members=ordered,
                    min_length_mil=min(lens),
                    max_length_mil=max(lens),
                    skew_mil=max(lens) - min(lens),
                    skew_ps=max(tofs) - min(tofs),
                )
            )
        return reports

    return BoardAnalysisReport(
        net_stats=net_stats,
        equal_length_groups=_build_group_reports(eq_groups, "equal_length_group"),
        differential_pairs=_build_group_reports(diff_pairs, "differential_pair"),
        total_segments=total_segments,
    )
