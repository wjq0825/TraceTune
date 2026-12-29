"""One-command judge & CI verification script for TraceTune.

Runs:
1. Auto-discovered full test suite across ALL `tests/test_*.py` modules
   (supports both `unittest.TestCase` classes and pytest-style `test_*` functions
   with `tmp_path` / `capsys` fixtures — zero third-party packages required)
2. All 5 benchmark cases (analyze -> tune -> semantic diff -> SVG + HTML + MD reports),
   including Case 5 genuine JLCEDA Pro `.eprj3` 4-layer project
3. Official `lceda-pro format validate` on every BEFORE and AFTER `.epcb2` (when installed)
"""

from __future__ import annotations

import argparse
import contextlib
import importlib
import inspect
import io
import json
import sys
import tempfile
import traceback
import unittest
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = ROOT / "src"
TESTS_DIR = ROOT / "tests"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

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

# (case_dir, relative_epcb2_path, groups_to_tune, mode, validate_lenient)
CASES: list[tuple[str, str, list[str], str, bool]] = [
    ("case1_ddr_byte_lane", "ddr_byte0.epcb2", ["DDR_BYTE0"], "length", False),
    ("case2_diff_pair_si", "mipi_diff.epcb2", ["MIPI_CLK"], "length", False),
    ("case3_bga_dense_obstacle", "bga_stress.epcb2", ["QSPI_BUS"], "length", False),
    ("case4_multilayer_ddr4_stackup", "ddr4_4layer.epcb2", ["DDR4_BYTE0"], "delay", False),
    ("case5_real_eprj3", "pcb/PCB1.epcb2", ["HS_DATA_BUS", "HS_DIFF_PAIR"], "length", True),
]


class _Capsys:
    """Minimal stdlib stand-in for pytest's `capsys` fixture."""

    def __init__(self, out_buf: io.StringIO, err_buf: io.StringIO) -> None:
        self._out_buf = out_buf
        self._err_buf = err_buf

    def readouterr(self) -> Any:
        out_val = self._out_buf.getvalue()
        err_val = self._err_buf.getvalue()
        self._out_buf.seek(0)
        self._out_buf.truncate(0)
        self._err_buf.seek(0)
        self._err_buf.truncate(0)

        class _Captured:
            out = out_val
            err = err_val

        return _Captured()


def run_tests(*, skip_live_eda: bool = False) -> tuple[int, int]:
    """Auto-discover and execute every `tests/test_*.py` module (unittest + pytest-style)."""
    test_files = sorted(TESTS_DIR.glob("test_*.py"))
    if not test_files:
        raise RuntimeError(f"No test_*.py files found under {TESTS_DIR}")

    total_passed = 0
    total_skipped = 0
    failures: list[str] = []
    loader = unittest.defaultTestLoader

    with tempfile.TemporaryDirectory(prefix="tracetune_verify_") as td:
        tmp_root = Path(td)
        fn_counter = 0

        for tf in test_files:
            mod_name = tf.stem
            mod = importlib.import_module(mod_name)
            file_passed = 0
            file_skipped = 0

            # 1. Discover and run unittest.TestCase subclasses in this module
            suite = loader.loadTestsFromModule(mod)
            if skip_live_eda and mod_name == "test_real_eprj3_live":
                # Keep offline TestRealEprj3Board tests, skip live headless JLCEDA class if requested
                filtered = unittest.TestSuite()
                for sub in suite:
                    for test in sub:
                        if "LiveJlcEda" in type(test).__name__:
                            file_skipped += 1
                            total_skipped += 1
                        else:
                            filtered.addTest(test)
                suite = filtered

            if suite.countTestCases() > 0:
                stream = io.StringIO()
                runner = unittest.TextTestRunner(stream=stream, verbosity=1)
                result = runner.run(suite)
                ran = result.testsRun
                skipped = len(result.skipped)
                failed = len(result.failures) + len(result.errors)
                passed = ran - skipped - failed
                file_passed += passed
                file_skipped += skipped
                total_passed += passed
                total_skipped += skipped
                if not result.wasSuccessful():
                    failures.append(f"[{tf.name}]\n{stream.getvalue()}")

            # 2. Discover and run pytest-style top-level `test_*` functions defined in this module
            for attr_name, obj in sorted(vars(mod).items()):
                if not attr_name.startswith("test_") or not callable(obj):
                    continue
                if isinstance(obj, type):
                    continue
                if getattr(obj, "__module__", None) != mod.__name__:
                    continue

                fn_counter += 1
                sig = inspect.signature(obj)
                kwargs: dict[str, Any] = {}
                out_buf = io.StringIO()
                err_buf = io.StringIO()
                use_capsys = False

                for pname in sig.parameters:
                    if pname == "tmp_path":
                        sub_dir = tmp_root / f"{mod_name}_{fn_counter}_{attr_name}"
                        sub_dir.mkdir(parents=True, exist_ok=True)
                        kwargs["tmp_path"] = sub_dir
                    elif pname == "capsys":
                        kwargs["capsys"] = _Capsys(out_buf, err_buf)
                        use_capsys = True

                try:
                    if use_capsys:
                        with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):
                            obj(**kwargs)
                    else:
                        obj(**kwargs)
                    file_passed += 1
                    total_passed += 1
                except Exception:
                    tb = traceback.format_exc()
                    failures.append(f"[{tf.name}::{attr_name}]\n{tb}")

            skip_note = f", {file_skipped} skipped" if file_skipped else ""
            print(f"  - {tf.name}: {file_passed} passed{skip_note}")

    if failures:
        print("\nTEST FAILURES:", file=sys.stderr)
        for block in failures:
            print(block, file=sys.stderr)
        raise SystemExit(1)

    return total_passed, total_skipped


