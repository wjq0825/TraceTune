"""Unit and integration tests for TraceTune Hardware-CI Quality Gate (`tracetune.ci_gate`).

Verifies:
- SARIF 2.1.0 structural validity, rule catalog coverage, fingerprints, and exact line mapping
- GitHub PR Summary Markdown rendering (badge, scorecard, skew table, top violations, $GITHUB_STEP_SUMMARY)
- Strict exit codes (0 pass / 1 gate fail / 2 target missing) for constraint errors, warnings,
  impedance out-of-spec, DDR/high-speed timing budgets, and optional `lceda-pro format validate`
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from tracetune import __version__
from tracetune.ci_gate import (
    SARIF_SCHEMA_URI,
    GateConfig,
    main as ci_gate_main,
    render_pr_summary_markdown,
    run_ci_gate,
    to_sarif_dict,
    write_sarif,
)
from tracetune.codec import load_epcb2
from tracetune.lceda_bridge import CliResponse, discover_lceda_executable
from tracetune.meander import MeanderConfig, tune_equal_length_group

CLEAN_50OHM_EPCB2 = "\n".join(
    [
        '{"type":"DOCHEAD","ticket":1,"id":"doc_clean"}||{"docType":"PCB","uuid":"pcb_clean_001"}|',
        '{"type":"META","ticket":2,"id":"META"}||{"title":"clean_board","uuid":"pcb_clean_001","board":"Board1","parent":"","source":"","zIndex":0}|',
        '{"type":"CANVAS","ticket":3,"id":"CANVAS"}||{"originX":0,"originY":0,"unit":"mil","gridXSize":10,"gridYSize":10,"snapXSize":5,"snapYSize":5,"gridType":"DOT","multiGridType":"NONE","highlightValue":0.5,"layerBrightness":1}|',
        '{"type":"POLY","ticket":4,"id":"outline_clean_01"}||{"partitionId":"","groupId":0,"netName":"","layerId":11,"width":10,"path":[0,0,"L",1200,0,1200,600,0,600,0,0],"locked":true,"zIndex":-1,"polyType":"NORMAL"}|',
        '{"type":"NET","ticket":5,"id":"[\\"NET\\",\\"BUS_D0\\"]"}||{"netType":null,"specialColor":null,"retLine":true,"differentialName":null,"isPositiveNet":false,"equalLengthGroupName":"BUS0"}|',
        '{"type":"NET","ticket":6,"id":"[\\"NET\\",\\"BUS_D1\\"]"}||{"netType":null,"specialColor":null,"retLine":true,"differentialName":null,"isPositiveNet":false,"equalLengthGroupName":"BUS0"}|',
        '{"type":"LINE","ticket":7,"id":"a100000000000001"}||{"partitionId":"","groupId":0,"netName":"BUS_D0","layerId":1,"startX":100,"startY":120,"endX":700,"endY":120,"width":6.5,"locked":false,"zIndex":-1}|',
        '{"type":"LINE","ticket":8,"id":"a100000000000002"}||{"partitionId":"","groupId":0,"netName":"BUS_D1","layerId":1,"startX":100,"startY":220,"endX":700,"endY":220,"width":6.5,"locked":false,"zIndex":-1}|',
    ]
) + "\n"

WARNING_ONLY_EPCB2 = "\n".join(
    [
        '{"type":"DOCHEAD","ticket":1,"id":"doc_warn"}||{"docType":"PCB","uuid":"pcb_warn_001"}|',
        '{"type":"META","ticket":2,"id":"META"}||{"title":"warn_board","uuid":"pcb_warn_001","board":"Board1","parent":"","source":"","zIndex":0}|',
        '{"type":"POLY","ticket":3,"id":"outline_warn_01"}||{"partitionId":"","groupId":0,"netName":"","layerId":11,"width":10,"path":[0,0,"L",1200,0,1200,600,0,600,0,0],"locked":true,"zIndex":-1,"polyType":"NORMAL"}|',
        '{"type":"NET","ticket":4,"id":"[\\"NET\\",\\"SIG_90\\"]"}||{"netType":null,"specialColor":null,"retLine":true,"differentialName":null,"isPositiveNet":false,"equalLengthGroupName":null}|',
        '{"type":"LINE","ticket":5,"id":"b100000000000001"}||{"partitionId":"","groupId":0,"netName":"SIG_90","layerId":1,"startX":100,"startY":120,"endX":500,"endY":120,"width":6.5,"locked":false,"zIndex":-1}|',
        '{"type":"LINE","ticket":6,"id":"b100000000000002"}||{"partitionId":"","groupId":0,"netName":"SIG_90","layerId":1,"startX":500,"startY":120,"endX":500,"endY":320,"width":6.5,"locked":false,"zIndex":-1}|',
    ]
) + "\n"


class TestCiGate(unittest.TestCase):
    def test_flawed_boards_fail_gate_and_emit_valid_sarif_2_1_0(self) -> None:
        case1 = REPO_ROOT / "examples" / "case1_ddr_byte_lane" / "ddr_byte0.epcb2"
        case2 = REPO_ROOT / "examples" / "case2_diff_pair_si" / "mipi_diff.epcb2"
        cfg = GateConfig(validate_format="off", repo_root=REPO_ROOT)

        report = run_ci_gate([case1, case2], cfg=cfg)
        self.assertFalse(report.passed)
        self.assertEqual(report.exit_code, 1)
        self.assertGreater(report.total_errors, 0)
        self.assertGreater(report.total_warnings, 0)
        self.assertGreaterEqual(report.total_timing_failures, 1)
        self.assertGreater(report.total_impedance_out_of_spec, 0)
        self.assertTrue(report.failure_reasons)

        with tempfile.TemporaryDirectory() as td:
            sarif_path = Path(td) / "tracetune.sarif"
            write_sarif(report, sarif_path)
            sarif = json.loads(sarif_path.read_text(encoding="utf-8"))

        self.assertEqual(sarif["$schema"], SARIF_SCHEMA_URI)
        self.assertEqual(sarif["version"], "2.1.0")
        self.assertEqual(len(sarif["runs"]), 1)

        run = sarif["runs"][0]
        driver = run["tool"]["driver"]
        self.assertEqual(driver["name"], "TraceTune")
        self.assertEqual(driver["version"], __version__)
        self.assertEqual(driver["informationUri"], "https://github.com/wjq0825/TraceTune")
        rules = driver["rules"]
        rule_ids = [r["id"] for r in rules]

        results = run["results"]
        self.assertGreater(len(results), 5)

        seen_rules = set()
        for res in results:
            rid = res["ruleId"]
            seen_rules.add(rid)
            self.assertIn(rid, rule_ids)
            self.assertEqual(rules[res["ruleIndex"]]["id"], rid)
            self.assertIn(res["level"], ("error", "warning", "note"))
            self.assertTrue(res["message"]["text"].strip())
            loc = res["locations"][0]["physicalLocation"]
            uri = loc["artifactLocation"]["uri"]
            self.assertNotIn("\\", uri)
            self.assertFalse(uri.startswith("/"))
            self.assertGreaterEqual(loc["region"]["startLine"], 1)
            self.assertIn("primaryLocationLineHash", res["partialFingerprints"])

        for expected_rule in (
            "EXCESS_SKEW",
            "DIFF_PAIR_SKEW",
            "SPLIT_PLANE_CROSSING",
            "3W_CROSSTALK",
            "SHARP_CORNER",
            "IMPEDANCE_OUT_OF_SPEC",
            "TIMING_BUDGET_EXCEEDED",
        ):
            self.assertIn(expected_rule, seen_rules)

        # Verify exact 1-based line mapping for PWM_NOISE 90-deg corner in case2 (lines 17-18)
        sharp_results = [r for r in results if r["ruleId"] == "SHARP_CORNER"]
        self.assertEqual(len(sharp_results), 1)
        sharp_line = sharp_results[0]["locations"][0]["physicalLocation"]["region"]["startLine"]
        self.assertIn(sharp_line, (17, 18))

        # Invocations should report executionSuccessful=True while noting gatePassed=False
        inv = run["invocations"][0]
        self.assertTrue(inv["executionSuccessful"])
        self.assertFalse(inv["properties"]["gatePassed"])

    def test_tuned_clean_board_passes_gate_with_zero_exit_code(self) -> None:
        case1 = REPO_ROOT / "examples" / "case1_ddr_byte_lane" / "ddr_byte0.epcb2"
        with tempfile.TemporaryDirectory() as td:
            work = Path(td)
            tuned = work / "tuned_ddr_byte0.epcb2"
            doc = load_epcb2(case1)
            tune_equal_length_group(doc, "DDR_BYTE0")
            doc.write(tuned)

            sarif_out = work / "after.sarif"
            summary_out = work / "summary.md"
            json_out = work / "gate.json"

            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = ci_gate_main(
                    [
                        str(tuned),
                        "--target-z0",
                        "55.0",
                        "--impedance-tolerance",
                        "10.0",
                        "--validate-format",
                        "auto",
                        "--sarif",
                        str(sarif_out),
                        "--summary",
                        str(summary_out),
                        "--json-out",
                        str(json_out),
                    ]
                )
            self.assertEqual(rc, 0, f"Expected pass, stdout:\n{buf.getvalue()}")

            sarif = json.loads(sarif_out.read_text(encoding="utf-8"))
            err_results = [r for r in sarif["runs"][0]["results"] if r["level"] == "error"]
            self.assertEqual(err_results, [])

            md = summary_out.read_text(encoding="utf-8")
            self.assertIn("PASS", md)
            self.assertIn("DDR_BYTE0", md)
            self.assertIn("DDR_DQS0", md)
            self.assertIn("0 constraint violations", md)

            gate_json = json.loads(json_out.read_text(encoding="utf-8"))
            self.assertTrue(gate_json["passed"])
            if discover_lceda_executable() is not None:
                self.assertEqual(gate_json["boards"][0]["format_validate"]["status"], "PASS")

    def test_impedance_gate_strict_vs_advisory(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            board = Path(td) / "clean.epcb2"
            board.write_text(CLEAN_50OHM_EPCB2, encoding="utf-8", newline="\n")

            # W=6.5 mil -> Z0 ~ 48.97 ohm: PASS for 50 ohm ±10%
            rep_pass = run_ci_gate([board], GateConfig(target_z0_ohm=50.0, validate_format="off"))
            self.assertTrue(rep_pass.passed)
            self.assertEqual(rep_pass.exit_code, 0)

            # Against 75 ohm target -> out-of-spec -> strict gate MUST FAIL (exit_code=1)
            rep_fail = run_ci_gate([board], GateConfig(target_z0_ohm=75.0, validate_format="off"))
            self.assertFalse(rep_fail.passed)
            self.assertEqual(rep_fail.exit_code, 1)
            self.assertEqual(rep_fail.total_errors, 0)
            self.assertEqual(rep_fail.total_impedance_out_of_spec, 2)

            # Advisory mode (max_impedance_out_of_spec=None) -> PASS while still reporting SARIF warning
            rep_adv = run_ci_gate(
                [board],
                GateConfig(
                    target_z0_ohm=75.0,
                    max_impedance_out_of_spec=None,
                    validate_format="off",
                ),
            )
            self.assertTrue(rep_adv.passed)
            sarif = to_sarif_dict(rep_adv)
            imp_results = [
                r for r in sarif["runs"][0]["results"] if r["ruleId"] == "IMPEDANCE_OUT_OF_SPEC"
            ]
            self.assertEqual(len(imp_results), 2)
            self.assertTrue(all(r["level"] == "warning" for r in imp_results))

    def test_diff_impedance_zdiff_gating_and_sarif(self) -> None:
        """Out-of-spec differential Zdiff must fail strict impedance gate & emit SARIF + Markdown."""
        case1 = REPO_ROOT / "examples" / "case1_ddr_byte_lane" / "ddr_byte0.epcb2"
        with tempfile.TemporaryDirectory() as td:
            tuned = Path(td) / "tuned_case1.epcb2"
            doc = load_epcb2(case1)
            tune_equal_length_group(doc, "DDR_BYTE0")
            doc.write(tuned)

            # Single-ended Z0 (~55.19 ohm) passes against 55 ohm, and Zdiff (~100.5 ohm) passes against 100 ohm
            rep_pass = run_ci_gate(
                [tuned],
                GateConfig(target_z0_ohm=55.0, target_zdiff_ohm=100.0, validate_format="off"),
            )
            self.assertTrue(rep_pass.passed)
            self.assertEqual(rep_pass.total_impedance_out_of_spec, 0)

            # Single-ended Z0 still passes (55 ohm), while Zdiff (~100.5 ohm) FAILS against 75 ohm ±10%
            rep_fail = run_ci_gate(
                [tuned],
                GateConfig(target_z0_ohm=55.0, target_zdiff_ohm=75.0, validate_format="off"),
            )
            self.assertFalse(rep_fail.passed)
            self.assertEqual(rep_fail.exit_code, 1)
            self.assertEqual(rep_fail.total_errors, 0)
            self.assertEqual(rep_fail.total_impedance_out_of_spec, 1)
            self.assertEqual(rep_fail.boards[0].diff_impedance_out_of_spec_count, 1)

            sarif = to_sarif_dict(rep_fail)
            diff_findings = [
                r
                for r in sarif["runs"][0]["results"]
                if r["ruleId"] == "IMPEDANCE_OUT_OF_SPEC"
                and r.get("properties", {}).get("diff_pair") == "DDR_DQS0"
            ]
            self.assertEqual(len(diff_findings), 1)
            self.assertEqual(diff_findings[0]["level"], "error")

            md = render_pr_summary_markdown(rep_fail)
            self.assertIn("`DDR_DQS0` (Diff)", md)

    def test_ddr4_timing_budget_gate_before_and_after_delay_tuning(self) -> None:
        case4 = REPO_ROOT / "examples" / "case4_multilayer_ddr4_stackup" / "ddr4_4layer.epcb2"
        # Before tuning at DDR4-3200: timing fails (> 5% of 312.5 ps UI)
        cfg = GateConfig(
            data_rate_mtps=3200.0,
            max_impedance_out_of_spec=None,
            validate_format="off",
        )
        before_rep = run_ci_gate([case4], cfg=cfg)
        self.assertFalse(before_rep.passed)
        self.assertEqual(before_rep.total_timing_failures, 1)
        sarif_before = to_sarif_dict(before_rep)
        timing_findings = [
            r for r in sarif_before["runs"][0]["results"] if r["ruleId"] == "TIMING_BUDGET_EXCEEDED"
        ]
        self.assertEqual(len(timing_findings), 1)
        self.assertEqual(timing_findings[0]["level"], "error")

        # After delay-mode tuning -> timing_fail_count drops to 0!
        with tempfile.TemporaryDirectory() as td:
            tuned = Path(td) / "tuned_case4.epcb2"
            doc = load_epcb2(case4)
            tune_equal_length_group(
                doc, "DDR4_BYTE0", cfg=MeanderConfig(mode="delay", target_group_skew_ps=1.0)
            )
            doc.write(tuned)
            after_rep = run_ci_gate([tuned], cfg=cfg)
            self.assertEqual(after_rep.total_timing_failures, 0)

    def test_warning_gate_advisory_vs_fail_on_warning(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            board = Path(td) / "warn_only.epcb2"
            board.write_text(WARNING_ONLY_EPCB2, encoding="utf-8", newline="\n")

            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc_default = ci_gate_main([str(board), "--validate-format", "off"])
            self.assertEqual(rc_default, 0)

            buf2 = io.StringIO()
            with contextlib.redirect_stdout(buf2):
                rc_strict = ci_gate_main(
                    [str(board), "--validate-format", "off", "--fail-on-warning"]
                )
            self.assertEqual(rc_strict, 1)

    def test_format_validate_require_missing_binary_and_mocked_problems(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            board = Path(td) / "clean.epcb2"
            board.write_text(CLEAN_50OHM_EPCB2, encoding="utf-8", newline="\n")

            # Case A: validate_format='require' with no lceda-pro binary -> FAIL + SARIF LCEDA_FORMAT_INVALID
            with mock.patch("tracetune.ci_gate.discover_lceda_executable", return_value=None):
                rep = run_ci_gate([board], GateConfig(validate_format="require"))
            self.assertFalse(rep.passed)
            self.assertEqual(rep.format_failures, 1)
            sarif = to_sarif_dict(rep)
            fmt_res = [
                r for r in sarif["runs"][0]["results"] if r["ruleId"] == "LCEDA_FORMAT_INVALID"
            ]
            self.assertEqual(len(fmt_res), 1)

            # Case B: mocked format_validate returning structured problem on fileLine=7
            fake_resp = CliResponse(
                ok=True,
                value={
                    "ok": False,
                    "summary": {"error": 1, "warning": 1, "info": 0},
                    "problems": [
                        {
                            "severity": "error",
                            "code": "INVALID_FIELD",
                            "message": "LINE.width must be positive",
                            "hint": "Set width > 0",
                            "fileLine": 7,
                        },
                        {
                            "severity": "warning",
                            "code": "DEPRECATED_ATTR",
                            "message": "Deprecated attribute",
                            "fileLine": 2,
                        },
                    ],
                },
            )
            fake_bridge = mock.MagicMock()
            fake_bridge.format_validate.return_value = fake_resp
            with (
                mock.patch("tracetune.ci_gate.discover_lceda_executable", return_value=Path("fake-lceda")),
                mock.patch("tracetune.ci_gate.LcedaBridge", return_value=fake_bridge),
            ):
                rep_prob = run_ci_gate([board], GateConfig(validate_format="require"))
            self.assertFalse(rep_prob.passed)
            self.assertEqual(rep_prob.format_failures, 1)
            sarif_prob = to_sarif_dict(rep_prob)
            fmt_err = [
                r for r in sarif_prob["runs"][0]["results"] if r["ruleId"] == "LCEDA_FORMAT_INVALID"
            ]
            fmt_warn = [
                r for r in sarif_prob["runs"][0]["results"] if r["ruleId"] == "LCEDA_FORMAT_WARNING"
            ]
            self.assertEqual(len(fmt_err), 1)
            self.assertEqual(fmt_err[0]["locations"][0]["physicalLocation"]["region"]["startLine"], 7)
            self.assertEqual(len(fmt_warn), 1)
            self.assertEqual(fmt_warn[0]["locations"][0]["physicalLocation"]["region"]["startLine"], 2)

    def test_pr_summary_markdown_and_github_step_summary_env(self) -> None:
        case1 = REPO_ROOT / "examples" / "case1_ddr_byte_lane" / "ddr_byte0.epcb2"
        with tempfile.TemporaryDirectory() as td:
            gh_summary = Path(td) / "gh_step_summary.md"
            env_patch = {"GITHUB_STEP_SUMMARY": str(gh_summary)}
            buf = io.StringIO()
            with mock.patch.dict(os.environ, env_patch), contextlib.redirect_stdout(buf):
                rc = ci_gate_main(
                    [
                        str(case1),
                        "--validate-format",
                        "off",
                        "--repo-root",
                        str(REPO_ROOT),
                        "--github-step-summary",
                    ]
                )
            self.assertEqual(rc, 1)
            self.assertTrue(gh_summary.is_file())
            md = gh_summary.read_text(encoding="utf-8")
            self.assertIn("![TraceTune Hardware CI]", md)
            self.assertIn("FAIL", md)
            self.assertIn("## Gate Scorecard", md)
            self.assertIn("### Gate Failure Reasons", md)
            self.assertIn("## High-Speed Skew & Timing Summary", md)
            self.assertIn("## Top Violations", md)
            self.assertIn("EXCESS_SKEW", md)

            # Direct render API sanity check
            rep = run_ci_gate([case1], GateConfig(validate_format="off", repo_root=REPO_ROOT))
            md2 = render_pr_summary_markdown(rep, max_top_violations=1)
            self.assertIn("Showing top 1 of", md2)

    def test_subprocess_cli_exit_codes(self) -> None:
        env = os.environ.copy()
        env["PYTHONPATH"] = str(SRC_DIR)
        env["PYTHONUTF8"] = "1"

        # 1. Missing target -> exit code 2
        p_missing = subprocess.run(
            [sys.executable, "-m", "tracetune.ci_gate", str(REPO_ROOT / "no_such_board.epcb2")],
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=env,
        )
        self.assertEqual(p_missing.returncode, 2)

        # 2. Flawed board -> exit code 1
        case1 = REPO_ROOT / "examples" / "case1_ddr_byte_lane" / "ddr_byte0.epcb2"
        p_fail = subprocess.run(
            [
                sys.executable,
                "-m",
                "tracetune.ci_gate",
                str(case1),
                "--validate-format",
                "off",
                "--json",
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=env,
        )
        self.assertEqual(p_fail.returncode, 1)
        payload = json.loads(p_fail.stdout)
        self.assertFalse(payload["passed"])

        # 3. Clean 50-ohm board -> exit code 0
        with tempfile.TemporaryDirectory() as td:
            clean = Path(td) / "clean.epcb2"
            clean.write_text(CLEAN_50OHM_EPCB2, encoding="utf-8", newline="\n")
            p_pass = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "tracetune.ci_gate",
                    str(clean),
                    "--validate-format",
                    "off",
                    "--json",
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                env=env,
            )
            self.assertEqual(p_pass.returncode, 0, p_pass.stderr)
            payload_pass = json.loads(p_pass.stdout)
            self.assertTrue(payload_pass["passed"])

    def test_cli_ci_gate_subcommand_wiring(self) -> None:
        """Verify unified `py -m tracetune.cli ci-gate ...` subprocess entry point."""
        env = os.environ.copy()
        env["PYTHONPATH"] = str(SRC_DIR)
        env["PYTHONUTF8"] = "1"

        # 1. --help passes cleanly through cli.py ci-gate delegation
        p_help = subprocess.run(
            [sys.executable, "-m", "tracetune.cli", "ci-gate", "--help"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=env,
        )
        self.assertEqual(p_help.returncode, 0, p_help.stderr)
        self.assertIn("--sarif", p_help.stdout)
        self.assertIn("--summary", p_help.stdout)

        # 2. Flawed board fails with rc=1 via `tracetune.cli ci-gate`
        case1 = REPO_ROOT / "examples" / "case1_ddr_byte_lane" / "ddr_byte0.epcb2"
        p_fail = subprocess.run(
            [
                sys.executable,
                "-m",
                "tracetune.cli",
                "ci-gate",
                str(case1),
                "--validate-format",
                "off",
                "--json",
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=env,
        )
        self.assertEqual(p_fail.returncode, 1)
        self.assertFalse(json.loads(p_fail.stdout)["passed"])

        # 3. Clean 50-ohm board passes with rc=0 + generates SARIF & PR Summary via `tracetune.cli ci-gate`
        with tempfile.TemporaryDirectory() as td:
            work = Path(td)
            clean = work / "clean.epcb2"
            sarif_out = work / "cli_gate.sarif"
            summary_out = work / "cli_gate.md"
            clean.write_text(CLEAN_50OHM_EPCB2, encoding="utf-8", newline="\n")
            p_pass = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "tracetune.cli",
                    "ci-gate",
                    str(clean),
                    "--validate-format",
                    "off",
                    "--sarif",
                    str(sarif_out),
                    "--summary",
                    str(summary_out),
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                env=env,
            )
            self.assertEqual(p_pass.returncode, 0, p_pass.stderr)
            self.assertTrue(sarif_out.is_file())
            self.assertTrue(summary_out.is_file())
            self.assertEqual(json.loads(sarif_out.read_text(encoding="utf-8"))["version"], "2.1.0")
            self.assertIn("PASS", summary_out.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
