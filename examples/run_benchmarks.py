"""Run all 5 TraceTune benchmark cases and emit before/after metrics + SVG visualizations."""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from tracetune.analyzer import analyze_board
from tracetune.codec import load_epcb2
from tracetune.constraints import run_all_constraint_checks
from tracetune.diff import compute_semantic_diff
from tracetune.meander import MeanderConfig, tune_equal_length_group
from tracetune.visualizer import render_epcb2_svg

# (case_dir, relative_epcb2_path, groups_to_tune, mode)
CASES: list[tuple[str, str, list[str], str]] = [
    ("case1_ddr_byte_lane", "ddr_byte0.epcb2", ["DDR_BYTE0"], "length"),
    ("case2_diff_pair_si", "mipi_diff.epcb2", ["MIPI_CLK"], "length"),
    ("case3_bga_dense_obstacle", "bga_stress.epcb2", ["QSPI_BUS"], "length"),
    ("case4_multilayer_ddr4_stackup", "ddr4_4layer.epcb2", ["DDR4_BYTE0"], "delay"),
    ("case5_real_eprj3", "pcb/PCB1.epcb2", ["HS_DATA_BUS", "HS_DIFF_PAIR"], "length"),
]


def main() -> int:
    out_root = ROOT / "outputs" / "benchmarks"
    out_root.mkdir(parents=True, exist_ok=True)
    results = []

    for case_dir, rel_epcb2, groups, mode in CASES:
        src = ROOT / "examples" / case_dir / rel_epcb2
        case_out = out_root / case_dir
        case_out.mkdir(parents=True, exist_ok=True)

        before_doc = load_epcb2(src)
        before_rep = analyze_board(before_doc)
        before_v = run_all_constraint_checks(before_doc, before_rep, mode=mode)
        render_epcb2_svg(
            before_doc,
            case_out / "before.svg",
            violations=before_v,
            title=f"{case_dir} (Before)",
        )

        doc = load_epcb2(src)
        cfg = MeanderConfig(mode=mode)
        summaries = [tune_equal_length_group(doc, gname, cfg=cfg) for gname in groups]
        primary = summaries[0]
        tuned_path = case_out / f"tuned_{src.name}"
        doc.write(tuned_path)

        after_rep = analyze_board(doc)
        after_v = run_all_constraint_checks(doc, after_rep, mode=mode)
        render_epcb2_svg(
            doc,
            case_out / "after.svg",
            violations=after_v,
            title=f"{case_dir} (After)",
        )
        diff_rep = compute_semantic_diff(before_doc, doc)

        entry = {
            "case": case_dir,
            "file": rel_epcb2,
            "groups": groups,
            "group": "+".join(groups),
            "mode": mode,
            "before_skew_mil": round(primary.before_skew_mil, 3),
            "after_skew_mil": round(primary.after_skew_mil, 3),
            "before_skew_ps": round(primary.before_skew_ps, 3),
            "after_skew_ps": round(primary.after_skew_ps, 3),
            "per_group": [
                {
                    "group": s.group_name,
                    "before_skew_mil": round(s.before_skew_mil, 3),
                    "after_skew_mil": round(s.after_skew_mil, 3),
                    "before_skew_ps": round(s.before_skew_ps, 3),
                    "after_skew_ps": round(s.after_skew_ps, 3),
                    "outcomes": [o.to_dict() for o in s.outcomes],
                }
                for s in summaries
            ],
            "before_violations": len(before_v),
            "after_violations": len(after_v),
            "lossless_non_line": diff_rep.non_line_records_identical,
            "tuned_file": str(tuned_path),
            "outcomes": [o.to_dict() for s in summaries for o in s.outcomes],
        }
        results.append(entry)

        if mode == "delay":
            skew_msg = (
                f"delay: {primary.before_skew_ps:.2f} -> {primary.after_skew_ps:.2f} ps "
                f"(len: {primary.before_skew_mil:.2f} -> {primary.after_skew_mil:.2f} mil)"
            )
        elif len(summaries) > 1:
            skew_msg = ", ".join(
                f"{s.group_name}: {s.before_skew_mil:.2f} -> {s.after_skew_mil:.2f} mil"
                for s in summaries
            )
        else:
            skew_msg = f"skew: {primary.before_skew_mil:.2f} -> {primary.after_skew_mil:.2f} mil"

        print(
            f"[{case_dir}] {skew_msg} | violations: {len(before_v)} -> {len(after_v)} | "
            f"lossless={diff_rep.non_line_records_identical}"
        )

    summary_file = out_root / "benchmark_summary.json"
    summary_file.write_text(json.dumps(results, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"\nSaved {len(results)}-case benchmark summary -> {summary_file}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
