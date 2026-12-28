"""Run all 3 TraceTune benchmark cases and emit before/after metrics + SVG visualizations."""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from tracetune.analyzer import analyze_board
from tracetune.codec import load_epcb2
from tracetune.constraints import run_all_constraint_checks
from tracetune.meander import MeanderConfig, tune_equal_length_group
from tracetune.visualizer import render_epcb2_svg

CASES = [
    ("case1_ddr_byte_lane", "ddr_byte0.epcb2", "DDR_BYTE0"),
    ("case2_diff_pair_si", "mipi_diff.epcb2", "MIPI_CLK"),
    ("case3_bga_dense_obstacle", "bga_stress.epcb2", "QSPI_BUS"),
]


def main() -> int:
    out_root = ROOT / "outputs" / "benchmarks"
    out_root.mkdir(parents=True, exist_ok=True)
    results = []

    for case_dir, fname, group_name in CASES:
        src = ROOT / "examples" / case_dir / fname
        case_out = out_root / case_dir
        case_out.mkdir(parents=True, exist_ok=True)

        doc = load_epcb2(src)
        before_rep = analyze_board(doc)
        before_v = run_all_constraint_checks(doc, before_rep)
        render_epcb2_svg(
            doc,
            case_out / "before.svg",
            violations=before_v,
            title=f"{case_dir} (Before)",
        )

        summary = tune_equal_length_group(doc, group_name, cfg=MeanderConfig())
        tuned_path = case_out / f"tuned_{fname}"
        doc.write(tuned_path)

        after_rep = analyze_board(doc)
        after_v = run_all_constraint_checks(doc, after_rep)
        render_epcb2_svg(
            doc,
            case_out / "after.svg",
            violations=after_v,
            title=f"{case_dir} (After)",
        )

        entry = {
            "case": case_dir,
            "group": group_name,
            "before_skew_mil": round(summary.before_skew_mil, 3),
            "after_skew_mil": round(summary.after_skew_mil, 3),
            "before_violations": len(before_v),
            "after_violations": len(after_v),
            "tuned_file": str(tuned_path),
            "outcomes": [o.to_dict() for o in summary.outcomes],
        }
        results.append(entry)
        print(
            f"[{case_dir}] group={group_name} | skew: {summary.before_skew_mil:.2f} -> "
            f"{summary.after_skew_mil:.2f} mil | violations: {len(before_v)} -> {len(after_v)}"
        )

    summary_file = out_root / "benchmark_summary.json"
    summary_file.write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\nSaved benchmark summary -> {summary_file}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
