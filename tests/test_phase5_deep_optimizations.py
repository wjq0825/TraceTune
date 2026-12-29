"""Phase 5 deep optimization tests:
1. SI-optimal compact lobe count (drastically fewer discontinuities than max_lobes greedy)
2. Concentric coupled differential-pair meander with strict P-vs-N zero-short separation check
3. Multi-window additive meander packing across a via-split trace
4. Keepout REGION (PROHIBIT TRACK) & FOOTPRINT/COMPONENT pad obstacle avoidance
5. Delay-domain (ToF ps) matching across L1 microstrip vs L15 stripline using official TLayerPhys permittivity
6. TPcbComplexPolygon inner-void/cutout split-plane crossing detection
"""

from __future__ import annotations

from pathlib import Path

from tracetune.analyzer import analyze_board, extract_layer_velocities
from tracetune.codec import load_epcb2
from tracetune.constraints import check_diff_pair_coupling, check_split_plane_crossings
from tracetune.geometry import build_obstacle_index, segment_distance
from tracetune.meander import MeanderConfig, tune_coupled_diff_pair, tune_equal_length_group


def test_compact_lobe_count_on_case1(tmp_path: Path) -> None:
    repo_root = Path(__file__).resolve().parents[1]
    case1 = repo_root / "examples" / "case1_ddr_byte_lane" / "ddr_byte0.epcb2"
    doc = load_epcb2(case1)
    summary = tune_equal_length_group(doc, "DDR_BYTE0", cfg=MeanderConfig())

    assert summary.after_skew_mil <= 0.5
    dq1_segs = [r for r in doc.iter_pcb_records("LINE") if r.body.get("netName") == "DDR_DQ1"]
    # Previously exploded to 161 segments (20 tiny ripples); compact min-lobe search uses <= 45 segments!
    assert 5 <= len(dq1_segs) <= 45, f"Expected compact meander (<=45 segs), got {len(dq1_segs)}"


def test_concentric_coupled_diff_pair_zero_short(tmp_path: Path) -> None:
    board = "\n".join(
        [
            '{"type":"DOCHEAD","ticket":1,"id":"doc_pcb"}||{"docType":"PCB","uuid":"pcb_cdp_02"}|',
            '{"type":"NET","ticket":2,"id":"[\\"NET\\",\\"HDMI_P\\"]"}||{"netType":null,"specialColor":null,"retLine":true,"differentialName":"HDMI0","isPositiveNet":true,"equalLengthGroupName":"HDMI_BUS"}|',
            '{"type":"NET","ticket":3,"id":"[\\"NET\\",\\"HDMI_N\\"]"}||{"netType":null,"specialColor":null,"retLine":true,"differentialName":"HDMI0","isPositiveNet":false,"equalLengthGroupName":"HDMI_BUS"}|',
            '{"type":"LINE","ticket":4,"id":"h1"}||{"partitionId":"","groupId":0,"netName":"HDMI_P","layerId":1,"startX":100,"startY":200,"endX":900,"endY":200,"width":5,"locked":false,"zIndex":-1}|',
            '{"type":"LINE","ticket":5,"id":"h2"}||{"partitionId":"","groupId":0,"netName":"HDMI_N","layerId":1,"startX":100,"startY":212,"endX":900,"endY":212,"width":5,"locked":false,"zIndex":-1}|',
        ]
    ) + "\n"
    epcb = tmp_path / "hdmi_concentric.epcb2"
    epcb.write_text(board, encoding="utf-8", newline="\n")
    doc = load_epcb2(epcb)

    res = tune_coupled_diff_pair(doc, "HDMI0", target_length_mil=960.0, cfg=MeanderConfig())
    assert res["status"] == "MATCHED"
    assert abs(res["after_length_mil"] - 960.0) <= 5.0
    assert res["after_intra_pair_skew_mil"] <= 0.5
    assert res["min_pair_center_gap_mil"] >= 11.5  # Original gap is 12.0 mil -> zero pinching/shorting!

    # Independently check EVERY P segment against EVERY N segment
    p_segs = [r for r in doc.iter_pcb_records("LINE") if r.body.get("netName") == "HDMI_P"]
    n_segs = [r for r in doc.iter_pcb_records("LINE") if r.body.get("netName") == "HDMI_N"]
    min_d = float("inf")
    for rp in p_segs:
        for rn in n_segs:
            d = segment_distance(
                rp.body["startX"], rp.body["startY"], rp.body["endX"], rp.body["endY"],
                rn.body["startX"], rn.body["startY"], rn.body["endX"], rn.body["endY"],
            )
            min_d = min(min_d, d)
    assert min_d >= 11.5, f"P-vs-N short/pinch detected: min center distance = {min_d:.3f} mil"

    rep = analyze_board(doc)
    assert len(check_diff_pair_coupling(doc, rep)) == 0


