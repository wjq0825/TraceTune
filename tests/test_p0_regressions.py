"""Comprehensive regression suite proving P0 #1-#6 and P1 #2 fixes are permanently enforced.

Covers:
- P0 #1: True IPC-2141 stripline Z0 (~53.44 ohm), stripline Zdiff (S/b where b=2h), and diff_impedances audit
- P0 #2: Coupled diff-pair-aware tune_equal_length_group & tune_all_groups (Case 1 zero decoupling / zero skew explosion)
- P0 #3: Concentric diff-pair parallelism enforcement, reversed segment orientation, and staggered overlap restriction
- P0 #4: Intra-lobe vertical leg clearance (>= max(3W, W+clr)), small-deficit smooth scaling & overshoot rejection,
         true signed error reporting (no max(0, ...) MATCHED lie), and U-turn endpoint-guarded same-net clearance
- P0 #5: Stateful TPcbSinglePolygon parser (L, ARC, CARC, R, CIRCLE), BOARD outline, FILL cutouts, ARC obstacles,
         bottom-layer pad flip (1<->2) & Y-mirror, and exact oriented-box/capsule pad clearance
- P0 #6: Delay-mode/auto constraint checks, Case 4 ref-plane void avoidance (clean improvement, zero new split crossings),
         LAYER_FILL/POURED/FILL + LAYER_PHYS.zIndex adjacency, exact midpoint interval counting,
         3W GND-guard skip + grid speed, and diff-pair interval-union + max_uncoupled_length_mil
- P1 #2: Separate via_delay_by_net vs pad_delay_by_net, standalone PAD.padLen/10, ARC segment_count & topology edges,
         mid-segment VIA topology bridging, UTF-8 BOM & real JLCEDA v4.1 .epcb2 parsing
"""

from __future__ import annotations

import math
import tempfile
import unittest
from pathlib import Path

from tracetune.analyzer import analyze_board
from tracetune.codec import load_epcb2
from tracetune.constraints import (
    check_3w_crosstalk,
    check_diff_pair_coupling,
    check_sharp_corners,
    check_split_plane_crossings,
    run_all_constraint_checks,
)
from tracetune.geometry import (
    build_obstacle_index,
    parse_poly_path_vertices,
    point_in_polygon,
    segment_distance,
)
from tracetune.impedance import audit_board_impedance, differential_zdiff, stripline_z0
from tracetune.meander import (
    MeanderConfig,
    _generate_concentric_coupled_pair,
    tune_all_groups,
    tune_coupled_diff_pair,
    tune_equal_length_group,
)
from tracetune.topology import analyze_net_topologies

REPO_ROOT = Path(__file__).resolve().parents[1]


