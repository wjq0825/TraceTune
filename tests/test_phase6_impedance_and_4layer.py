"""Phase 6 tests: IPC-2141 impedance/loss/DDR timing budget, Case 4 4-layer stackup, and tune --all."""

from __future__ import annotations

import json
from pathlib import Path

from tracetune.cli import main as cli_main
from tracetune.codec import load_epcb2
from tracetune.constraints import check_split_plane_crossings
from tracetune.impedance import audit_board_impedance, differential_zdiff, microstrip_z0, stripline_z0
from tracetune.lceda_bridge import LcedaBridge, discover_lceda_executable
from tracetune.mcp_server import handle_tool_call
from tracetune.meander import MeanderConfig, tune_equal_length_group


def test_ipc2141_microstrip_stripline_and_zdiff() -> None:
    # Typical JLCPCB 4-layer JLC04161H-7628: H=4.0 mil, T=1.378 mil, Er=4.4, W=6.5 mil -> ~51.3 ohm
    z0_m, eeff_m = microstrip_z0(6.5, 4.0, 1.378, 4.4)
    assert 48.0 <= z0_m <= 54.0
    assert 3.0 <= eeff_m <= 3.6

    # True IPC-2141 symmetric stripline: Case 4 L16 b=15.984 mil (H=7.992 each side), W=5, T=0.689, Er=4.4 -> ~53.44 ohm
    z0_s, eeff_s = stripline_z0(5.0, 15.984, 0.689, 4.4)
    assert 52.5 <= z0_s <= 54.5, f"Expected true IPC-2141 stripline Z0 ~53.44 ohm, got {z0_s:.2f}"
    assert eeff_s == 4.4

    # Tighter 50-ohm symmetric stripline: b=14.0 mil, W=5, T=0.689, Er=4.4 -> ~49.64 ohm
    z0_s50, _ = stripline_z0(5.0, 14.0, 0.689, 4.4)
    assert 48.5 <= z0_s50 <= 51.0

    # Microstrip edge-coupled Zdiff
    zdiff_m = differential_zdiff(z0_m, edge_gap_mil=6.0, h_mil=4.0, is_outer=True)
    assert 82.0 <= zdiff_m <= 96.0

    # Stripline edge-coupled Zdiff uses S/b (b=2*h): with Z0=53.44, S=5, h=8 (b=16) -> ~91.9 ohm
    zdiff_s = differential_zdiff(z0_s, edge_gap_mil=5.0, h_mil=8.0, is_outer=False)
    assert 88.0 <= zdiff_s <= 95.5, f"Expected stripline Zdiff ~91.9 ohm (using S/b), got {zdiff_s:.2f}"


def test_case4_4layer_ddr4_delay_tuning_and_impedance(tmp_path: Path) -> None:
    repo_root = Path(__file__).resolve().parents[1]
    case4 = repo_root / "examples" / "case4_multilayer_ddr4_stackup" / "ddr4_4layer.epcb2"
    doc = load_epcb2(case4)

    # 1. Verify inner-void split-plane crossing detected on L1 over L15 GND pour
    splits = check_split_plane_crossings(doc)
    assert len(splits) == 1
    assert splits[0].net_names == ["DDR4_DQ0_L1"]

    # 2. Audit impedance & DDR4-3200 timing budget BEFORE tuning
    imp_before = audit_board_impedance(doc, target_z0_ohm=50.0, data_rate_mtps=3200.0)
    assert len(imp_before["impedances"]) == 3
    # True IPC-2141 L16 stripline Z0 is ~53.44 ohm (within 50 ohm +/-10% spec!)
    l16_imp = next(i for i in imp_before["impedances"] if i["layer_id"] == 16)
    assert 52.0 <= l16_imp["z0_ohm"] <= 55.0
    assert imp_before["out_of_spec_count"] == 0
    tb_before = imp_before["timing_budgets"][0]
    assert tb_before["skew_ps"] > 15.0  # L1 microstrip vs L16 stripline velocity mismatch!
    assert tb_before["timing_pass"] is False

    # 3. Tune in delay mode -> must avoid ANT_KEEPOUT AND L15 GND cutout void, reducing delay skew <= 1.0 ps
    summary = tune_equal_length_group(doc, "DDR4_BYTE0", cfg=MeanderConfig(mode="delay", target_group_skew_ps=1.0))
    assert summary.after_skew_ps <= 1.0

    # Verify DDR4_DQ1_L1 avoided keepout y in [320, 410] AND introduced zero new split-plane crossings
    dq1_ys = [
        y
        for r in doc.iter_pcb_records("LINE")
        if r.body.get("netName") == "DDR4_DQ1_L1"
        for y in (float(r.body["startY"]), float(r.body["endY"]))
    ]
    assert max(dq1_ys) <= 300.01
    splits_after = check_split_plane_crossings(doc)
    assert len(splits_after) == 1, f"Tuning introduced new split-plane crossings: {splits_after}"

    # 4. Re-audit DDR4-3200 timing budget AFTER tuning -> PASS!
    imp_after = audit_board_impedance(doc, target_z0_ohm=50.0, data_rate_mtps=3200.0)
    assert imp_after["timing_budgets"][0]["timing_pass"] is True

    # 5. Official lceda-pro format validate on tuned 4-layer file -> 0 error / 0 warning
    out_path = tmp_path / "tuned_ddr4_4layer.epcb2"
    doc.write(out_path)
    if discover_lceda_executable() is not None:
        v = LcedaBridge().format_validate(out_path)
        assert v.ok and v.value["ok"] is True
        assert v.value["summary"]["error"] == 0
        assert v.value["summary"]["warning"] == 0


def test_cli_tune_all_and_mcp_impedance(tmp_path: Path, capsys) -> None:
    repo_root = Path(__file__).resolve().parents[1]
    case1 = repo_root / "examples" / "case1_ddr_byte_lane" / "ddr_byte0.epcb2"
    out = tmp_path / "batch_tuned.epcb2"

    rc = cli_main(["tune", str(case1), "--all", "-o", str(out), "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert len(payload["groups"]) >= 1
    assert out.exists()

    # Verify Case 1 --all produces clean group AND diff-pair skew with zero decoupling
    tuned_doc = load_epcb2(out)
    from tracetune.analyzer import analyze_board
    from tracetune.constraints import check_diff_pair_coupling
    rep = analyze_board(tuned_doc)
    assert rep.equal_length_groups[0].skew_mil <= 5.0
    assert rep.differential_pairs[0].skew_mil <= 2.0
    assert len(check_diff_pair_coupling(tuned_doc, rep)) == 0

    mcp_res = handle_tool_call("tracetune_check_impedance", {"target": str(out), "data_rate_mtps": 1600.0})
    assert len(mcp_res["impedances"]) >= 6
    assert len(mcp_res["diff_impedances"]) >= 1
    assert mcp_res["diff_impedances"][0]["diff_pair"] == "DDR_DQS0"
    assert mcp_res["timing_budgets"][0]["timing_pass"] is True
