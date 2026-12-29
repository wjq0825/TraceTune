"""Real-board end-to-end & live JLCEDA Pro integration tests for TraceTune.

Validates TraceTune against the genuine 4-layer JLCEDA Pro V4.1.140 `.eprj3` folder
project under `examples/case5_real_eprj3/` (11 real LCSC devices, embedded SYMBOL /
FOOTPRINT / DEVICE / COMPONENT / PAD_NET / LAYER / LAYER_PHYS / VIA / POUR / POURED /
RULE records, equal-length 4-bit bus `HS_DATA_BUS` across L1+L16, and coupled
differential pair `HS_DIFF_PAIR` on L1).

Live `lceda-pro.exe` tests automatically skip only when `lceda-pro.exe` is unavailable
(e.g. headless Linux CI), and ALWAYS close/destroy any opened CLI session in `finally`.
"""

from __future__ import annotations

import base64
import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from tracetune.analyzer import analyze_board
from tracetune.codec import find_epcb2_files, load_epcb2
from tracetune.constraints import run_all_constraint_checks
from tracetune.diff import compute_semantic_diff
from tracetune.impedance import audit_board_impedance
from tracetune.lceda_bridge import LcedaBridge, discover_lceda_executable
from tracetune.live_workflow import verify_live_project
from tracetune.meander import MeanderConfig, tune_equal_length_group

REPO_ROOT = Path(__file__).resolve().parents[1]
CASE5_DIR = REPO_ROOT / "examples" / "case5_real_eprj3"
LCEDA_EXE = discover_lceda_executable()