class TestP0Regressions(unittest.TestCase):
    # ------------------------------------------------------------------
    # P0 #1: IPC-2141 Stripline Z0, Stripline Zdiff (S/b), and diff_impedances
    # ------------------------------------------------------------------
    def test_p0_1_ipc2141_stripline_z0_and_diff_impedances(self) -> None:
        # Case 4 L16: W=5.0, b=15.98425 (2*7.9921), T=0.689, Er=4.4 -> true IPC-2141 ~53.44 ohm
        z0_case4, er_out = stripline_z0(5.0, 15.98425, 0.689, 4.4)
        self.assertEqual(er_out, 4.4)
        self.assertAlmostEqual(z0_case4, 53.44, delta=0.15)

        # Wide stripline W=13, b=16.56, T=0.689, Er=4.4 -> ~29.84 ohm (previously collapsed to 6.67 ohm!)
        z0_wide, _ = stripline_z0(13.0, 16.56, 0.689, 4.4)
        self.assertGreater(z0_wide, 28.0)
        self.assertLess(z0_wide, 32.0)

        # Stripline differential_zdiff uses S/b (b=2*h): Z0=53.44, S=5.0, h=8.0 (b=16.0) -> ~91.9 ohm
        zdiff_s = differential_zdiff(z0_case4, edge_gap_mil=5.0, h_mil=8.0, is_outer=False)
        expected_s = 2.0 * z0_case4 * (1.0 - 0.347 * math.exp(-2.9 * (5.0 / 16.0)))
        self.assertAlmostEqual(zdiff_s, expected_s, delta=0.05)
        self.assertLess(zdiff_s, 95.0)  # Buggy S/h formula produced ~100.8 ohm

        # audit_board_impedance must compute and report diff_impedances for every differential pair
        doc1 = load_epcb2(REPO_ROOT / "examples" / "case1_ddr_byte_lane" / "ddr_byte0.epcb2")
        audit1 = audit_board_impedance(doc1, target_z0_ohm=50.0, target_zdiff_ohm=100.0)
        self.assertIn("diff_impedances", audit1)
        self.assertEqual(len(audit1["diff_impedances"]), 1)
        dqs_imp = audit1["diff_impedances"][0]
        self.assertEqual(dqs_imp["diff_pair"], "DDR_DQS0")
        self.assertAlmostEqual(dqs_imp["center_gap_mil"], 12.0, delta=0.1)
        self.assertAlmostEqual(dqs_imp["edge_gap_mil"], 7.0, delta=0.1)
        self.assertGreater(dqs_imp["zdiff_ohm"], 80.0)
        self.assertLess(dqs_imp["zdiff_ohm"], 120.0)

        doc2 = load_epcb2(REPO_ROOT / "examples" / "case2_diff_pair_si" / "mipi_diff.epcb2")
        audit2 = audit_board_impedance(doc2, target_z0_ohm=50.0, target_zdiff_ohm=100.0)
        self.assertEqual(len(audit2["diff_impedances"]), 2)
        self.assertEqual({d["diff_pair"] for d in audit2["diff_impedances"]}, {"MIPI_CLK", "MIPI_D0"})

    # ------------------------------------------------------------------
    # P0 #2: Case 1 tune_equal_length_group & tune_all_groups preserve P/N coupling
    # ------------------------------------------------------------------
    def test_p0_2_case1_group_and_batch_tune_preserve_diff_pair_coupling(self) -> None:
        case1 = REPO_ROOT / "examples" / "case1_ddr_byte_lane" / "ddr_byte0.epcb2"

        # 1) Single-call tune_equal_length_group("DDR_BYTE0")
        doc = load_epcb2(case1)
        summary = tune_equal_length_group(doc, "DDR_BYTE0", cfg=MeanderConfig())
        self.assertLessEqual(summary.after_skew_mil, 0.5)
        rep = analyze_board(doc)
        dqs = next(d for d in rep.differential_pairs if d.group_name == "DDR_DQS0")
        self.assertLessEqual(dqs.skew_mil, 0.5)
        self.assertEqual(len(check_diff_pair_coupling(doc, rep)), 0)
        self.assertEqual(len(run_all_constraint_checks(doc, rep)), 0)

        # Verify P and N never separate by > 40 mil (previously torn 154 mil apart!)
        p_segs = [r for r in doc.iter_pcb_records("LINE") if r.body.get("netName") == "DDR_DQS0_P"]
        n_segs = [r for r in doc.iter_pcb_records("LINE") if r.body.get("netName") == "DDR_DQS0_N"]
        min_pn = min(
            segment_distance(
                rp.body["startX"], rp.body["startY"], rp.body["endX"], rp.body["endY"],
                rn.body["startX"], rn.body["startY"], rn.body["endX"], rn.body["endY"],
            )
            for rp in p_segs
            for rn in n_segs
        )
        self.assertGreaterEqual(min_pn, 11.5, f"P-vs-N pinched: {min_pn:.3f} mil")

        # 2) Batch tune_all_groups(doc) -> no double-tuning, 0 violations
        doc_all = load_epcb2(case1)
        summaries = tune_all_groups(doc_all, cfg=MeanderConfig())
        self.assertEqual(len(summaries), 1)
        self.assertEqual(summaries[0].group_name, "DDR_BYTE0")
        rep_all = analyze_board(doc_all)
        self.assertLessEqual(rep_all.equal_length_groups[0].skew_mil, 0.5)
        self.assertLessEqual(rep_all.differential_pairs[0].skew_mil, 0.5)
        self.assertEqual(len(run_all_constraint_checks(doc_all, rep_all)), 0)

        # 3) Legacy two-call sequence (DDR_DQS0 then DDR_BYTE0) also converges cleanly!
        doc_seq = load_epcb2(case1)
        tune_equal_length_group(doc_seq, "DDR_DQS0", cfg=MeanderConfig())
        tune_equal_length_group(doc_seq, "DDR_BYTE0", cfg=MeanderConfig())
        rep_seq = analyze_board(doc_seq)
        self.assertLessEqual(rep_seq.equal_length_groups[0].skew_mil, 0.5)
        self.assertLessEqual(rep_seq.differential_pairs[0].skew_mil, 0.5)
        self.assertEqual(len(run_all_constraint_checks(doc_seq, rep_seq)), 0)

    # ------------------------------------------------------------------
    # P0 #3: Concentric diff-pair reversed orientation, staggered overlap, non-parallel reject
    # ------------------------------------------------------------------
    def test_p0_3_concentric_diff_pair_reversed_staggered_and_nonparallel(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td)

            # A. Reversed N segment (stored end-to-start: 900 -> 100 opposite to P: 100 -> 900)
            rev_board = "\n".join(
                [
                    '{"type":"DOCHEAD","ticket":1,"id":"doc_pcb"}||{"docType":"PCB","uuid":"pcb_rev_01"}|',
                    '{"type":"NET","ticket":2,"id":"[\\"NET\\",\\"DP_P\\"]"}||{"netType":null,"specialColor":null,"retLine":true,"differentialName":"DP0","isPositiveNet":true,"equalLengthGroupName":null}|',
                    '{"type":"NET","ticket":3,"id":"[\\"NET\\",\\"DP_N\\"]"}||{"netType":null,"specialColor":null,"retLine":true,"differentialName":"DP0","isPositiveNet":false,"equalLengthGroupName":null}|',
                    '{"type":"LINE","ticket":4,"id":"p1"}||{"partitionId":"","groupId":0,"netName":"DP_P","layerId":1,"startX":100,"startY":200,"endX":900,"endY":200,"width":5,"locked":false,"zIndex":-1}|',
                    '{"type":"LINE","ticket":5,"id":"n1"}||{"partitionId":"","groupId":0,"netName":"DP_N","layerId":1,"startX":900,"startY":212,"endX":100,"endY":212,"width":5,"locked":false,"zIndex":-1}|',
                ]
            ) + "\n"
            fp = p / "rev.epcb2"
            fp.write_text(rev_board, encoding="utf-8", newline="\n")
            doc = load_epcb2(fp)
            res = tune_coupled_diff_pair(doc, "DP0", target_length_mil=960.0, cfg=MeanderConfig())
            self.assertEqual(res["status"], "MATCHED")
            self.assertAlmostEqual(res["after_length_mil"], 960.0, delta=2.0)
            self.assertLessEqual(res["after_intra_pair_skew_mil"], 0.5)
            self.assertGreaterEqual(res["min_pair_center_gap_mil"], 11.5)
            self.assertEqual(len(check_sharp_corners(doc)), 0)

            # Verify N orientation preserved (first segment starts at 900, last ends at 100)
            n_segs = [r for r in doc.iter_pcb_records("LINE") if r.body.get("netName") == "DP_N"]
            self.assertAlmostEqual(float(n_segs[0].body["startX"]), 900.0, delta=0.1)
            self.assertAlmostEqual(float(n_segs[-1].body["endX"]), 100.0, delta=0.1)

            # B. Staggered overlap: P in [0, 900], N in [300, 1200] -> overlap strictly [300, 900]
            stag_board = "\n".join(
                [
                    '{"type":"DOCHEAD","ticket":1,"id":"doc_pcb"}||{"docType":"PCB","uuid":"pcb_stag_01"}|',
                    '{"type":"NET","ticket":2,"id":"[\\"NET\\",\\"ST_P\\"]"}||{"netType":null,"specialColor":null,"retLine":true,"differentialName":"ST0","isPositiveNet":true,"equalLengthGroupName":null}|',
                    '{"type":"NET","ticket":3,"id":"[\\"NET\\",\\"ST_N\\"]"}||{"netType":null,"specialColor":null,"retLine":true,"differentialName":"ST0","isPositiveNet":false,"equalLengthGroupName":null}|',
                    '{"type":"LINE","ticket":4,"id":"sp1"}||{"partitionId":"","groupId":0,"netName":"ST_P","layerId":1,"startX":0,"startY":200,"endX":900,"endY":200,"width":5,"locked":false,"zIndex":-1}|',
                    '{"type":"LINE","ticket":5,"id":"sn1"}||{"partitionId":"","groupId":0,"netName":"ST_N","layerId":1,"startX":300,"startY":212,"endX":1200,"endY":212,"width":5,"locked":false,"zIndex":-1}|',
                ]
            ) + "\n"
            fp_s = p / "stag.epcb2"
            fp_s.write_text(stag_board, encoding="utf-8", newline="\n")
            doc_s = load_epcb2(fp_s)
            res_s = tune_coupled_diff_pair(doc_s, "ST0", target_length_mil=1020.0, cfg=MeanderConfig())
            self.assertEqual(res_s["status"], "MATCHED")
            self.assertGreaterEqual(res_s["min_pair_center_gap_mil"], 11.5)
            # Every meander vertex (y != baseline) must lie strictly inside overlap [300, 900]!
            for r in doc_s.iter_pcb_records("LINE"):
                net = r.body.get("netName")
                base_y = 200.0 if net == "ST_P" else 212.0
                for x_key, y_key in (("startX", "startY"), ("endX", "endY")):
                    vx, vy = float(r.body[x_key]), float(r.body[y_key])
                    if abs(vy - base_y) > 0.1:
                        self.assertGreater(vx, 305.0, f"Meander protruded before overlap start: x={vx}")
                        self.assertLess(vx, 895.0, f"Meander protruded past overlap end: x={vx}")

            # C. Non-parallel orthogonal segments sharing the exact same midpoint (300, 200) -> MUST reject!
            with self.assertRaises(ValueError):
                _generate_concentric_coupled_pair(
                    0, 200, 600, 200, 300, 100, 300, 300,
                    num_lobes=2, amplitude=30.0, lobe_span=40.0, gap_between_lobes=25.0,
                    chamfer=8.0, side=1.0,
                )
            cross_board = "\n".join(
                [
                    '{"type":"DOCHEAD","ticket":1,"id":"doc_pcb"}||{"docType":"PCB","uuid":"pcb_cross_01"}|',
                    '{"type":"NET","ticket":2,"id":"[\\"NET\\",\\"X_P\\"]"}||{"netType":null,"specialColor":null,"retLine":true,"differentialName":"X0","isPositiveNet":true,"equalLengthGroupName":null}|',
                    '{"type":"NET","ticket":3,"id":"[\\"NET\\",\\"X_N\\"]"}||{"netType":null,"specialColor":null,"retLine":true,"differentialName":"X0","isPositiveNet":false,"equalLengthGroupName":null}|',
                    '{"type":"LINE","ticket":4,"id":"xp1"}||{"partitionId":"","groupId":0,"netName":"X_P","layerId":1,"startX":0,"startY":200,"endX":600,"endY":200,"width":5,"locked":false,"zIndex":-1}|',
                    '{"type":"LINE","ticket":5,"id":"xn1"}||{"partitionId":"","groupId":0,"netName":"X_N","layerId":1,"startX":300,"startY":100,"endX":300,"endY":700,"width":5,"locked":false,"zIndex":-1}|',
                ]
            ) + "\n"
            fp_x = p / "cross.epcb2"
            fp_x.write_text(cross_board, encoding="utf-8", newline="\n")
            res_x = tune_coupled_diff_pair(load_epcb2(fp_x), "X0", target_length_mil=720.0, cfg=MeanderConfig())
            self.assertEqual(res_x["status"], "NO_COUPLED_RUN_FOUND")

    # ------------------------------------------------------------------
    # P0 #4: Intra-lobe clearance, small-deficit overshoot, signed error, U-turn self-collision
    # ------------------------------------------------------------------
    def test_p0_4_intra_lobe_clearance_small_deficit_and_uturn_protection(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td)

            # A. Intra-lobe vertical leg clearance with W=5, min_clearance=10 -> req c2c >= 15.0 mil
            clr_board = "\n".join(
                [
                    '{"type":"DOCHEAD","ticket":1,"id":"doc_pcb"}||{"docType":"PCB","uuid":"pcb_clr_01"}|',
                    '{"type":"NET","ticket":2,"id":"[\\"NET\\",\\"REF\\"]"}||{"netType":null,"specialColor":null,"retLine":true,"differentialName":null,"isPositiveNet":false,"equalLengthGroupName":"G1"}|',
                    '{"type":"NET","ticket":3,"id":"[\\"NET\\",\\"SIG\\"]"}||{"netType":null,"specialColor":null,"retLine":true,"differentialName":null,"isPositiveNet":false,"equalLengthGroupName":"G1"}|',
                    '{"type":"LINE","ticket":4,"id":"r1"}||{"partitionId":"","groupId":0,"netName":"REF","layerId":1,"startX":0,"startY":50,"endX":750,"endY":50,"width":5,"locked":false,"zIndex":-1}|',
                    '{"type":"LINE","ticket":5,"id":"s1"}||{"partitionId":"","groupId":0,"netName":"SIG","layerId":1,"startX":0,"startY":250,"endX":600,"endY":250,"width":5,"locked":false,"zIndex":-1}|',
                ]
            ) + "\n"
            fp_c = p / "clr.epcb2"
            fp_c.write_text(clr_board, encoding="utf-8", newline="\n")
            doc_c = load_epcb2(fp_c)
            tune_equal_length_group(doc_c, "G1", cfg=MeanderConfig(min_clearance_mil=10.0))
            v_legs = [
                r for r in doc_c.iter_pcb_records("LINE")
                if r.body.get("netName") == "SIG"
                and abs(float(r.body["startX"]) - float(r.body["endX"])) < 1e-3
                and abs(float(r.body["endY"]) - float(r.body["startY"])) > 1.0
            ]
            self.assertGreaterEqual(len(v_legs), 2)
            for i in range(len(v_legs)):
                for j in range(i + 1, len(v_legs)):
                    d = segment_distance(
                        v_legs[i].body["startX"], v_legs[i].body["startY"], v_legs[i].body["endX"], v_legs[i].body["endY"],
                        v_legs[j].body["startX"], v_legs[j].body["startY"], v_legs[j].body["endX"], v_legs[j].body["endY"],
                    )
                    self.assertGreaterEqual(d, 14.99, f"Intra-lobe leg spacing {d:.2f} < 15.0 mil (W+clr)")

            # B. Small deficit (W=10, deficit=8.0 mil -> exact audit probe!) must NOT overshoot to +16.64 mil
            sm_board = "\n".join(
                [
                    '{"type":"DOCHEAD","ticket":1,"id":"doc_pcb"}||{"docType":"PCB","uuid":"pcb_sm_01"}|',
                    '{"type":"NET","ticket":2,"id":"[\\"NET\\",\\"REF\\"]"}||{"netType":null,"specialColor":null,"retLine":true,"differentialName":null,"isPositiveNet":false,"equalLengthGroupName":"SM"}|',
                    '{"type":"NET","ticket":3,"id":"[\\"NET\\",\\"SIG\\"]"}||{"netType":null,"specialColor":null,"retLine":true,"differentialName":null,"isPositiveNet":false,"equalLengthGroupName":"SM"}|',
                    '{"type":"LINE","ticket":4,"id":"r1"}||{"partitionId":"","groupId":0,"netName":"REF","layerId":1,"startX":0,"startY":50,"endX":508,"endY":50,"width":10,"locked":false,"zIndex":-1}|',
                    '{"type":"LINE","ticket":5,"id":"s1"}||{"partitionId":"","groupId":0,"netName":"SIG","layerId":1,"startX":0,"startY":250,"endX":500,"endY":250,"width":10,"locked":false,"zIndex":-1}|',
                ]
            ) + "\n"
            fp_sm = p / "sm.epcb2"
            fp_sm.write_text(sm_board, encoding="utf-8", newline="\n")
            doc_sm = load_epcb2(fp_sm)
            s_sm = tune_equal_length_group(doc_sm, "SM", cfg=MeanderConfig(target_group_skew_mil=1.0))
            sig_out = next(o for o in s_sm.outcomes if o.net_name == "SIG")
            self.assertEqual(sig_out.status, "MATCHED")
            self.assertAlmostEqual(sig_out.after_length_mil, 508.0, delta=0.5)
            self.assertLessEqual(s_sm.after_skew_mil, 0.5)
            self.assertEqual(len(check_sharp_corners(doc_sm)), 0)

            # Tiny deficit (0.3 mil < min 1-mil lobe gain 0.946 mil) must reject overshoot & never falsely claim MATCHED
            tiny_board = sm_board.replace('"endX":508', '"endX":500.3')
            fp_tiny = p / "tiny.epcb2"
            fp_tiny.write_text(tiny_board, encoding="utf-8", newline="\n")
            doc_tiny = load_epcb2(fp_tiny)
            s_tiny = tune_equal_length_group(doc_tiny, "SM", cfg=MeanderConfig(target_group_skew_mil=0.05))
            tiny_out = next(o for o in s_tiny.outcomes if o.net_name == "SIG")
            self.assertLessEqual(s_tiny.after_skew_mil, s_tiny.before_skew_mil + 1e-6)
            if abs(tiny_out.after_length_mil - tiny_out.target_length_mil) > 0.05:
                self.assertNotEqual(tiny_out.status, "MATCHED")
                self.assertGreater(tiny_out.remaining_shortfall_mil, 0.05)

            # C. U-turn 3-segment net: meandering bottom leg must NEVER collide with vertical turn or top return leg
            uturn_board = "\n".join(
                [
                    '{"type":"DOCHEAD","ticket":1,"id":"doc_pcb"}||{"docType":"PCB","uuid":"pcb_u_01"}|',
                    '{"type":"NET","ticket":2,"id":"[\\"NET\\",\\"REF\\"]"}||{"netType":null,"specialColor":null,"retLine":true,"differentialName":null,"isPositiveNet":false,"equalLengthGroupName":"UG"}|',
                    '{"type":"NET","ticket":3,"id":"[\\"NET\\",\\"UNET\\"]"}||{"netType":null,"specialColor":null,"retLine":true,"differentialName":null,"isPositiveNet":false,"equalLengthGroupName":"UG"}|',
                    '{"type":"LINE","ticket":4,"id":"r1"}||{"partitionId":"","groupId":0,"netName":"REF","layerId":1,"startX":0,"startY":50,"endX":980,"endY":50,"width":5,"locked":false,"zIndex":-1}|',
                    # U-shaped UNET: bottom leg (100,200)-(500,200) [400], turn (500,200)-(500,224) [24], top leg (500,224)-(100,224) [400] -> total 824 mil
                    '{"type":"LINE","ticket":5,"id":"u1"}||{"partitionId":"","groupId":0,"netName":"UNET","layerId":1,"startX":100,"startY":200,"endX":500,"endY":200,"width":5,"locked":false,"zIndex":-1}|',
                    '{"type":"LINE","ticket":6,"id":"u2"}||{"partitionId":"","groupId":0,"netName":"UNET","layerId":1,"startX":500,"startY":200,"endX":500,"endY":224,"width":5,"locked":false,"zIndex":-1}|',
                    '{"type":"LINE","ticket":7,"id":"u3"}||{"partitionId":"","groupId":0,"netName":"UNET","layerId":1,"startX":500,"startY":224,"endX":100,"endY":224,"width":5,"locked":false,"zIndex":-1}|',
                ]
            ) + "\n"
            fp_u = p / "uturn.epcb2"
            fp_u.write_text(uturn_board, encoding="utf-8", newline="\n")
            doc_u = load_epcb2(fp_u)
            s_u = tune_equal_length_group(doc_u, "UG", cfg=MeanderConfig(min_clearance_mil=6.0))
            self.assertLessEqual(s_u.after_skew_mil, 1.0)

            # Independently verify ZERO self-clearance violations (< 11 mil) along UNET:
            # build ordered chain from (100,200) -> ... -> (100,224) and check every pair
            # separated by geodesic path length >= 11.0 mil!
            u_segs = [r for r in doc_u.iter_pcb_records("LINE") if r.body.get("netName") == "UNET"]
            adj_segs: dict[tuple[int, int], list[tuple[int, tuple[float, float], tuple[float, float], float]]] = {}
            for idx_s, r in enumerate(u_segs):
                p1 = (float(r.body["startX"]), float(r.body["startY"]))
                p2 = (float(r.body["endX"]), float(r.body["endY"]))
                sl = math.hypot(p2[0] - p1[0], p2[1] - p1[1])
                k1 = (round(p1[0] * 10), round(p1[1] * 10))
                k2 = (round(p2[0] * 10), round(p2[1] * 10))
                adj_segs.setdefault(k1, []).append((idx_s, p1, p2, sl))
                adj_segs.setdefault(k2, []).append((idx_s, p2, p1, sl))

            # Walk the single continuous chain starting from (100, 200)
            chain: list[tuple[tuple[float, float], tuple[float, float], float]] = []
            cur_k = (1000, 2000)
            used_idx: set[int] = set()
            while True:
                nxt = next((e for e in adj_segs.get(cur_k, []) if e[0] not in used_idx), None)
                if nxt is None:
                    break
                idx_s, p1, p2, sl = nxt
                used_idx.add(idx_s)
                chain.append((p1, p2, sl))
                cur_k = (round(p2[0] * 10), round(p2[1] * 10))
            self.assertEqual(len(chain), len(u_segs), "U-turn net must remain one continuous chain")

            prefix = [0.0]
            for _, _, sl in chain:
                prefix.append(prefix[-1] + sl)

            for i in range(len(chain)):
                a1, a2, _ = chain[i]
                for j in range(i + 2, len(chain)):
                    arc_sep = prefix[j] - prefix[i + 1]
                    if arc_sep < 11.0:
                        continue  # separated only by a short 45-deg chamfer corner
                    b1, b2, _ = chain[j]
                    d = segment_distance(a1[0], a1[1], a2[0], a2[1], b1[0], b1[1], b2[0], b2[1])
                    self.assertGreaterEqual(d, 10.95, f"U-turn same-net self-collision: seg {i} vs {j}, dist={d:.2f} mil")

    # ------------------------------------------------------------------
    # P0 #5: Stateful TPcbSinglePolygon (ARC/CARC/R/CIRCLE), BOARD, FILL cutout, ARC, pad shapes & flips
    # ------------------------------------------------------------------
    def test_p0_5_single_polygon_parser_and_real_obstacles(self) -> None:
        # 1. Rounded rectangle with L + ARC (3 args: angle, endX, endY)
        arc_path = [
            10, 0,
            "L", 90, 0,
            "ARC", 90, 100, 10,
            "L", 100, 90,
            "ARC", 90, 90, 100,
            "L", 10, 100,
            "ARC", 90, 0, 90,
            "L", 0, 10,
            "ARC", 90, 10, 0,
        ]
        verts = parse_poly_path_vertices(arc_path)
        self.assertGreater(len(verts), 16)
        xs = [v[0] for v in verts]
        ys = [v[1] for v in verts]
        self.assertAlmostEqual(min(xs), 0.0, delta=0.5)
        self.assertAlmostEqual(max(xs), 100.0, delta=0.5)
        self.assertAlmostEqual(min(ys), 0.0, delta=0.5)
        self.assertAlmostEqual(max(ys), 100.0, delta=0.5)
        self.assertTrue(point_in_polygon(50.0, 50.0, verts))
        # Clipped corner outside R=10 fillet at (1, 1) must be OUTSIDE (not corrupted!)
        self.assertFalse(point_in_polygon(1.0, 1.0, verts))

        # 2. Standalone ["R", x, y, w, h, rot, cornerRadius] (Y-up top-left convention!)
        r_verts = parse_poly_path_vertices(["R", 100, 200, 300, 150, 0, 10])
        self.assertTrue(point_in_polygon(250.0, 125.0, r_verts))
        self.assertFalse(point_in_polygon(50.0, 125.0, r_verts))
        self.assertFalse(point_in_polygon(250.0, 250.0, r_verts))
        self.assertAlmostEqual(min(v[0] for v in r_verts), 100.0, delta=0.5)
        self.assertAlmostEqual(max(v[0] for v in r_verts), 400.0, delta=0.5)
        self.assertAlmostEqual(min(v[1] for v in r_verts), 50.0, delta=0.5)
        self.assertAlmostEqual(max(v[1] for v in r_verts), 200.0, delta=0.5)

        # 3. Standalone ["CIRCLE", cx, cy, r]
        c_verts = parse_poly_path_vertices(["CIRCLE", 250, 150, 40])
        self.assertGreaterEqual(len(c_verts), 16)
        self.assertTrue(point_in_polygon(250.0, 150.0, c_verts))
        self.assertFalse(point_in_polygon(250.0, 195.0, c_verts))

        # 4. BOARD outline + FILL layerId=12 parallel cutouts + ARC trace + RECT pad + bottom comp flip
        with tempfile.TemporaryDirectory() as td:
            board = "\n".join(
                [
                    '{"type":"DOCHEAD","ticket":1,"id":"fp1"}||{"docType":"FOOTPRINT","uuid":"fp_bot"}|',
                    # Pad 1 on Top (flips to Bottom=2 on bottom comp), Pad 2 on Bottom (flips to Top=1 on bottom comp!)
                    '{"type":"PAD","ticket":2,"id":"e1"}||{"groupId":0,"layerId":1,"locked":false,"zIndex":1,"netName":"","num":"1","centerX":-20,"centerY":10,"padAngle":0,"hole":null,"defaultPad":{"padType":"RECT","width":60,"height":15,"radius":0}}|"'.rstrip('"'),
                    '{"type":"PAD","ticket":3,"id":"e2"}||{"groupId":0,"layerId":2,"locked":false,"zIndex":2,"netName":"","num":"2","centerX":20,"centerY":10,"padAngle":0,"hole":null,"defaultPad":{"padType":"OVAL","width":40,"height":12}}|"'.rstrip('"'),
                    '{"type":"DOCHEAD","ticket":1,"id":"pcb1"}||{"docType":"PCB","uuid":"pcb_geom"}|',
                    '{"type":"BOARD","ticket":2,"id":"BOARD"}||{"path":[["R",0,500,800,500,0,0]]}|',
                    '{"type":"FILL","ticket":3,"id":"slot1"}||{"groupId":0,"netName":"","layerId":12,"width":0,"fillStyle":"SOLID","path":[["R",100,400,60,60,0,0],["CIRCLE",300,350,25]]}|',
                    '{"type":"ARC","ticket":4,"id":"arc1"}||{"groupId":0,"netName":"CLK","layerId":1,"startX":400,"startY":100,"endX":500,"endY":200,"angle":90,"width":6,"arcType":"DOT","locked":false,"zIndex":-1}|',
                    # Bottom-mounted component at (600, 300), angle=180 -> ly=-ly then rotate 180 => (cx - lx, cy + ly)
                    '{"type":"COMPONENT","ticket":5,"id":"c_bot"}||{"groupId":0,"layerId":2,"x":600,"y":300,"angle":180,"locked":false,"zIndex":-1}|',
                    '{"type":"ATTR","ticket":6,"id":"a_fp"}||{"parentId":"c_bot","layerId":4,"key":"Footprint","value":"fp_bot"}|',
                    '{"type":"PAD_NET","ticket":7,"id":"[\\"PAD_NET\\",\\"c_bot\\",\\"1\\",\\"e1\\"]"}||{"padNet":"GND"}|',
                    '{"type":"PAD_NET","ticket":8,"id":"[\\"PAD_NET\\",\\"c_bot\\",\\"2\\",\\"e2\\"]"}||{"padNet":"VCC"}|',
                ]
            ) + "\n"
            fp = Path(td) / "geom.epcb2"
            fp.write_text(board, encoding="utf-8", newline="\n")
            obs = build_obstacle_index(load_epcb2(fp))

            # BOARD outline blocks trace crossing x=0 edge
            ok_brd, _ = obs.check_segment_clearance(-10, 250, 20, 250, layer_id=1, half_width=2.5, min_clearance=6.0)
            self.assertFalse(ok_brd)
            # FILL layer 12 parallel cutouts block BOTH slot 1 (R at x=100..160, y=340..400) AND slot 2 (CIRCLE at 300,350)
            ok_s1, _ = obs.check_segment_clearance(110, 370, 150, 370, layer_id=1, half_width=2.5, min_clearance=6.0)
            ok_s2, _ = obs.check_segment_clearance(280, 350, 320, 350, layer_id=2, half_width=2.5, min_clearance=6.0)
            self.assertFalse(ok_s1)
            self.assertFalse(ok_s2)
            # ARC trace obstacle blocks crossing trace on L1
            ok_arc, _ = obs.check_segment_clearance(450, 100, 480, 130, layer_id=1, half_width=2.5, min_clearance=6.0, ignore_net="OTHER")
            self.assertFalse(ok_arc)

            # Bottom component pad 1 (local -20, +10, layer 1 -> board 620, 310, layer 2! RECT 60x15 -> hw=30, hh=7.5)
            p1 = next(c for c in obs.circles if c.record_id == "c_bot:e1")
            p2 = next(c for c in obs.circles if c.record_id == "c_bot:e2")
            self.assertEqual(p1.layer_id, 2)
            self.assertEqual(p2.layer_id, 1)  # Flipped Bottom(2) -> Top(1)!
            self.assertAlmostEqual(p1.cx, 620.0, delta=0.1)
            self.assertAlmostEqual(p1.cy, 310.0, delta=0.1)
            self.assertEqual(p1.shape, "rect")
            # Tight oriented-box clearance: trace 18 mil above pad center (y=328) clears narrow side (7.5 + 2.5 + 6 = 16 <= 18)!
            ok_pass, _ = obs.check_segment_clearance(590, 328, 650, 328, layer_id=2, half_width=2.5, min_clearance=6.0, ignore_net="SIG")
            self.assertTrue(ok_pass, "Tight RECT pad should allow trace 18 mil off narrow side (bloated circle blocked it!)")
            # Trace 14 mil above pad center (y=324) violates clearance (14 < 16)!
            ok_hit, _ = obs.check_segment_clearance(590, 324, 650, 324, layer_id=2, half_width=2.5, min_clearance=6.0, ignore_net="SIG")
            self.assertFalse(ok_hit)

    # ------------------------------------------------------------------
    # P0 #6: Case 4 void avoidance, delay-mode checks, LAYER_FILL/POURED/zIndex, 3W GND skip, diff-pair union
    # ------------------------------------------------------------------
    def test_p0_6_case4_void_avoidance_and_constraint_upgrades(self) -> None:
        case4 = REPO_ROOT / "examples" / "case4_multilayer_ddr4_stackup" / "ddr4_4layer.epcb2"
        doc4 = load_epcb2(case4)
        before_rep = analyze_board(doc4)
        before_v = run_all_constraint_checks(doc4, before_rep)  # auto mode detects heterogeneous L1+L16 velocities!
        self.assertEqual(len(before_v), 2)  # 1 EXCESS_SKEW (ps) + 1 SPLIT_PLANE_CROSSING (DDR4_DQ0_L1)

        summary4 = tune_equal_length_group(doc4, "DDR4_BYTE0", cfg=MeanderConfig(mode="delay", target_group_skew_ps=1.0))
        self.assertLessEqual(summary4.after_skew_ps, 1.0)
        after_rep = analyze_board(doc4)
        after_v = run_all_constraint_checks(doc4, after_rep)
        # Clean improvement 2 -> 1 (NO regression 1 -> 3!)
        self.assertEqual(len(after_v), 1, f"Expected 1 remaining violation on Case 4, got {after_v}")
        self.assertEqual(after_v[0].rule, "SPLIT_PLANE_CROSSING")
        self.assertEqual(after_v[0].net_names, ["DDR4_DQ0_L1"])
        # Exact midpoint interval measurement for 80-mil void [620..700]: must be ~80 mil (not +dt overcount!)
        self.assertAlmostEqual(after_v[0].measured, 80.0, delta=6.0)

        with tempfile.TemporaryDirectory() as td:
            p = Path(td)
            # Test LAYER_FILL + 6-layer LAYER_PHYS.zIndex adjacency + 3W GND guard skip + diff-pair interval union & localized split
            board = "\n".join(
                [
                    '{"type":"DOCHEAD","ticket":1,"id":"d1"}||{"docType":"PCB","uuid":"pcb_c6"}|',
                    '{"type":"LAYER_PHYS","ticket":2,"id":"[\\"LAYER_PHYS\\",1]"}||{"permittivity":4.4,"thickness":1.0,"zIndex":1}|',
                    '{"type":"LAYER_PHYS","ticket":3,"id":"[\\"LAYER_PHYS\\",15]"}||{"permittivity":4.4,"thickness":1.0,"zIndex":2}|',
                    '{"type":"LAYER_PHYS","ticket":4,"id":"[\\"LAYER_PHYS\\",17]"}||{"permittivity":4.4,"thickness":1.0,"zIndex":3}|',
                    '{"type":"LAYER_PHYS","ticket":5,"id":"[\\"LAYER_PHYS\\",18]"}||{"permittivity":4.4,"thickness":1.0,"zIndex":4}|',
                    # LAYER_FILL split plane on L18 (adjacent to L17 via zIndex 3 <-> 4) with 60-mil gap x in [400..460]
                    '{"type":"LAYER_FILL","ticket":6,"id":"[\\"LAYER_FILL\\",18]"}||{"fill":[{"id":"f1","netName":"GND","layerId":18,"path":[[0,0,"L",400,0,400,400,0,400,0,0],[460,0,"L",1000,0,1000,400,460,400,460,0]]}]}|',
                    '{"type":"NET","ticket":7,"id":"[\\"NET\\",\\"SIG17\\"]"}||{"differentialName":null,"equalLengthGroupName":null}|',
                    '{"type":"NET","ticket":8,"id":"[\\"NET\\",\\"GND\\"]"}||{"differentialName":null,"equalLengthGroupName":null}|',
                    '{"type":"NET","ticket":9,"id":"[\\"NET\\",\\"USB_P\\"]"}||{"differentialName":"USB0","isPositiveNet":true,"equalLengthGroupName":null}|',
                    '{"type":"NET","ticket":10,"id":"[\\"NET\\",\\"USB_N\\"]"}||{"differentialName":"USB0","isPositiveNet":false,"equalLengthGroupName":null}|',
                    # SIG17 on L17 crosses L18 split gap x in [400..460] (60 mil)
                    '{"type":"LINE","ticket":11,"id":"l1"}||{"netName":"SIG17","layerId":17,"startX":100,"startY":200,"endX":800,"endY":200,"width":5,"locked":false}|',
                    # GND guard trace 10 mil away from SIG17 -> MUST be skipped by check_3w_crosstalk!
                    '{"type":"LINE","ticket":12,"id":"l2"}||{"netName":"GND","layerId":17,"startX":100,"startY":210,"endX":800,"endY":210,"width":5,"locked":false}|',
                    # USB_P is 1000 mil; USB_N is segmented (400 + 400 = 800 coupled) with a 200-mil localized uncoupled tail!
                    '{"type":"LINE","ticket":13,"id":"u1"}||{"netName":"USB_P","layerId":1,"startX":0,"startY":100,"endX":1000,"endY":100,"width":5,"locked":false}|',
                    '{"type":"LINE","ticket":14,"id":"u2"}||{"netName":"USB_N","layerId":1,"startX":0,"startY":112,"endX":400,"endY":112,"width":5,"locked":false}|',
                    '{"type":"LINE","ticket":15,"id":"u3"}||{"netName":"USB_N","layerId":1,"startX":400,"startY":112,"endX":800,"endY":112,"width":5,"locked":false}|',
                    '{"type":"LINE","ticket":16,"id":"u4"}||{"netName":"USB_N","layerId":1,"startX":800,"startY":160,"endX":1000,"endY":160,"width":5,"locked":false}|',
                ]
            ) + "\n"
            fp = p / "c6.epcb2"
            fp.write_text(board, encoding="utf-8", newline="\n")
            doc6 = load_epcb2(fp)
            rep6 = analyze_board(doc6)

            # 1) LAYER_FILL + LAYER_PHYS.zIndex detects L17 over L18 split (~60 mil)
            splits = check_split_plane_crossings(doc6)
            self.assertEqual(len(splits), 1)
            self.assertEqual(splits[0].net_names, ["SIG17"])
            self.assertAlmostEqual(splits[0].measured, 60.0, delta=6.0)

            # 2) GND guard trace skipped by 3W crosstalk
            self.assertEqual(len(check_3w_crosstalk(doc6, rep6)), 0)

            # 3) Diff pair interval union sees 80% coupled (>70%) BUT localized 200-mil uncoupled run > 150-mil limit!
            dp_v = check_diff_pair_coupling(doc6, rep6, max_uncoupled_length_mil=150.0)
            self.assertEqual(len(dp_v), 1)
            self.assertEqual(dp_v[0].unit, "mil")
            self.assertAlmostEqual(dp_v[0].measured, 200.0, delta=1.0)
            # With max_uncoupled_length_mil=250 -> passes (confirming interval union aggregated 400+400=800 -> 80%!)
            self.assertEqual(len(check_diff_pair_coupling(doc6, rep6, max_uncoupled_length_mil=250.0)), 0)

    # ------------------------------------------------------------------
    # P1 #2: analyzer via/pad delay separation, ARC counts, topology mid-seg VIA + ARC, codec BOM & real PCB1
    # ------------------------------------------------------------------
    def test_p1_2_analyzer_topology_and_real_epcb2_codec(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td)
            board = "\n".join(
                [
                    '{"type":"DOCHEAD","ticket":1}||{"docType":"PCB","uuid":"pcb_p1"}|',
                    '{"type":"NET","ticket":2,"id":"[\\"NET\\",\\"\\"]"}|||',
                    '{"type":"NET","ticket":3,"id":"[\\"NET\\",\\"SIG\\"]"}||{"differentialName":null,"equalLengthGroupName":null}|',
                    '{"type":"PAD_NET","ticket":4,"id":"[\\"PAD_NET\\",\\"c1\\",\\"1\\",\\"e1\\"]"}||{"padNet":"SIG","padLen":50.0,"propagationDelay":null}|',
                    # Standalone PAD with padLen=100 (stored x10 -> 10.0 mil!)
                    '{"type":"PAD","ticket":5,"id":"p_std"}||{"netName":"SIG","layerId":1,"centerX":0,"centerY":0,"padLen":100}|',
                    # VIA with propagationDelay=10.0 ps sitting MID-SEGMENT on L1 trace (0,0)->(200,0) at (100,0)
                    '{"type":"VIA","ticket":6,"id":"v1"}||{"netName":"SIG","centerX":100,"centerY":0,"viaDiameter":24,"propagationDelay":10.0}|',
                    '{"type":"LINE","ticket":7,"id":"l1"}||{"netName":"SIG","layerId":1,"startX":0,"startY":0,"endX":200,"endY":0,"width":5,"locked":false}|',
                    # L2 ARC starting at the mid-segment VIA (100,0) -> (200,100) with 90-deg sweep
                    '{"type":"ARC","ticket":8,"id":"a1"}||{"netName":"SIG","layerId":2,"startX":100,"startY":0,"endX":200,"endY":100,"angle":90,"width":5,"arcType":"DOT","locked":false}',
                ]
            )
            # Write with UTF-8 BOM and final line lacking trailing '|'
            fp = p / "bom_real.epcb2"
            fp.write_bytes(b"\xef\xbb\xbf" + board.encode("utf-8"))

            doc = load_epcb2(fp)
            rep = analyze_board(doc)
            self.assertNotIn("", rep.net_stats)
            st = rep.net_stats["SIG"]
            # segment_count includes LINE + ARC = 2
            self.assertEqual(st.segment_count, 2)
            self.assertEqual(rep.total_segments, 2)
            # pad_length_mil = 50.0 (PAD_NET) + 10.0 (PAD padLen/10) = 60.0
            self.assertAlmostEqual(st.pad_length_mil, 60.0, delta=0.01)
            # VIA delay (10 ps) must NOT suppress pad_length_mil ToF (~10.66 ps)!
            # Trace L1 (200 mil / ~6.5) ~ 30.8 + ARC (~111 mil / ~6.5) ~ 17.1 + VIA 10.0 + PAD ~ 10.66 >= 65 ps
            self.assertGreater(st.tof_ps, 65.0)

            # Topology: mid-segment VIA bridges L1 LINE to L2 ARC -> single connected component (NOT DISCONNECTED!)
            topos = analyze_net_topologies(doc)
            self.assertEqual(topos["SIG"].connected_components, 1)
            self.assertNotEqual(topos["SIG"].topology, "DISCONNECTED")

        # Smoke test real JLCEDA Pro v4.1.140 .epcb2 if present in workspace
        real_epcb = REPO_ROOT / "examples" / "case5_real_eprj3" / "pcb" / "PCB1.epcb2"
        if real_epcb.is_file():
            rdoc = load_epcb2(real_epcb)
            rrep = analyze_board(rdoc)
            self.assertGreaterEqual(len(rrep.net_stats), 10)
            self.assertNotIn("", rrep.net_stats)
            # Must not crash on real POURED / LAYER_PHYS / COMPONENT / PAD_NET
            _ = run_all_constraint_checks(rdoc, rrep)
            raudit = audit_board_impedance(rdoc)
            self.assertGreaterEqual(len(raudit["impedances"]), 1)
            self.assertGreaterEqual(len(raudit["diff_impedances"]), 1)


if __name__ == "__main__":
    unittest.main()