def test_multi_window_additive_meander_packing(tmp_path: Path) -> None:
    # A 600-mil trace blocked right in the middle [250..350] by top & bottom vias,
    # leaving TWO short windows [15..220] and [380..585]. Max amplitude = 30 mil so
    # neither window alone can add +240 mil, forcing additive multi-window packing!
    board = "\n".join(
        [
            '{"type":"DOCHEAD","ticket":1,"id":"doc_pcb"}||{"docType":"PCB","uuid":"pcb_mw_01"}|',
            '{"type":"NET","ticket":2,"id":"[\\"NET\\",\\"REF\\"]"}||{"netType":null,"specialColor":null,"retLine":true,"differentialName":null,"isPositiveNet":false,"equalLengthGroupName":"MW_GRP"}|',
            '{"type":"NET","ticket":3,"id":"[\\"NET\\",\\"SIG\\"]"}||{"netType":null,"specialColor":null,"retLine":true,"differentialName":null,"isPositiveNet":false,"equalLengthGroupName":"MW_GRP"}|',
            '{"type":"LINE","ticket":4,"id":"r1"}||{"partitionId":"","groupId":0,"netName":"REF","layerId":1,"startX":0,"startY":50,"endX":840,"endY":50,"width":5,"locked":false,"zIndex":-1}|',
            '{"type":"LINE","ticket":5,"id":"s1"}||{"partitionId":"","groupId":0,"netName":"SIG","layerId":1,"startX":0,"startY":200,"endX":600,"endY":200,"width":5,"locked":false,"zIndex":-1}|',
            # Middle via wall on both sides of y=200 at x=280 and x=320
            '{"type":"VIA","ticket":6,"id":"v1"}||{"partitionId":null,"groupId":"0","locked":false,"zIndex":-1,"netName":"GND","ruleName":"Default","centerX":280,"centerY":222,"holeDiameter":12,"viaDiameter":24,"viaType":"NORMAL","topSolderExpansion":null,"bottomSolderExpansion":null}|',
            '{"type":"VIA","ticket":7,"id":"v2"}||{"partitionId":null,"groupId":"0","locked":false,"zIndex":-1,"netName":"GND","ruleName":"Default","centerX":280,"centerY":178,"holeDiameter":12,"viaDiameter":24,"viaType":"NORMAL","topSolderExpansion":null,"bottomSolderExpansion":null}|',
            '{"type":"VIA","ticket":8,"id":"v3"}||{"partitionId":null,"groupId":"0","locked":false,"zIndex":-1,"netName":"GND","ruleName":"Default","centerX":320,"centerY":222,"holeDiameter":12,"viaDiameter":24,"viaType":"NORMAL","topSolderExpansion":null,"bottomSolderExpansion":null}|',
            '{"type":"VIA","ticket":9,"id":"v4"}||{"partitionId":null,"groupId":"0","locked":false,"zIndex":-1,"netName":"GND","ruleName":"Default","centerX":320,"centerY":178,"holeDiameter":12,"viaDiameter":24,"viaType":"NORMAL","topSolderExpansion":null,"bottomSolderExpansion":null}|',
        ]
    ) + "\n"
    epcb = tmp_path / "mw.epcb2"
    epcb.write_text(board, encoding="utf-8", newline="\n")
    doc = load_epcb2(epcb)

    cfg = MeanderConfig(max_amplitude_mil=32.0, min_clearance_mil=6.0)
    summary = tune_equal_length_group(doc, "MW_GRP", cfg=cfg)
    sig_out = next(o for o in summary.outcomes if o.net_name == "SIG")
    # Must add > 150 mil across BOTH windows while staying clear of the middle via wall
    assert sig_out.added_length_mil >= 150.0

    obs = build_obstacle_index(doc)
    for r in doc.iter_pcb_records("LINE"):
        if r.body.get("netName") == "SIG":
            ok, reason = obs.check_segment_clearance(
                r.body["startX"], r.body["startY"], r.body["endX"], r.body["endY"],
                layer_id=1, half_width=2.5, min_clearance=6.0, ignore_net="SIG",
            )
            assert ok, f"Collision with via wall: {reason}"


