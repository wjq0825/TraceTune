"""Tests for lossless .epcb2 codec and high-speed length/skew analyzer."""

from __future__ import annotations

import json
from pathlib import Path

from tracetune.analyzer import analyze_board
from tracetune.cli import main as cli_main
from tracetune.codec import EpcbRecord, load_epcb2


SAMPLE_EPCB2 = "\n".join(
    [
        '{"type":"DOCHEAD","ticket":1,"id":"doc_pcb"}||{"docType":"PCB","uuid":"pcb_uuid_001"}|',
        '{"type":"NET","ticket":2,"id":"[\\"NET\\",\\"DDR_DQ0\\"]"}||{"netType":null,"specialColor":null,"retLine":true,"differentialName":null,"isPositiveNet":false,"equalLengthGroupName":"DDR_BYTE0"}|',
        '{"type":"NET","ticket":3,"id":"[\\"NET\\",\\"DDR_DQ1\\"]"}||{"netType":null,"specialColor":null,"retLine":true,"differentialName":null,"isPositiveNet":false,"equalLengthGroupName":"DDR_BYTE0"}|',
        '{"type":"NET","ticket":4,"id":"[\\"NET\\",\\"DDR_DQS_P\\"]"}||{"netType":null,"specialColor":null,"retLine":true,"differentialName":"DDR_DQS0","isPositiveNet":true,"equalLengthGroupName":"DDR_BYTE0"}|',
        '{"type":"NET","ticket":5,"id":"[\\"NET\\",\\"DDR_DQS_N\\"]"}||{"netType":null,"specialColor":null,"retLine":true,"differentialName":"DDR_DQS0","isPositiveNet":false,"equalLengthGroupName":"DDR_BYTE0"}|',
        '{"type":"PAD_NET","ticket":6,"id":"[\\"PAD_NET\\",\\"c1\\",\\"A1\\",\\"e1\\"]"}||{"partitionId":"","padNet":"DDR_DQ0","padLen":25.0,"propagationDelay":null,"attrsMap":{}}|',
        '{"type":"LINE","ticket":7,"id":"0000000000000001"}||{"partitionId":"","groupId":0,"netName":"DDR_DQ0","layerId":1,"startX":100,"startY":100,"endX":500,"endY":100,"width":5,"locked":false,"zIndex":-1}|',
        '{"type":"LINE","ticket":8,"id":"0000000000000002"}||{"partitionId":"","groupId":0,"netName":"DDR_DQ1","layerId":1,"startX":100,"startY":120,"endX":350,"endY":120,"width":5,"locked":false,"zIndex":-1}|',
        '{"type":"LINE","ticket":9,"id":"0000000000000003"}||{"partitionId":"","groupId":0,"netName":"DDR_DQS_P","layerId":1,"startX":100,"startY":140,"endX":480,"endY":140,"width":5,"locked":false,"zIndex":-1}|',
        '{"type":"LINE","ticket":10,"id":"0000000000000004"}||{"partitionId":"","groupId":0,"netName":"DDR_DQS_N","layerId":1,"startX":100,"startY":150,"endX":450,"endY":150,"width":5,"locked":false,"zIndex":-1}|',
    ]
) + "\n"


def test_lossless_roundtrip(tmp_path: Path) -> None:
    epcb = tmp_path / "board.epcb2"
    epcb.write_text(SAMPLE_EPCB2, encoding="utf-8", newline="\n")

    doc = load_epcb2(epcb)
    out = tmp_path / "roundtrip.epcb2"
    doc.write(out)

    assert out.read_bytes() == epcb.read_bytes()


def test_replace_record_preserves_untouched_and_lf(tmp_path: Path) -> None:
    epcb = tmp_path / "board.epcb2"
    epcb.write_text(SAMPLE_EPCB2, encoding="utf-8", newline="\n")

    doc = load_epcb2(epcb)
    next_tk = doc.next_ticket()
    new_id = doc.generate_id()
    replacement = EpcbRecord(
        type="LINE",
        ticket=next_tk,
        id=new_id,
        body={
            "partitionId": "",
            "groupId": 0,
            "netName": "DDR_DQ1",
            "layerId": 1,
            "startX": 100,
            "startY": 120,
            "endX": 525,
            "endY": 120,
            "width": 5,
            "locked": False,
            "zIndex": -1,
        },
        dirty=True,
    )
    assert doc.replace_pcb_record("0000000000000002", [replacement])
    out = tmp_path / "edited.epcb2"
    doc.write(out)

    raw_bytes = out.read_bytes()
    assert b"\r\n" not in raw_bytes
    reloaded = load_epcb2(out)
    assert len(reloaded.iter_pcb_records("LINE")) == 4
    assert reloaded.next_ticket() == next_tk + 1


def test_analyze_board_skew_and_pad_length(tmp_path: Path) -> None:
    epcb = tmp_path / "board.epcb2"
    epcb.write_text(SAMPLE_EPCB2, encoding="utf-8", newline="\n")

    doc = load_epcb2(epcb)
    report = analyze_board(doc)

    # DDR_DQ0: 400 mil trace + 25 mil padLen = 425 mil
    assert report.net_stats["DDR_DQ0"].total_length_mil == 425.0
    # DDR_DQ1: 250 mil trace
    assert report.net_stats["DDR_DQ1"].total_length_mil == 250.0

    assert len(report.equal_length_groups) == 1
    byte0 = report.equal_length_groups[0]
    assert byte0.group_name == "DDR_BYTE0"
    assert byte0.skew_mil == 175.0  # 425 - 250

    assert len(report.differential_pairs) == 1
    dqs = report.differential_pairs[0]
    assert dqs.group_name == "DDR_DQS0"
    assert dqs.skew_mil == 30.0  # 380 - 350


def test_cli_analyze_json(tmp_path: Path, capsys) -> None:
    epcb = tmp_path / "board.epcb2"
    epcb.write_text(SAMPLE_EPCB2, encoding="utf-8", newline="\n")

    rc = cli_main(["analyze", str(epcb), "--json"])
    assert rc == 0
    captured = json.loads(capsys.readouterr().out)
    assert captured["total_nets"] == 4
    assert captured["equal_length_groups"][0]["skew_mil"] == 175.0
    assert captured["differential_pairs"][0]["skew_mil"] == 30.0