def _run_lceda_json(exe: Path, args: list[str], timeout_s: int = 90) -> dict:
    proc = subprocess.run(
        [str(exe), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout_s,
    )
    stdout = proc.stdout.strip()
    for line in reversed(stdout.splitlines()):
        s = line.strip()
        if s.startswith("{") and s.endswith("}"):
            return json.loads(s)
    raise AssertionError(
        f"lceda-pro {' '.join(args)} returned non-JSON (rc={proc.returncode}): {stdout[:400]} | {proc.stderr[:400]}"
    )


def _open_and_run_live_drc(exe: Path, project_dir: Path, capture_png: bool = False) -> dict:
    manifests = sorted(project_dir.glob("*.eprj3"))
    assert manifests, f"No .eprj3 manifest found in {project_dir}"
    open_resp = _run_lceda_json(exe, ["open", "--path", str(manifests[0].resolve()), "--headless", "true"])
    assert open_resp.get("ok"), f"open failed: {open_resp}"
    session_id = str(open_resp["value"]["sessionId"])

    js = r"""
let info = null;
for (let k = 0; k < 24; k++) {
  info = await eda.dmt_Project.getCurrentProjectInfo();
  if (info && info.uuid && info.data && info.data.length > 0) break;
  await new Promise((res) => eda.sys_Timer.setTimeoutTimer('test-w-' + k, 500, res));
}
if (!info || !info.uuid || !info.data || info.data.length === 0) {
  return { loaded: false, reason: 'Project info not ready' };
}
const board = info.data.find((b) => b?.pcb?.name === 'PCB1') || info.data[0];
const tabId = await eda.dmt_EditorControl.openDocument(board.pcb.uuid);
await eda.dmt_EditorControl.activateDocument(tabId);
const ready = await eda.dmt_EditorControl.waitForDocumentReady(tabId, 25000);
await eda.pcb_Layer.selectLayer(1);
await eda.pcb_Document.zoomToBoardOutline();
await new Promise((res) => eda.sys_Timer.setTimeoutTimer('test-paint', 1200, res));

const drcPassed = await eda.pcb_Drc.check(true, false, false);
const drcDetail = await eda.pcb_Drc.checkDetailed({ includeGroups: true });
const nativeLengths = {};
for (const n of ['BUS_D0', 'BUS_D1', 'BUS_D2', 'BUS_D3', 'DIFF_P', 'DIFF_N']) {
  nativeLengths[n] = await eda.pcb_Net.getNetLength(n);
}
let pngSize = 0;
if (__CLI__.args && __CLI__.args.capturePng) {
  const blob = await eda.dmt_EditorControl.getCurrentRenderedAreaImage(tabId);
  if (blob) {
    const b64 = await new Promise((resolve) => {
      const fr = new FileReader();
      fr.onload = () => resolve(String(fr.result).split(',')[1] || '');
      fr.readAsDataURL(blob);
    });
    pngSize = b64.length > 0 ? blob.size : 0;
  }
}
return {
  loaded: true,
  ready,
  drcPassed,
  totalCount: drcDetail?.totalCount,
  groups: drcDetail?.groups,
  nativeLengths,
  pngSize,
};
"""
    with tempfile.NamedTemporaryFile("w", suffix=".js", encoding="utf-8", delete=False) as tf:
        tf.write(js)
        code_file = Path(tf.name)
    try:
        resp = _run_lceda_json(
            exe,
            [
                "invoke",
                "--session",
                session_id,
                "--code-file",
                str(code_file),
                "--args",
                json.dumps({"capturePng": capture_png}),
                "--timeout",
                "60000",
            ],
            timeout_s=90,
        )
        assert resp.get("ok"), f"invoke failed: {resp}"
        return resp["value"]
    finally:
        code_file.unlink(missing_ok=True)
        _run_lceda_json(exe, ["session", "close", "--session", session_id, "--destroy"])


class TestRealEprj3Board(unittest.TestCase):
    """Offline + lossless parsing, tuning, and impedance tests on genuine `.eprj3` files."""

    def test_project_structure_and_lossless_roundtrip(self) -> None:
        self.assertTrue(CASE5_DIR.is_dir(), f"Missing real .eprj3 demo folder: {CASE5_DIR}")
        manifests = sorted(CASE5_DIR.glob("*.eprj3"))
        esch_files = sorted((CASE5_DIR / "sch").rglob("*.esch2"))
        epcb_files = find_epcb2_files(CASE5_DIR, board_name="PCB1")

        self.assertGreaterEqual(len(manifests), 1, "Expected genuine .eprj3 manifest")
        self.assertGreaterEqual(len(esch_files), 1, "Expected genuine .esch2 schematic")
        self.assertEqual(len(epcb_files), 1, "Expected PCB1.epcb2")

        epcb = epcb_files[0]
        raw_original = epcb.read_text(encoding="utf-8")
        doc = load_epcb2(epcb)

        # Verify genuine embedded multi-document structure from JLCEDA Pro
        sec_types = [s.doc_type.upper() for s in doc.sections]
        self.assertIn("SYMBOL", sec_types)
        self.assertIn("FOOTPRINT", sec_types)
        self.assertIn("DEVICE", sec_types)
        self.assertIn("PCB", sec_types)

        # Verify real PCB template & hardware records exist
        self.assertGreaterEqual(len(doc.iter_pcb_records("COMPONENT")), 11)
        self.assertGreaterEqual(len(doc.iter_pcb_records("PAD_NET")), 30)
        self.assertGreaterEqual(len(doc.iter_pcb_records("VIA")), 6)
        self.assertGreaterEqual(len(doc.iter_pcb_records("POUR")), 1)
        self.assertGreaterEqual(len(doc.iter_pcb_records("LAYER_PHYS")), 5)

        # Untouched write must preserve every single line verbatim (only LF normalized)
        with tempfile.TemporaryDirectory() as td:
            out_path = Path(td) / "roundtrip.epcb2"
            doc.write(out_path)
            raw_roundtrip = out_path.read_text(encoding="utf-8")
            self.assertEqual(raw_original.splitlines(), raw_roundtrip.splitlines())

    def test_analyze_impedance_and_tune_real_board(self) -> None:
        epcb = find_epcb2_files(CASE5_DIR, board_name="PCB1")[0]
        before_doc = load_epcb2(epcb)
        before_rep = analyze_board(before_doc)

        # Verify real equal-length bus & differential pair detection and skew
        eq_map = {g.group_name: g for g in before_rep.equal_length_groups}
        dp_map = {d.group_name: d for d in before_rep.differential_pairs}
        self.assertIn("HS_DATA_BUS", eq_map)
        self.assertIn("HS_DIFF_PAIR", dp_map)
        self.assertEqual(len(eq_map["HS_DATA_BUS"].members), 4)
        self.assertEqual(len(dp_map["HS_DIFF_PAIR"].members), 2)
        self.assertGreater(eq_map["HS_DATA_BUS"].skew_mil, 200.0)
        self.assertGreater(dp_map["HS_DIFF_PAIR"].skew_mil, 35.0)

        # Verify BUS_D3 routes across BOTH Top (L1) and Inner2 (L16)
        d3_layers = before_rep.net_stats["BUS_D3"].layer_lengths_mil
        self.assertIn(1, d3_layers)
        self.assertIn(16, d3_layers)

        # Verify IPC-2141 impedance audit runs cleanly on real LAYER_PHYS records
        imp = audit_board_impedance(before_doc)
        self.assertGreaterEqual(len(imp["impedances"]), 6)
        self.assertIn("diff_impedances", imp)
        self.assertGreaterEqual(len(imp["diff_impedances"]), 1)

        # Tune both groups and confirm skew drops to ~0 mil with lossless non-LINE preservation
        tuned_doc = load_epcb2(epcb)
        cfg = MeanderConfig(mode="length", target_group_skew_mil=5.0, target_diff_skew_mil=2.0)
        bus_res = tune_equal_length_group(tuned_doc, "HS_DATA_BUS", cfg=cfg)
        dp_res = tune_equal_length_group(tuned_doc, "HS_DIFF_PAIR", cfg=cfg)

        self.assertLessEqual(bus_res.after_skew_mil, 1.0)
        self.assertLessEqual(dp_res.after_skew_mil, 1.0)

        after_rep = analyze_board(tuned_doc)
        after_viols = run_all_constraint_checks(tuned_doc, after_rep)
        error_rules = [v.rule for v in after_viols if v.severity == "ERROR"]
        self.assertNotIn("EXCESS_SKEW", error_rules)
        self.assertNotIn("DIFF_PAIR_SKEW", error_rules)

        diff = compute_semantic_diff(before_doc, tuned_doc)
        self.assertTrue(diff.non_line_records_identical)
        self.assertEqual({m.net_name for m in diff.modified_nets}, {"BUS_D1", "BUS_D2", "BUS_D3", "DIFF_N"})

        # Also verify ToF delay-matching mode (`mode="delay"`) compensates L1 microstrip vs L16 stripline!
        delay_doc = load_epcb2(epcb)
        delay_cfg = MeanderConfig(mode="delay", target_group_skew_ps=1.0, max_amplitude_mil=120.0)
        delay_res = tune_equal_length_group(delay_doc, "HS_DATA_BUS", cfg=delay_cfg)
        self.assertLess(delay_res.after_skew_ps, delay_res.before_skew_ps)
        self.assertLessEqual(delay_res.after_skew_ps, 2.0)


@unittest.skipUnless(LCEDA_EXE is not None, "lceda-pro executable not available in environment")
class TestRealEprj3LiveJlcEda(unittest.TestCase):
    """Live JLCEDA Pro CLI `format validate` + headless native `eda.pcb_Drc` E2E verification."""

    def test_tuned_real_board_passes_format_validate_and_native_pcb_drc(self) -> None:
        assert LCEDA_EXE is not None
        bridge = LcedaBridge(executable=LCEDA_EXE)
        epcb = find_epcb2_files(CASE5_DIR, board_name="PCB1")[0]

        with tempfile.TemporaryDirectory(prefix="tracetune_live_test_") as td:
            tuned_proj = Path(td) / "case5_real_eprj3_tuned"
            shutil.copytree(CASE5_DIR, tuned_proj)
            tuned_epcb = tuned_proj / "pcb" / "PCB1.epcb2"

            # Tune in-place inside temp copy
            doc = load_epcb2(tuned_epcb)
            cfg = MeanderConfig(mode="length", target_group_skew_mil=5.0, target_diff_skew_mil=2.0)
            tune_equal_length_group(doc, "HS_DATA_BUS", cfg=cfg)
            tune_equal_length_group(doc, "HS_DIFF_PAIR", cfg=cfg)
            doc.write(tuned_epcb)

            # 1. Official `lceda-pro format validate` check
            #    - Lenient mode must report ok=True and 0 errors.
            #    - Strict mode must report 0 errors on any TraceTune LINE record (only JLCEDA's
            #      4 untouched template PREFERENCE/PRIMITIVE records may lack optional UI fields).
            val_lenient = bridge.format_validate(tuned_epcb, lenient=True)
            self.assertTrue(val_lenient.ok)
            self.assertIsInstance(val_lenient.value, dict)
            self.assertTrue(val_lenient.value.get("ok"), f"Lenient validate failed: {val_lenient.value}")
            self.assertEqual(val_lenient.value["summary"]["error"], 0)

            val_strict = bridge.format_validate(tuned_epcb, lenient=False)
            self.assertTrue(val_strict.ok)
            strict_line_errors = [
                p
                for p in val_strict.value.get("problems", [])
                if p.get("severity") == "error" and p.get("type") not in ("PREFERENCE", "PRIMITIVE")
            ]
            self.assertEqual(
                strict_line_errors,
                [],
                f"Unexpected strict schema errors on TraceTune-modified/signal records: {strict_line_errors}",
            )

            # 2. Verify TraceTune's own `verify_live_project()` wrapper end-to-end
            #    (format validate + headless native `eda.pcb_Drc.check(true, false, false)` + PNG render)
            shot_path = Path(td) / "verify_live_wrapper.png"
            wf = verify_live_project(
                tuned_proj,
                lceda_bin=LCEDA_EXE,
                run_native_drc=True,
                screenshot_out=shot_path,
                lenient=True,
            )
            self.assertTrue(wf.get("available"))
            self.assertTrue(wf.get("all_format_valid"))
            self.assertTrue(wf.get("native_drc", {}).get("ok"))
            self.assertTrue(
                wf.get("native_drc", {}).get("value", {}).get("passed"),
                f"verify_live_project native DRC failed: {wf.get('native_drc')}",
            )
            self.assertTrue(shot_path.is_file(), f"Screenshot not saved: {wf.get('screenshot')}")
            self.assertGreater(shot_path.stat().st_size, 20000)

            # 3. Open a fresh copy to verify JLCEDA's native `eda.pcb_Net.getNetLength()`
            #    agrees with TraceTune's tuned lengths to < 0.5 mil (fresh path avoids .eprj3 watcher lock)
            tuned_proj_len = Path(td) / "case5_real_eprj3_lengths"
            shutil.copytree(tuned_proj, tuned_proj_len)
            live_after = _open_and_run_live_drc(LCEDA_EXE, tuned_proj_len, capture_png=False)
            self.assertTrue(live_after.get("loaded"), f"Project failed to load: {live_after}")
            self.assertTrue(live_after.get("ready"), f"PCB tab not ready: {live_after}")
            self.assertTrue(
                live_after.get("drcPassed"),
                f"Expected native JLCEDA Pro PCB DRC PASS after TraceTune, got: {live_after}",
            )
            self.assertEqual(live_after.get("totalCount"), 0)

            lens = live_after["nativeLengths"]
            bus_vals = [lens[n] for n in ("BUS_D0", "BUS_D1", "BUS_D2", "BUS_D3")]
            diff_vals = [lens["DIFF_P"], lens["DIFF_N"]]
            self.assertLess(max(bus_vals) - min(bus_vals), 0.5, f"Native bus skew too large: {lens}")
            self.assertLess(max(diff_vals) - min(diff_vals), 0.5, f"Native diff skew too large: {lens}")


if __name__ == "__main__":
    unittest.main()
