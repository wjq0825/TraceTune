"""Tests for Phase 4 upgrades: topology classifier, stub detection, LAYER_PHYS ToF, coupled diff-pair tuning."""

from __future__ import annotations

from pathlib import Path

from tracetune.analyzer import analyze_board, extract_layer_velocities
from tracetune.codec import load_epcb2
from tracetune.constraints import check_diff_pair_coupling, check_stub_reflections
from tracetune.meander import MeanderConfig, tune_coupled_diff_pair
from tracetune.topology import analyze_net_topologies


def test_topology_classifier_and_stub_reflection(tmp_path: Path) -> None:
    board = "\n".join(
        [
            '{"type":"DOCHEAD","ticket":1,"id":"doc_pcb"}||{"docType":"PCB","uuid":"pcb_topo_01"}|',
            # Point-to-point net
            '{"type":"LINE","ticket":2,"id":"p1"}||{"partitionId":"","groupId":0,"netName":"P2P_SIG","layerId":1,"startX":0,"startY":0,"endX":300,"endY":0,"width":5,"locked":false,"zIndex":-1}|',
            # T-branch net with a 90 mil stub (exceeds 50 mil reflection limit)
            '{"type":"LINE","ticket":3,"id":"t1"}||{"partitionId":"","groupId":0,"netName":"DDR_CLK","layerId":1,"startX":0,"startY":100,"endX":200,"endY":100,"width":5,"locked":false,"zIndex":-1}|',
            '{"type":"LINE","ticket":4,"id":"t2"}||{"partitionId":"","groupId":0,"netName":"DDR_CLK","layerId":1,"startX":200,"startY":100,"endX":500,"endY":100,"width":5,"locked":false,"zIndex":-1}|',
            '{"type":"LINE","ticket":5,"id":"t3"}||{"partitionId":"","groupId":0,"netName":"DDR_CLK","layerId":1,"startX":200,"startY":100,"endX":200,"endY":190,"width":5,"locked":false,"zIndex":-1}|',
        ]
    ) + "\n"
    epcb = tmp_path / "topo.epcb2"
    epcb.write_text(board, encoding="utf-8", newline="\n")
    doc = load_epcb2(epcb)

    topos = analyze_net_topologies(doc)
    assert topos["P2P_SIG"].topology == "POINT_TO_POINT"
    assert topos["DDR_CLK"].topology == "T_BRANCH"
    assert abs(topos["DDR_CLK"].max_stub_mil - 90.0) < 0.5

    stubs = check_stub_reflections(doc, max_stub_mil=50.0)
    assert len(stubs) == 1
    assert stubs[0].rule == "STUB_LENGTH_EXCEEDED"
    assert stubs[0].net_names == ["DDR_CLK"]


def test_layer_phys_stackup_tof(tmp_path: Path) -> None:
    fr4 = "\n".join(
        [
            '{"type":"DOCHEAD","ticket":1,"id":"d1"}||{"docType":"PCB","uuid":"u1"}|',
            '{"type":"LAYER_PHYS","ticket":2,"id":"lp1"}||{"dielectricConstant":4.4}|',
            '{"type":"LINE","ticket":3,"id":"l1"}||{"partitionId":"","groupId":0,"netName":"SIG","layerId":1,"startX":0,"startY":0,"endX":1000,"endY":0,"width":5,"locked":false,"zIndex":-1}|',
        ]
    ) + "\n"
    rogers = fr4.replace("4.4", "3.48")

    p1 = tmp_path / "fr4.epcb2"
    p2 = tmp_path / "rogers.epcb2"
    p1.write_text(fr4, encoding="utf-8", newline="\n")
    p2.write_text(rogers, encoding="utf-8", newline="\n")

    d1, d2 = load_epcb2(p1), load_epcb2(p2)
    v1, v2 = extract_layer_velocities(d1), extract_layer_velocities(d2)
    assert v2[1] > v1[1]  # Lower Er -> faster propagation velocity
    r1, r2 = analyze_board(d1), analyze_board(d2)
    assert r2.net_stats["SIG"].tof_ps < r1.net_stats["SIG"].tof_ps


def test_coupled_diff_pair_lockstep_tuning(tmp_path: Path) -> None:
    board = "\n".join(
        [
            '{"type":"DOCHEAD","ticket":1,"id":"doc_pcb"}||{"docType":"PCB","uuid":"pcb_cdp_01"}|',
            '{"type":"NET","ticket":2,"id":"[\\"NET\\",\\"HDMI_P\\"]"}||{"netType":null,"specialColor":null,"retLine":true,"differentialName":"HDMI0","isPositiveNet":true,"equalLengthGroupName":"HDMI_BUS"}|',
            '{"type":"NET","ticket":3,"id":"[\\"NET\\",\\"HDMI_N\\"]"}||{"netType":null,"specialColor":null,"retLine":true,"differentialName":"HDMI0","isPositiveNet":false,"equalLengthGroupName":"HDMI_BUS"}|',
            '{"type":"LINE","ticket":4,"id":"h1"}||{"partitionId":"","groupId":0,"netName":"HDMI_P","layerId":1,"startX":100,"startY":200,"endX":700,"endY":200,"width":5,"locked":false,"zIndex":-1}|',
            '{"type":"LINE","ticket":5,"id":"h2"}||{"partitionId":"","groupId":0,"netName":"HDMI_N","layerId":1,"startX":100,"startY":212,"endX":700,"endY":212,"width":5,"locked":false,"zIndex":-1}|',
        ]
    ) + "\n"
    epcb = tmp_path / "hdmi.epcb2"
    epcb.write_text(board, encoding="utf-8", newline="\n")
    doc = load_epcb2(epcb)

    res = tune_coupled_diff_pair(doc, "HDMI0", target_length_mil=720.0, cfg=MeanderConfig())
    assert res["status"] == "MATCHED"
    assert abs(res["after_length_mil"] - 720.0) <= 5.0
    assert res["after_intra_pair_skew_mil"] <= 1.0

    # Must remain tightly coupled after lockstep meandering
    rep = analyze_board(doc)
    uncoupled = check_diff_pair_coupling(doc, rep)
    assert len(uncoupled) == 0
