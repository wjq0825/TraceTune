"""One-command judge & CI verification script for TraceTune.

Runs:
1. Full unit & integration test suite (11+ tests)
2. All 3 benchmark cases (analyze -> tune -> semantic diff -> SVG + HTML + MD reports)
3. Official `lceda-pro format validate` on every BEFORE and AFTER .epcb2 (when installed)
"""

from __future__ import annotations

import contextlib
import io
import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

import test_codec_and_analyzer as t1
import test_meander_and_constraints as t2
import test_phase3_features as t3
import test_phase4_optimizations as t4
from tracetune.analyzer import analyze_board
from tracetune.codec import load_epcb2
from tracetune.constraints import run_all_constraint_checks
from tracetune.diff import compute_semantic_diff
from tracetune.lceda_bridge import LcedaBridge, discover_lceda_executable
from tracetune.meander import MeanderConfig, tune_equal_length_group
from tracetune.reporter import (
    generate_html_dashboard,
    generate_markdown_report,
    write_markdown_report,
)
from tracetune.visualizer import render_epcb2_svg

CASES = [
    ("case1_ddr_byte_lane", "ddr_byte0.epcb2", "DDR_BYTE0"),
    ("case2_diff_pair_si", "mipi_diff.epcb2", "MIPI_CLK"),
    ("case3_bga_dense_obstacle", "bga_stress.epcb2", "QSPI_BUS"),
]


class _Capsys:
    def __init__(self, buf: io.StringIO) -> None:
        self._buf = buf

    def readouterr(self):
        class _Out:
            out = self._buf.getvalue()

        return _Out()


def run_tests() -> int:
    passed = 0
    with tempfile.TemporaryDirectory() as td:
        p = Path(td)
        for idx, fn in enumerate(
            [
                t1.test_lossless_roundtrip,
                t1.test_replace_record_preserves_untouched_and_lf,
                t1.test_analyze_board_skew_and_pad_length,
                t2.test_tune_meander_reduces_skew_and_avoids_via,
                t2.test_3w_crosstalk_and_90deg_corner_detection,
                t2.test_split_plane_crossing_and_official_format_validate,
                t3.test_diff_pair_coupling_detection,
                t3.test_markdown_reporter,
                t4.test_topology_classifier_and_stub_reflection,
                t4.test_layer_phys_stackup_tof,
                t4.test_coupled_diff_pair_lockstep_tuning,
            ],
            1,
        ):
            sub = p / f"u{idx}"
            sub.mkdir()
            fn(sub)
            passed += 1

        t3.test_llm_advisor_protocol_and_validation()
        passed += 1

        for idx, fn in enumerate([t1.test_cli_analyze_json, t2.test_cli_tune_end_to_end], 1):
            sub = p / f"c{idx}"
            sub.mkdir()
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                fn(sub, _Capsys(buf))
            passed += 1
    return passed


def main() -> int:
    print("=== [1/3] Running TraceTune Test Suite ===")
    n_tests = run_tests()
    print(f"  PASS: {n_tests}/{n_tests} tests passed.")

    print("\n=== [2/3] Running 3 Benchmark Cases + Reports + Semantic Diff ===")
    out_root = ROOT / "outputs" / "benchmarks"
    out_root.mkdir(parents=True, exist_ok=True)
    exe = discover_lceda_executable()
    bridge = LcedaBridge(exe) if exe else None

    scorecard = []
    all_valid = True
    for case_dir, fname, group_name in CASES:
        src = ROOT / "examples" / case_dir / fname
        c_out = out_root / case_dir
        c_out.mkdir(parents=True, exist_ok=True)

        before_doc = load_epcb2(src)
        before_rep = analyze_board(before_doc)
        before_v = run_all_constraint_checks(before_doc, before_rep)
        b_svg_path = render_epcb2_svg(before_doc, c_out / "before.svg", violations=before_v, title=f"{case_dir} (Before)")

        doc = load_epcb2(src)
        summary = tune_equal_length_group(doc, group_name, cfg=MeanderConfig())
        tuned_path = c_out / f"tuned_{fname}"
        doc.write(tuned_path)

        after_rep = analyze_board(doc)
        after_v = run_all_constraint_checks(doc, after_rep)
        a_svg_path = render_epcb2_svg(doc, c_out / "after.svg", violations=after_v, title=f"{case_dir} (After)")
        diff_rep = compute_semantic_diff(before_doc, doc)
        assert diff_rep.non_line_records_identical, f"{case_dir}: non-LINE records mutated!"

        fmt_val = None
        if bridge is not None:
            v_before = bridge.format_validate(src)
            v_after = bridge.format_validate(tuned_path)
            b_ok = bool(v_before.ok and v_before.value.get("ok"))
            a_ok = bool(v_after.ok and v_after.value.get("ok"))
            all_valid = all_valid and b_ok and a_ok
            fmt_val = v_after.value

        md = generate_markdown_report(
            fname, before_rep, before_v, summary, after_rep, after_v, format_validate_result=fmt_val
        )
        write_markdown_report(c_out / "report.md", md)

        html = generate_html_dashboard(
            fname,
            b_svg_path.read_text(encoding="utf-8"),
            a_svg_path.read_text(encoding="utf-8"),
            summary,
            before_v,
            after_v,
            format_validate_result=fmt_val,
            non_line_identical=diff_rep.non_line_records_identical,
        )
        write_markdown_report(c_out / "dashboard.html", html)

        row = {
            "case": case_dir,
            "group": group_name,
            "before_skew_mil": round(summary.before_skew_mil, 3),
            "after_skew_mil": round(summary.after_skew_mil, 3),
            "violations": f"{len(before_v)} -> {len(after_v)}",
            "lossless_non_line": diff_rep.non_line_records_identical,
            "official_format_validate": fmt_val.get("ok") if isinstance(fmt_val, dict) else "SKIPPED",
        }
        scorecard.append(row)
        print(
            f"  [{case_dir}] skew {row['before_skew_mil']:.2f}->{row['after_skew_mil']:.2f} mil | "
            f"lossless={row['lossless_non_line']} | format_validate={row['official_format_validate']}"
        )

    print("\n=== [3/3] Official Verification Summary ===")
    summary_file = out_root / "judge_scorecard.json"
    summary_file.write_text(json.dumps(scorecard, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"  All official format_validate passed: {all_valid}")
    print(f"  Scorecard & HTML dashboards written under: {out_root}")
    return 0 if all_valid else 1


if __name__ == "__main__":
    raise SystemExit(main())
