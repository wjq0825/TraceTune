"""High-speed PCB geometry and constraint extraction from .epcb2 documents."""

from __future__ import annotations

import json
import math
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any

from tracetune.codec import EpcbDocument

MIL_TO_MM = 0.0254
SPEED_OF_LIGHT_MIL_PER_PS = 11.8028527  # c in vacuum (mil / ps)
# Default FR4 dielectric constant (Er ~ 4.4) when LAYER_PHYS is absent:
# Microstrip Eeff ~ 3.3 -> ~6.5 mil/ps; Stripline Eeff ~ 4.4 -> ~5.63 mil/ps.
DEFAULT_ER = 4.4
DEFAULT_MICROSTRIP_MIL_PER_PS = SPEED_OF_LIGHT_MIL_PER_PS / math.sqrt(0.64 * DEFAULT_ER + 0.36)
DEFAULT_STRIPLINE_MIL_PER_PS = SPEED_OF_LIGHT_MIL_PER_PS / math.sqrt(DEFAULT_ER)


def extract_layer_velocities(doc: EpcbDocument) -> dict[int, float]:
    """Compute per-layer signal propagation velocity (mil/ps) from LAYER_PHYS dielectric constants."""
    er_values: list[float] = []
    for rec in doc.iter_pcb_records("LAYER_PHYS"):
        er = rec.body.get("dielectricConstant", rec.body.get("er", rec.body.get("dk")))
        if isinstance(er, (int, float)) and 1.0 < float(er) < 20.0:
            er_values.append(float(er))
    avg_er = sum(er_values) / len(er_values) if er_values else DEFAULT_ER
    v_micro = SPEED_OF_LIGHT_MIL_PER_PS / math.sqrt(0.64 * avg_er + 0.36)
    v_strip = SPEED_OF_LIGHT_MIL_PER_PS / math.sqrt(avg_er)

    velocities: dict[int, float] = {1: v_micro, 2: v_micro}
    for rec in doc.iter_pcb_records("LAYER"):
        lid = rec.body.get("id", rec.body.get("layerId"))
        if isinstance(lid, int) and lid not in velocities:
            velocities[lid] = v_micro if lid in (1, 2) else v_strip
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
        name = _extract_net_name_from_id(rec.id, rec.body)
        net_meta[name] = NetMetadata(
            name=name,
            differential_name=rec.body.get("differentialName") or None,
            is_positive=bool(rec.body.get("isPositiveNet", False)),
            equal_length_group=rec.body.get("equalLengthGroupName") or None,
        )

    pad_len_by_net: dict[str, float] = defaultdict(float)
    pad_delay_by_net: dict[str, float] = defaultdict(float)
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

    # Also include TPcbVia.propagationDelay when present in .epcb2
    for rec in doc.iter_pcb_records("VIA"):
        net_name = rec.body.get("netName")
        prop_delay = rec.body.get("propagationDelay")
        if net_name and isinstance(prop_delay, (int, float)):
            pad_delay_by_net[str(net_name)] += float(prop_delay)

    # Also include TPcbArc exact arc lengths
    arc_len_by_net: dict[str, list[tuple[int, float]]] = defaultdict(list)
    for rec in doc.iter_pcb_records("ARC"):
        net_name = str(rec.body.get("netName") or "")
        if not net_name:
            continue
        chord = math.hypot(
            float(rec.body["endX"]) - float(rec.body["startX"]),
            float(rec.body["endY"]) - float(rec.body["startY"]),
        )
        ang_deg = abs(float(rec.body.get("angle", 0.0)))
        if chord > 1e-6 and 0.0 < ang_deg < 360.0:
            rad = math.radians(ang_deg)
            sin_half = math.sin(rad * 0.5)
            arc_len = (chord / (2.0 * sin_half)) * rad if sin_half > 1e-9 else chord
        else:
            arc_len = chord
        arc_len_by_net[net_name].append((int(rec.body.get("layerId", 1)), arc_len))

    segments_by_net: dict[str, list[TraceSegment]] = defaultdict(list)
    total_segments = 0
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
        layer_lens: dict[int, float] = defaultdict(float)
        trace_len = 0.0
        tof_ps = pad_delay_by_net.get(name, 0.0)
        for seg in segs:
            length = seg.length_mil
            trace_len += length
            layer_lens[seg.layer_id] += length
            tof_ps += _estimate_segment_tof_ps(seg, layer_velocities)
        for lid, arc_len in arc_len_by_net.get(name, []):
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
            segment_count=len(segs),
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
