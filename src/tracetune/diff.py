"""Semantic PCB diff between before/after .epcb2 documents."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from tracetune.analyzer import analyze_board
from tracetune.codec import EpcbDocument


@dataclass
class NetDiffEntry:
    net_name: str
    before_length_mil: float
    after_length_mil: float
    delta_length_mil: float
    before_segments: int
    after_segments: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "net_name": self.net_name,
            "before_length_mil": round(self.before_length_mil, 3),
            "after_length_mil": round(self.after_length_mil, 3),
            "delta_length_mil": round(self.delta_length_mil, 3),
            "before_segments": self.before_segments,
            "after_segments": self.after_segments,
        }


@dataclass
class SemanticDiffReport:
    modified_nets: list[NetDiffEntry]
    untouched_nets: list[str]
    before_total_records: int
    after_total_records: int
    non_line_records_identical: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "modified_net_count": len(self.modified_nets),
            "untouched_net_count": len(self.untouched_nets),
            "before_total_records": self.before_total_records,
            "after_total_records": self.after_total_records,
            "non_line_records_identical": self.non_line_records_identical,
            "modified_nets": [m.to_dict() for m in self.modified_nets],
            "untouched_nets": self.untouched_nets,
        }


def compute_semantic_diff(before: EpcbDocument, after: EpcbDocument) -> SemanticDiffReport:
    """Compare two .epcb2 documents and verify non-LINE records remain byte-identical."""
    rep_b = analyze_board(before)
    rep_a = analyze_board(after)

    all_nets = sorted(set(rep_b.net_stats.keys()) | set(rep_a.net_stats.keys()))
    modified: list[NetDiffEntry] = []
    untouched: list[str] = []

    for name in all_nets:
        sb = rep_b.net_stats.get(name)
        sa = rep_a.net_stats.get(name)
        lb = sb.total_length_mil if sb else 0.0
        la = sa.total_length_mil if sa else 0.0
        cb = sb.segment_count if sb else 0
        ca = sa.segment_count if sa else 0
        if abs(la - lb) > 1e-4 or cb != ca:
            modified.append(
                NetDiffEntry(
                    net_name=name,
                    before_length_mil=lb,
                    after_length_mil=la,
                    delta_length_mil=la - lb,
                    before_segments=cb,
                    after_segments=ca,
                )
            )
        else:
            untouched.append(name)

    non_line_b = [r.to_line() for s in before.sections for r in s.records if r.type.upper() != "LINE"]
    non_line_a = [r.to_line() for s in after.sections for r in s.records if r.type.upper() != "LINE"]

    return SemanticDiffReport(
        modified_nets=modified,
        untouched_nets=untouched,
        before_total_records=sum(len(s.records) for s in before.sections),
        after_total_records=sum(len(s.records) for s in after.sections),
        non_line_records_identical=(non_line_b == non_line_a),
    )
