"""Zero-dependency MCP (Model Context Protocol) JSON-RPC 2.0 stdio server for TraceTune."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

from tracetune import __version__
from tracetune.analyzer import analyze_board
from tracetune.codec import find_epcb2_files, load_epcb2
from tracetune.constraints import run_all_constraint_checks
from tracetune.diff import compute_semantic_diff
from tracetune.lceda_bridge import LcedaBridge
from tracetune.meander import MeanderConfig, tune_equal_length_group
from tracetune.visualizer import render_epcb2_svg

TOOLS_SCHEMA: list[dict[str, Any]] = [
    {
        "name": "tracetune_analyze_pcb",
        "description": (
            "Analyze a JLCEDA Pro .eprj3 project or .epcb2 file for high-speed net lengths, "
            "ToF, equal-length group skew, differential pair skew, 3W crosstalk, and sharp corners."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "target": {"type": "string", "description": "Path to .epcb2 file or .eprj3 directory"},
                "max_group_skew_mil": {"type": "number", "default": 5.0},
                "max_diff_skew_mil": {"type": "number", "default": 2.0},
            },
            "required": ["target"],
        },
    },
    {
        "name": "tracetune_tune_length",
        "description": (
            "Run deterministic obstacle-avoiding 45-degree meander length matching on an "
            "equal-length group or differential pair and write back a valid .epcb2 file."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "target": {"type": "string", "description": "Path to .epcb2 file or .eprj3 directory"},
                "group": {"type": "string", "description": "Equal-length group or differential pair name"},
                "output": {"type": "string", "description": "Optional output .epcb2 path"},
                "clearance_mil": {"type": "number", "default": 6.0},
                "max_amplitude_mil": {"type": "number", "default": 80.0},
            },
            "required": ["target", "group"],
        },
    },
    {
        "name": "tracetune_validate_format",
        "description": "Validate an .epcb2 file using the official JLCEDA Pro CLI (`format validate`).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "file_path": {"type": "string", "description": "Path to .epcb2 file"},
                "lenient": {"type": "boolean", "default": False},
            },
            "required": ["file_path"],
        },
    },
    {
        "name": "tracetune_render_svg",
        "description": "Render an .epcb2 board (traces, vias, outline, and violation markers) to SVG.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "target": {"type": "string", "description": "Path to .epcb2 file or .eprj3 directory"},
                "output_svg": {"type": "string", "description": "Output SVG file path"},
            },
            "required": ["target", "output_svg"],
        },
    },
    {
        "name": "tracetune_semantic_diff",
        "description": "Compute semantic net/length/lossless diff between before and after .epcb2 files.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "before": {"type": "string", "description": "Path to original .epcb2"},
                "after": {"type": "string", "description": "Path to tuned .epcb2"},
            },
            "required": ["before", "after"],
        },
    },
]


def handle_tool_call(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    if name == "tracetune_analyze_pcb":
        files = find_epcb2_files(arguments["target"])
        if not files:
            raise FileNotFoundError(f"No .epcb2 found at {arguments['target']}")
        doc = load_epcb2(files[0])
        report = analyze_board(doc)
        violations = run_all_constraint_checks(
            doc,
            report,
            max_group_skew_mil=float(arguments.get("max_group_skew_mil", 5.0)),
            max_diff_skew_mil=float(arguments.get("max_diff_skew_mil", 2.0)),
        )
        res = report.to_dict()
        res["file"] = str(files[0])
        res["violations"] = [v.to_dict() for v in violations]
        return res

    if name == "tracetune_tune_length":
        files = find_epcb2_files(arguments["target"])
        if not files:
            raise FileNotFoundError(f"No .epcb2 found at {arguments['target']}")
        doc = load_epcb2(files[0])
        cfg = MeanderConfig(
            min_clearance_mil=float(arguments.get("clearance_mil", 6.0)),
            max_amplitude_mil=float(arguments.get("max_amplitude_mil", 80.0)),
        )
        summary = tune_equal_length_group(doc, str(arguments["group"]), cfg=cfg)
        out = Path(arguments["output"]) if arguments.get("output") else files[0]
        doc.write(out)
        res = summary.to_dict()
        res["output_file"] = str(out)
        return res

    if name == "tracetune_validate_format":
        bridge = LcedaBridge()
        resp = bridge.format_validate(
            arguments["file_path"], lenient=bool(arguments.get("lenient", False))
        )
        return {"ok": resp.ok, "value": resp.value, "error": resp.error}

    if name == "tracetune_render_svg":
        files = find_epcb2_files(arguments["target"])
        if not files:
            raise FileNotFoundError(f"No .epcb2 found at {arguments['target']}")
        doc = load_epcb2(files[0])
        report = analyze_board(doc)
        violations = run_all_constraint_checks(doc, report)
        out = render_epcb2_svg(doc, arguments["output_svg"], violations=violations)
        return {"svg_path": str(out), "violation_count": len(violations)}

    if name == "tracetune_semantic_diff":
        bf = find_epcb2_files(arguments["before"])
        af = find_epcb2_files(arguments["after"])
        if not bf or not af:
            raise FileNotFoundError("Could not locate before/after .epcb2 files")
        return compute_semantic_diff(load_epcb2(bf[0]), load_epcb2(af[0])).to_dict()

    raise ValueError(f"Unknown tool: {name}")


def serve_stdio() -> None:
    """Serve MCP JSON-RPC 2.0 requests over stdin/stdout (newline-delimited JSON)."""
    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        req_id: Any = None
        try:
            msg = json.loads(line)
            req_id = msg.get("id")
            method = msg.get("method")
            params = msg.get("params") or {}

            if method == "initialize":
                result = {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "tracetune", "version": __version__},
                }
            elif method == "notifications/initialized":
                continue
            elif method == "tools/list":
                result = {"tools": TOOLS_SCHEMA}
            elif method == "tools/call":
                tool_name = params.get("name", "")
                tool_args = params.get("arguments") or {}
                payload = handle_tool_call(tool_name, tool_args)
                result = {
                    "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False, indent=2)}],
                    "isError": False,
                }
            else:
                raise ValueError(f"Unsupported MCP method: {method}")

            if req_id is not None:
                sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": req_id, "result": result}) + "\n")
                sys.stdout.flush()
        except Exception as exc:
            if req_id is not None:
                err_resp = {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32000, "message": str(exc)},
                }
                sys.stdout.write(json.dumps(err_resp) + "\n")
                sys.stdout.flush()


if __name__ == "__main__":
    serve_stdio()
