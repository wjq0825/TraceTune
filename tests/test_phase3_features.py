"""Tests for Phase 3 features: diff-pair coupling, Markdown reporter, and multi-vendor LLM advisor."""

from __future__ import annotations

from pathlib import Path

from tracetune.analyzer import analyze_board
from tracetune.codec import load_epcb2
from tracetune.constraints import check_diff_pair_coupling, run_all_constraint_checks
from tracetune.llm_advisor import (
    BUILTIN_PROVIDERS,
    build_advisor_prompt,
    extract_json_object,
    validate_tuning_policy,
)
from tracetune.meander import tune_equal_length_group
from tracetune.reporter import generate_markdown_report, write_markdown_report


def test_diff_pair_coupling_detection(tmp_path: Path) -> None:
    board = "\n".join(
        [
            '{"type":"DOCHEAD","ticket":1,"id":"doc_pcb"}||{"docType":"PCB","uuid":"pcb_dp_01"}|',
            '{"type":"NET","ticket":2,"id":"[\\"NET\\",\\"USB_DP\\"]"}||{"netType":null,"specialColor":null,"retLine":true,"differentialName":"USB_DIFF","isPositiveNet":true,"equalLengthGroupName":null}|',
            '{"type":"NET","ticket":3,"id":"[\\"NET\\",\\"USB_DM\\"]"}||{"netType":null,"specialColor":null,"retLine":true,"differentialName":"USB_DIFF","isPositiveNet":false,"equalLengthGroupName":null}|',
            # 60 mil apart (> 3.5 * 5 = 17.5 mil) -> uncoupled warning
            '{"type":"LINE","ticket":4,"id":"u1"}||{"partitionId":"","groupId":0,"netName":"USB_DP","layerId":1,"startX":0,"startY":100,"endX":400,"endY":100,"width":5,"locked":false,"zIndex":-1}|',
            '{"type":"LINE","ticket":5,"id":"u2"}||{"partitionId":"","groupId":0,"netName":"USB_DM","layerId":1,"startX":0,"startY":160,"endX":400,"endY":160,"width":5,"locked":false,"zIndex":-1}|',
        ]
    ) + "\n"
    epcb = tmp_path / "usb.epcb2"
    epcb.write_text(board, encoding="utf-8", newline="\n")
    doc = load_epcb2(epcb)
    rep = analyze_board(doc)
    v = check_diff_pair_coupling(doc, rep)
    assert len(v) == 1
    assert v[0].rule == "DIFF_PAIR_UNCOUPLED"


def test_markdown_reporter(tmp_path: Path) -> None:
    repo_root = Path(__file__).resolve().parents[1]
    case1 = repo_root / "examples" / "case1_ddr_byte_lane" / "ddr_byte0.epcb2"
    doc = load_epcb2(case1)
    before_rep = analyze_board(doc)
    before_v = run_all_constraint_checks(doc, before_rep)
    summary = tune_equal_length_group(doc, "DDR_BYTE0")
    after_rep = analyze_board(doc)
    after_v = run_all_constraint_checks(doc, after_rep)

    md = generate_markdown_report(
        "ddr_byte0.epcb2",
        before_rep,
        before_v,
        tuning_summary=summary,
        after_report=after_rep,
        after_violations=after_v,
        format_validate_result={"ok": True, "summary": {"error": 0, "warning": 0}},
    )
    out = write_markdown_report(tmp_path / "report.md", md)
    text = out.read_text(encoding="utf-8")
    assert "DDR_BYTE0" in text
    assert "297.00 mil" in text
    assert "0.00 mil" in text
    assert "PASS (error=0, warning=0)" in text


def test_llm_advisor_protocol_and_validation() -> None:
    assert len(BUILTIN_PROVIDERS) >= 12
    raw = 'Here is the plan:\n```json\n{"target_group": "DDR_BYTE0", "max_group_skew_mil": 5.0, "max_diff_skew_mil": 2.0, "clearance_mil": 6.0, "priority_fixes": ["Match DDR_BYTE0"]}\n```'
    parsed = extract_json_object(raw)
    ok, msg = validate_tuning_policy(parsed, {"DDR_BYTE0", "DDR_DQS0"})
    assert ok, msg

    bad_ok, _ = validate_tuning_policy({"target_group": "UNKNOWN", "max_group_skew_mil": 5.0, "max_diff_skew_mil": 2.0, "clearance_mil": 6.0, "priority_fixes": []}, {"DDR_BYTE0"})
    assert not bad_ok

    prompt = build_advisor_prompt({"equal_length_groups": [{"group_name": "DDR_BYTE0", "skew_mil": 297.0, "member_count": 6}], "differential_pairs": [], "violations": []})
    assert "DDR_BYTE0" in prompt