def test_keepout_region_and_footprint_pad_avoidance(tmp_path: Path) -> None:
    # Includes an embedded FOOTPRINT with a GND pad transformed onto the board by COMPONENT,
    # plus a PROHIBIT TRACK keepout REGION right above the trace!
    board = "\n".join(
        [
            '{"type":"DOCHEAD","ticket":1,"id":"fp_doc"}||{"docType":"FOOTPRINT","uuid":"fp_u1"}|',
            '{"type":"PAD","ticket":2,"id":"p1"}||{"partitionId":null,"groupId":0,"layerId":1,"locked":false,"zIndex":0,"netName":"","num":"1","centerX":0,"centerY":0,"padAngle":0,"hole":{"holeType":"NONE"},"defaultPad":{"padType":"ELLIPSE","width":40,"height":40},"specialPad":[],"padOffsetX":0,"padOffsetY":0,"relativeAngle":0,"plated":true,"padType":"NORMAL"}|',
            '{"type":"DOCHEAD","ticket":1,"id":"pcb_doc"}||{"docType":"PCB","uuid":"pcb_ko_01"}|',
            '{"type":"COMPONENT","ticket":2,"id":"comp1"}||{"partitionId":"","groupId":0,"layerId":1,"x":300,"y":240,"angle":0,"attrs":{"DeviceName":"{}","Devices":"[]","Footprints":"[]"},"locked":true,"zIndex":-1,"footprintPrimitives":true}|',
            '{"type":"ATTR","ticket":3,"id":"comp1e1"}||{"parentId":"comp1","layerId":3,"key":"Footprint","value":"fp_u1"}|',
            '{"type":"PAD_NET","ticket":4,"id":"[\\"PAD_NET\\",\\"comp1\\",\\"1\\",\\"p1\\"]"}||{"partitionId":"","padNet":"GND","padLen":0}|',
            # Keepout region blocking y in [215, 290], x in [100, 500] (entire +Y side of trace!)
            '{"type":"REGION","ticket":5,"id":"ko1"}||{"groupId":"0","locked":true,"layerId":1,"width":5,"prohibitType":["TRACK"],"regionType":"PROHIBIT","path":[[100,215,"L",500,215,500,290,100,290,100,215]]}|',
            '{"type":"NET","ticket":6,"id":"[\\"NET\\",\\"REF\\"]"}||{"netType":null,"specialColor":null,"retLine":true,"differentialName":null,"isPositiveNet":false,"equalLengthGroupName":"KO_GRP"}|',
            '{"type":"NET","ticket":7,"id":"[\\"NET\\",\\"SIG\\"]"}||{"netType":null,"specialColor":null,"retLine":true,"differentialName":null,"isPositiveNet":false,"equalLengthGroupName":"KO_GRP"}|',
            '{"type":"LINE","ticket":8,"id":"r1"}||{"partitionId":"","groupId":0,"netName":"REF","layerId":1,"startX":0,"startY":50,"endX":720,"endY":50,"width":5,"locked":false,"zIndex":-1}|',
            '{"type":"LINE","ticket":9,"id":"s1"}||{"partitionId":"","groupId":0,"netName":"SIG","layerId":1,"startX":0,"startY":200,"endX":600,"endY":200,"width":5,"locked":false,"zIndex":-1}|',
        ]
    ) + "\n"
    epcb = tmp_path / "keepout.epcb2"
    epcb.write_text(board, encoding="utf-8", newline="\n")
    doc = load_epcb2(epcb)

    obs = build_obstacle_index(doc)
    assert any(c.kind == "pad" and c.net_name == "GND" for c in obs.circles)
    assert any(p.kind == "keepout" for p in obs.polygons)

    summary = tune_equal_length_group(doc, "KO_GRP", cfg=MeanderConfig())
    assert summary.after_skew_mil <= 1.0
    # Because +Y side is blocked by keepout + component pad, all meander lobes must go toward -Y (y <= 200)!
    sig_ys = [
        y
        for r in doc.iter_pcb_records("LINE")
        if r.body.get("netName") == "SIG"
        for y in (float(r.body["startY"]), float(r.body["endY"]))
    ]
    assert max(sig_ys) <= 200.01, f"Meander intruded into +Y keepout zone! max_y={max(sig_ys)}"