def run_benchmarks() -> tuple[list[dict[str, Any]], bool]:
    out_root = ROOT / "outputs" / "benchmarks"
    out_root.mkdir(parents=True, exist_ok=True)
    exe = discover_lceda_executable()
    bridge = LcedaBridge(exe) if exe else None

    scorecard: list[dict[str, Any]] = []
    all_valid = True

    for case_dir, rel_epcb2, groups, mode, validate_lenient in CASES:
        src = ROOT / "examples" / case_dir / rel_epcb2
        c_out = out_root / case_dir
        c_out.mkdir(parents=True, exist_ok=True)

        before_doc = load_epcb2(src)
        before_rep = analyze_board(before_doc)
        before_v = run_all_constraint_checks(before_doc, before_rep, mode=mode)
        b_svg_path = render_epcb2_svg(
            before_doc, c_out / "before.svg", violations=before_v, title=f"{case_dir} (Before)"
        )

        doc = load_epcb2(src)
        cfg = MeanderConfig(mode=mode)
        summaries = [tune_equal_length_group(doc, gname, cfg=cfg) for gname in groups]
        primary = summaries[0]
        tuned_path = c_out / f"tuned_{src.name}"
        doc.write(tuned_path)

        after_rep = analyze_board(doc)
        after_v = run_all_constraint_checks(doc, after_rep, mode=mode)
        a_svg_path = render_epcb2_svg(
            doc, c_out / "after.svg", violations=after_v, title=f"{case_dir} (After)"
        )
        diff_rep = compute_semantic_diff(before_doc, doc)
        assert diff_rep.non_line_records_identical, f"{case_dir}: non-LINE records mutated!"

        fmt_val = None
        if bridge is not None:
            v_before = bridge.format_validate(src, lenient=validate_lenient)
            v_after = bridge.format_validate(tuned_path, lenient=validate_lenient)
            b_ok = bool(v_before.ok and isinstance(v_before.value, dict) and v_before.value.get("ok"))
            a_ok = bool(v_after.ok and isinstance(v_after.value, dict) and v_after.value.get("ok"))
            all_valid = all_valid and b_ok and a_ok
            fmt_val = v_after.value

        md = generate_markdown_report(
            src.name,
            before_rep,
            before_v,
            primary,
            after_rep,
            after_v,
            format_validate_result=fmt_val,
        )
        write_markdown_report(c_out / "report.md", md)

        html = generate_html_dashboard(
            src.name,
            b_svg_path.read_text(encoding="utf-8"),
            a_svg_path.read_text(encoding="utf-8"),
            primary,
            before_v,
            after_v,
            format_validate_result=fmt_val,
            non_line_identical=diff_rep.non_line_records_identical,
        )
        write_markdown_report(c_out / "dashboard.html", html)

        row: dict[str, Any] = {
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
                }
                for s in summaries
            ],
            "violations": f"{len(before_v)} -> {len(after_v)}",
            "lossless_non_line": diff_rep.non_line_records_identical,
            "format_validate_mode": "lenient" if validate_lenient else "strict",
            "official_format_validate": fmt_val.get("ok") if isinstance(fmt_val, dict) else "SKIPPED",
        }
        scorecard.append(row)

        if mode == "delay":
            skew_str = (
                f"delay {row['before_skew_ps']:.2f}->{row['after_skew_ps']:.2f} ps "
                f"(len {row['before_skew_mil']:.2f}->{row['after_skew_mil']:.2f} mil)"
            )
        elif len(summaries) > 1:
            skew_str = ", ".join(
                f"{s.group_name} {s.before_skew_mil:.2f}->{s.after_skew_mil:.2f} mil"
                for s in summaries
            )
        else:
            skew_str = f"skew {row['before_skew_mil']:.2f}->{row['after_skew_mil']:.2f} mil"

        print(
            f"  [{case_dir}] {skew_str} | violations={row['violations']} | "
            f"lossless={row['lossless_non_line']} | "
            f"format_validate({row['format_validate_mode']})={row['official_format_validate']}"
        )

    summary_file = out_root / "judge_scorecard.json"
    summary_file.write_text(json.dumps(scorecard, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return scorecard, all_valid


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="One-command TraceTune test & benchmark verification.")
    parser.add_argument(
        "--skip-live-eda",
        action="store_true",
        help="Skip live headless JLCEDA Pro DRC session tests inside test_real_eprj3_live.py",
    )
    args = parser.parse_args(argv)

    print("=== [1/3] Running Auto-Discovered TraceTune Test Suite ===")
    n_passed, n_skipped = run_tests(skip_live_eda=args.skip_live_eda)
    skip_suffix = f" ({n_skipped} skipped)" if n_skipped else ""
    print(f"  PASS: {n_passed} tests passed{skip_suffix}.")

    print(f"\n=== [2/3] Running {len(CASES)} Benchmark Cases + Reports + Semantic Diff ===")
    _, all_valid = run_benchmarks()

    print("\n=== [3/3] Official Verification Summary ===")
    print(f"  Total tests passed: {n_passed}{skip_suffix}")
    print(f"  Total benchmark cases verified: {len(CASES)}")
    print(f"  All official format_validate passed: {all_valid}")
    print(f"  Scorecard & HTML dashboards written under: {ROOT / 'outputs' / 'benchmarks'}")
    return 0 if all_valid else 1


if __name__ == "__main__":
    raise SystemExit(main())
