"""Tests for geometry, SI constraint checks, and 45-deg obstacle-avoiding meander optimizer."""

from __future__ import annotations

import json
from pathlib import Path

from tracetune.analyzer import analyze_board
from tracetune.cli import main as cli_main
from tracetune.codec import load_epcb2
from tracetune.constraints import (
    check_3w_crosstalk,
    check_sharp_corners,
    check_split_plane_crossings,
    run_all_constraint_checks,
)
from tracetune.geometry import build_obstacle_index
from tracetune.lceda_bridge import LcedaBridge, discover_lceda_executable
from tracetune.meander import MeanderConfig, tune_equal_length_group


DDR_BOARD_EPCB2 = "\n".join(
    [
        '{"type":"DOCHEAD","ticket":1,"id":"doc_pcb"}||{"docType":"PCB","uuid":"pcb_ddr_001"}|',
        '{"type":"POLY","ticket":2,"id":"outline_00000001"}||{"partitionId":"","groupId":0,"netName":"","layerId":11,"width":10,"path":[0,0,"L",1200,0,1200,600,0,600,0,0],"locked":true,"zIndex":-1,"polyType":"NORMAL"}|',
        '{"type":"NET","ticket":3,"id":"[\\"NET\\",\\"DDR_DQ0\\"]"}||{"netType":null,"specialColor":null,"retLine":true,"differentialName":null,"isPositiveNet":false,"equalLengthGroupName":"DDR_BYTE0"}|',
        '{"type":"NET","ticket":4,"id":"[\\"NET\\",\\"DDR_DQ1\\"]"}||{"netType":null,"specialColor":null,"retLine":true,"differentialName":null,"isPositiveNet":false,"equalLengthGroupName":"DDR_BYTE0"}|',
        '{"type":"NET","ticket":5,"id":"[\\"NET\\",\\"DDR_DQ2\\"]"}||{"netType":null,"specialColor":null,"retLine":true,"differentialName":null,"isPositiveNet":false,"equalLengthGroupName":"DDR_BYTE0"}|',
        '{"type":"NET","ticket":6,"id":"[\\"NET\\",\\"GND\\"]"}||{"netType":null,"specialColor":null,"retLine":true,"differentialName":null,"isPositiveNet":false,"equalLengthGroupName":null}|',
        # Reference longest net: 700 mil
        '{"type":"LINE","ticket":7,"id":"0000000000000101"}||{"partitionId":"","groupId":0,"netName":"DDR_DQ0","layerId":1,"startX":100,"startY":100,"endX":800,"endY":100,"width":5,"locked":false,"zIndex":-1}|',
        # Shorter net: 550 mil (needs +150 mil), has a GND via right above its midpoint at (375, 225)
        '{"type":"LINE","ticket":8,"id":"0000000000000102"}||{"partitionId":"","groupId":0,"netName":"DDR_DQ1","layerId":1,"startX":100,"startY":250,"endX":650,"endY":250,"width":5,"locked":false,"zIndex":-1}|',
        '{"type":"VIA","ticket":9,"id":"0000000000000201"}||{"netName":"GND","x":375,"y":285,"diameter":24,"holeDiameter":12}|',
        # Locked short net: 500 mil (tests graceful degradation)
        '{"type":"LINE","ticket":10,"id":"0000000000000103"}||{"partitionId":"","groupId":0,"netName":"DDR_DQ2","layerId":1,"startX":100,"startY":450,"endX":600,"endY":450,"width":5,"locked":true,"zIndex":-1}|',
    ]
) + "\n"


def test_tune_meander_reduces_skew_and_avoids_via(tmp_path: Path) -> None:
    epcb = tmp_path / "ddr.epcb2"
    epcb.write_text(DDR_BOARD_EPCB2, encoding="utf-8", newline="\n")

    doc = load_epcb2(epcb)
    cfg = MeanderConfig(target_group_skew_mil=5.0, min_clearance_mil=6.0, max_amplitude_mil=70.0)
    summary = tune_equal_length_group(doc, "DDR_BYTE0", cfg=cfg)

    by_net = {o.net_name: o for o in summary.outcomes}
    assert by_net["DDR_DQ0"].status == "MATCHED"
    assert by_net["DDR_DQ1"].status == "MATCHED"
    assert abs(by_net["DDR_DQ1"].after_length_mil - 700.0) <= 5.0
    assert by_net["DDR_DQ2"].status == "LOCKED_OR_NO_RUN"

    # Verify zero collisions between all tuned DDR_DQ1 segments and the GND via
    obs = build_obstacle_index(doc)
    dq1_recs = [r for r in doc.iter_pcb_records("LINE") if r.body.get("netName") == "DDR_DQ1"]
    assert len(dq1_recs) > 1
    for r in dq1_recs:
        ok, reason = obs.check_segment_clearance(
            r.body["startX"], r.body["startY"], r.body["endX"], r.body["endY"],
            layer_id=1, half_width=2.5, min_clearance=6.0, ignore_net="DDR_DQ1",
        )
        assert ok, f"Collision detected on tuned segment: {reason}"

    # Verify 45-degree meanders introduce zero sharp (<100 deg) corners
    corners = check_sharp_corners(doc, min_angle_deg=100.0)
    assert len(corners) == 0