def test_delay_mode_multilayer_tof_and_complex_pour_void(tmp_path: Path) -> None:
    # NET_TOP on Layer 1 (microstrip, faster) vs NET_INNER on Layer 15 (Inner1 stripline, slower)
    # Both start at 1000 mil physical length, so NET_INNER has larger ToF (ps)!
    # In delay mode, NET_TOP must be lengthened so ToF skew drops to ~0 ps!
    # Also includes a TPcbPour on Layer 15 with an inner cutout void [400..500, 50..250].
    board = "\n".join(
        [
            '{"type":"DOCHEAD","ticket":1,"id":"doc_pcb"}||{"docType":"PCB","uuid":"pcb_tof_01"}|',
            '{"type":"LAYER_PHYS","ticket":2,"id":"[\\"LAYER_PHYS\\",1]"}||{"material":"FR4","thickness":12.6,"permittivity":4.4,"lossTangent":0.02,"isKeepIsland":false,"zIndex":1}|',
            '{"type":"LAYER_PHYS","ticket":3,"id":"[\\"LAYER_PHYS\\",15]"}||{"material":"FR4","thickness":12.6,"permittivity":4.4,"lossTangent":0.02,"isKeepIsland":false,"zIndex":2}|',
            # Complex polygon GND pour on Layer 15 with an inner void hole [400..500, 50..250]
            '{"type":"POUR","ticket":4,"id":"pour_gnd"}||{"partitionId":"","groupId":0,"layerId":15,"locked":true,"zIndex":-1,"netName":"GND","width":10,"name":"GND_L15","order":1,"path":[[0,0,"L",1200,0,1200,400,0,400,0,0],[400,50,"L",500,50,500,250,400,250,400,50]],"pourType":"SOLID","keepIsland":false}|',
            '{"type":"NET","ticket":5,"id":"[\\"NET\\",\\"NET_TOP\\"]"}||{"netType":null,"specialColor":null,"retLine":true,"differentialName":null,"isPositiveNet":false,"equalLengthGroupName":"TOF_GRP"}|',
            '{"type":"NET","ticket":6,"id":"[\\"NET\\",\\"NET_INNER\\"]"}||{"netType":null,"specialColor":null,"retLine":true,"differentialName":null,"isPositiveNet":false,"equalLengthGroupName":"TOF_GRP"}|',
            '{"type":"LINE","ticket":7,"id":"l_top"}||{"partitionId":"","groupId":0,"netName":"NET_TOP","layerId":1,"startX":100,"startY":150,"endX":1100,"endY":150,"width":5,"locked":false,"zIndex":-1}|',
            '{"type":"LINE","ticket":8,"id":"l_in"}||{"partitionId":"","groupId":0,"netName":"NET_INNER","layerId":15,"startX":100,"startY":300,"endX":1100,"endY":300,"width":5,"locked":false,"zIndex":-1}|',
        ]
    ) + "\n"
    epcb = tmp_path / "tof.epcb2"
    epcb.write_text(board, encoding="utf-8", newline="\n")
    doc = load_epcb2(epcb)

    vels = extract_layer_velocities(doc)
    assert vels[1] > vels[15]  # Microstrip faster than stripline

    # Verify TPcbComplexPolygon inner cutout void is caught on L1 over L15!
    splits = check_split_plane_crossings(doc)
    assert len(splits) == 1
    assert splits[0].net_names == ["NET_TOP"]
    assert splits[0].measured >= 80.0  # 100 mil cutout void

    # Tune in delay mode -> ToF skew must drop from >20 ps to <= 1.0 ps!
    summary = tune_equal_length_group(doc, "TOF_GRP", cfg=MeanderConfig(mode="delay", target_group_skew_ps=1.0))
    assert summary.before_skew_ps > 15.0
    assert summary.after_skew_ps <= 1.0