def test_3w_crosstalk_and_90deg_corner_detection(tmp_path: Path) -> None:
    board = "\n".join(
        [
            '{"type":"DOCHEAD","ticket":1,"id":"doc_pcb"}||{"docType":"PCB","uuid":"pcb_si_001"}|',
            '{"type":"LINE","ticket":2,"id":"a1"}||{"partitionId":"","groupId":0,"netName":"CLK","layerId":1,"startX":0,"startY":0,"endX":200,"endY":0,"width":5,"locked":false,"zIndex":-1}|',
            # Parallel 10 mil away (< 3W = 15 mil) for 200 mil -> 3W violation
            '{"type":"LINE","ticket":3,"id":"b1"}||{"partitionId":"","groupId":0,"netName":"DATA0","layerId":1,"startX":0,"startY":10,"endX":200,"endY":10,"width":5,"locked":false,"zIndex":-1}|',
            # 90-degree corner on CLK at (200, 0)
            '{"type":"LINE","ticket":4,"id":"a2"}||{"partitionId":"","groupId":0,"netName":"CLK","layerId":1,"startX":200,"startY":0,"endX":200,"endY":100,"width":5,"locked":false,"zIndex":-1}|',
        ]
    ) + "\n"
    epcb = tmp_path / "si.epcb2"
    epcb.write_text(board, encoding="utf-8", newline="\n")

    doc = load_epcb2(epcb)
    report = analyze_board(doc)
    xtalk = check_3w_crosstalk(doc, report)
    corners = check_sharp_corners(doc)
    all_v = run_all_constraint_checks(doc, report)

    assert len(xtalk) == 1
    assert xtalk[0].rule == "3W_CROSSTALK"
    assert len(corners) == 1
    assert corners[0].rule == "SHARP_CORNER"
    assert len(all_v) >= 2


def test_cli_tune_end_to_end(tmp_path: Path, capsys) -> None:
    epcb = tmp_path / "ddr.epcb2"
    out = tmp_path / "ddr_tuned.epcb2"
    epcb.write_text(DDR_BOARD_EPCB2, encoding="utf-8", newline="\n")

    rc = cli_main(["tune", str(epcb), "--group", "DDR_BYTE0", "-o", str(out), "--json"])
    assert rc == 0
    data = json.loads(capsys.readouterr().out)
    assert out.exists()
    assert b"\r\n" not in out.read_bytes()
    dq1 = next(o for o in data["outcomes"] if o["net_name"] == "DDR_DQ1")
    assert dq1["status"] == "MATCHED"


def test_split_plane_crossing_and_official_format_validate(tmp_path: Path) -> None:
    repo_root = Path(__file__).resolve().parents[1]
    case2 = repo_root / "examples" / "case2_diff_pair_si" / "mipi_diff.epcb2"
    doc = load_epcb2(case2)
    splits = check_split_plane_crossings(doc)
    assert len(splits) >= 4
    assert all(v.rule == "SPLIT_PLANE_CROSSING" for v in splits)

    case3 = repo_root / "examples" / "case3_bga_dense_obstacle" / "bga_stress.epcb2"
    doc3 = load_epcb2(case3)
    summary3 = tune_equal_length_group(doc3, "QSPI_BUS")
    qspi_d0 = next(o for o in summary3.outcomes if o.net_name == "QSPI_D0")
    assert qspi_d0.status == "MATCHED"
    assert abs(qspi_d0.after_length_mil - 850.0) <= 1.0

    tuned_path = tmp_path / "tuned_bga_stress.epcb2"
    doc3.write(tuned_path)

    if discover_lceda_executable() is not None:
        bridge = LcedaBridge()
        resp = bridge.format_validate(tuned_path)
        assert resp.ok
        assert resp.value["ok"] is True
        assert resp.value["summary"]["error"] == 0
        assert resp.value["summary"]["warning"] == 0
