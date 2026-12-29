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
from tracetune.impedance import audit_board_impedance
from tracetune.lceda_bridge import LcedaBridge
from tracetune.live_workflow import verify_live_project
import tracetune.meander as meander_mod
from tracetune.meander import MeanderConfig, tune_coupled_diff_pair, tune_equal_length_group
from tracetune.visualizer import render_epcb2_svg

SUPPORTED_PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")
DEFAULT_PROTOCOL_VERSION = "2024-11-05"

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
            "Run deterministic obstacle-avoiding 45-degree meander length/delay matching on an "
            "equal-length group, differential pair, or all groups (`all=true`) and write back a valid .epcb2 file."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "target": {"type": "string", "description": "Path to .epcb2 file or .eprj3 directory"},
                "group": {"type": "string", "description": "Equal-length group or differential pair name"},
                "all": {
                    "type": "boolean",
                    "default": False,
                    "description": "Tune all equal-length groups and standalone differential pairs without double-tuning",
                },
                "mode": {"type": "string", "enum": ["length", "delay"], "default": "length"},
                "output": {"type": "string", "description": "Optional output .epcb2 path"},
                "max_group_skew_mil": {"type": "number", "default": 5.0},
                "max_diff_skew_mil": {"type": "number", "default": 2.0},
                "target_group_skew_ps": {"type": "number", "default": 1.0},
                "clearance_mil": {"type": "number", "default": 6.0},
                "max_amplitude_mil": {"type": "number", "default": 80.0},
            },
            "required": ["target"],
        },
    },
    {
        "name": "tracetune_tune_coupled_diff_pair",
        "description": (
            "Run synchronized concentric-offset coupled differential-pair length tuning that preserves "
            "constant P/N spacing and ~0 intra-pair skew, writing back a valid .epcb2 file."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "target": {"type": "string", "description": "Path to .epcb2 file or .eprj3 directory"},
                "diff_pair": {"type": "string", "description": "Differential pair name (e.g. DDR_DQS0, MIPI_CLK)"},
                "target_length_mil": {"type": "number", "description": "Target coupled length in mil"},
                "output": {"type": "string", "description": "Optional output .epcb2 path"},
                "max_group_skew_mil": {"type": "number", "default": 5.0},
                "max_diff_skew_mil": {"type": "number", "default": 2.0},
                "clearance_mil": {"type": "number", "default": 6.0},
                "max_amplitude_mil": {"type": "number", "default": 80.0},
            },
            "required": ["target", "diff_pair", "target_length_mil"],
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
        "name": "tracetune_verify_live",
        "description": (
            "Run official JLCEDA Pro format validation and optional headless native PCB DRC "
            "(`eda.pcb_Drc`) plus rendered PCB screenshot export on an .epcb2 or .eprj3 project."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "target": {"type": "string", "description": "Path to .epcb2 file, .eprj3 manifest, or .eprj3 folder"},
                "run_native_drc": {"type": "boolean", "default": False},
                "screenshot_out": {"type": "string", "description": "Optional PNG screenshot output path"},
                "lenient": {"type": "boolean", "default": False},
                "lceda_bin": {"type": "string", "description": "Optional explicit path to lceda-pro executable"},
            },
            "required": ["target"],
        },
    },
    {
        "name": "tracetune_render_svg",
        "description": "Render an .epcb2 board (traces, arcs, pads, planes, outline, and violation markers) to SVG.",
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
    {
        "name": "tracetune_check_impedance",
        "description": (
            "Compute IPC-2141 characteristic impedance Z0/Zdiff, dielectric insertion loss, and "
            "DDR/high-speed UI timing margin from JLCEDA LAYER_PHYS stackup records."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "target": {"type": "string", "description": "Path to .epcb2 file or .eprj3 directory"},
                "target_z0_ohm": {"type": "number", "default": 50.0},
                "target_zdiff_ohm": {"type": "number", "default": 100.0},
                "tolerance_pct": {"type": "number", "default": 10.0},
                "freq_ghz": {"type": "number", "default": 1.6},
                "data_rate_mtps": {"type": "number", "default": 1600.0},
            },
            "required": ["target"],
        },
    },
]

_TOOLS_BY_NAME: dict[str, dict[str, Any]] = {t["name"]: t for t in TOOLS_SCHEMA}


class McpInvalidParamsError(ValueError):
    """Raised when MCP JSON-RPC params or tool arguments fail schema validation (-32602)."""


def _validate_tool_arguments(name: str, arguments: Any) -> dict[str, Any]:
    """Validate tool name and arguments against TOOLS_SCHEMA, raising McpInvalidParamsError (-32602)."""
    if not isinstance(name, str) or name not in _TOOLS_BY_NAME:
        raise McpInvalidParamsError(f"Unknown tool: {name}")
    if arguments is None:
        arguments = {}
    if not isinstance(arguments, dict):
        raise McpInvalidParamsError(f"Tool '{name}' arguments must be a JSON object")

    schema = _TOOLS_BY_NAME[name]["inputSchema"]
    props = schema.get("properties", {})
    for req_key in schema.get("required", []):
        if req_key not in arguments or arguments[req_key] is None:
            raise McpInvalidParamsError(f"Missing required argument '{req_key}' for tool '{name}'")
        if props.get(req_key, {}).get("type") == "string" and (
            not isinstance(arguments[req_key], str) or not arguments[req_key].strip()
        ):
            raise McpInvalidParamsError(
                f"Argument '{req_key}' for tool '{name}' must be a non-empty string"
            )

    for key, val in arguments.items():
        if val is None or key not in props:
            continue
        spec = props[key]
        expected_type = spec.get("type")
        if expected_type == "string" and not isinstance(val, str):
            raise McpInvalidParamsError(f"Argument '{key}' for tool '{name}' must be a string")
        elif expected_type == "boolean" and not isinstance(val, bool):
            raise McpInvalidParamsError(f"Argument '{key}' for tool '{name}' must be a boolean")
        elif expected_type == "number" and (isinstance(val, bool) or not isinstance(val, (int, float))):
            raise McpInvalidParamsError(f"Argument '{key}' for tool '{name}' must be a number")
        if "enum" in spec and val not in spec["enum"]:
            raise McpInvalidParamsError(
                f"Argument '{key}' for tool '{name}' must be one of {spec['enum']}"
            )

    if name == "tracetune_tune_length":
        tune_all = bool(arguments.get("all", False))
        group = arguments.get("group")
        if not tune_all and (not isinstance(group, str) or not group.strip()):
            raise McpInvalidParamsError(
                "Tool 'tracetune_tune_length' requires either 'group' or 'all': true"
            )

    return arguments


def _batch_tune_document(doc: Any, cfg: MeanderConfig) -> list[dict[str, Any]]:
    """Batch-tune all equal-length groups and standalone diff pairs without double-tuning."""
    tune_all_fn = getattr(meander_mod, "tune_all_groups", None)
    if callable(tune_all_fn):
        res = tune_all_fn(doc, cfg)
        if isinstance(res, list):
            return [item.to_dict() if hasattr(item, "to_dict") else item for item in res]
        if isinstance(res, dict) and isinstance(res.get("groups"), list):
            return [item.to_dict() if hasattr(item, "to_dict") else item for item in res["groups"]]
        if hasattr(res, "to_dict"):
            return [res.to_dict()]
        return [res]

    rep = analyze_board(doc)
    covered_nets: set[str] = set()
    summaries: list[dict[str, Any]] = []
    for grp in rep.equal_length_groups:
        summaries.append(tune_equal_length_group(doc, grp.group_name, cfg=cfg).to_dict())
        covered_nets.update(m.net_name for m in grp.members)
    for dp in rep.differential_pairs:
        dp_nets = {m.net_name for m in dp.members}
        if not dp_nets.issubset(covered_nets):
            summaries.append(tune_equal_length_group(doc, dp.group_name, cfg=cfg).to_dict())
    return summaries


def handle_tool_call(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    args = _validate_tool_arguments(name, arguments)

    if name == "tracetune_analyze_pcb":
        files = find_epcb2_files(args["target"])
        if not files:
            raise FileNotFoundError(f"No .epcb2 found at {args['target']}")
        doc = load_epcb2(files[0])
        report = analyze_board(doc)
        violations = run_all_constraint_checks(
            doc,
            report,
            max_group_skew_mil=float(args.get("max_group_skew_mil", 5.0)),
            max_diff_skew_mil=float(args.get("max_diff_skew_mil", 2.0)),
        )
        res = report.to_dict()
        res["file"] = str(files[0])
        res["violations"] = [v.to_dict() for v in violations]
        return res

    if name == "tracetune_tune_length":
        files = find_epcb2_files(args["target"])
        if not files:
            raise FileNotFoundError(f"No .epcb2 found at {args['target']}")
        doc = load_epcb2(files[0])
        cfg = MeanderConfig(
            mode=str(args.get("mode", "length")),
            target_group_skew_mil=float(args.get("max_group_skew_mil", 5.0)),
            target_diff_skew_mil=float(args.get("max_diff_skew_mil", 2.0)),
            target_group_skew_ps=float(args.get("target_group_skew_ps", 1.0)),
            min_clearance_mil=float(args.get("clearance_mil", 6.0)),
            max_amplitude_mil=float(args.get("max_amplitude_mil", 80.0)),
        )
        out = Path(args["output"]) if args.get("output") else files[0]
        if bool(args.get("all", False)):
            groups = _batch_tune_document(doc, cfg)
            doc.write(out)
            return {"output_file": str(out), "mode": cfg.mode, "groups": groups}
        summary = tune_equal_length_group(doc, str(args["group"]), cfg=cfg)
        doc.write(out)
        res = summary.to_dict()
        res["output_file"] = str(out)
        return res

    if name == "tracetune_tune_coupled_diff_pair":
        files = find_epcb2_files(args["target"])
        if not files:
            raise FileNotFoundError(f"No .epcb2 found at {args['target']}")
        doc = load_epcb2(files[0])
        cfg = MeanderConfig(
            target_group_skew_mil=float(args.get("max_group_skew_mil", 5.0)),
            target_diff_skew_mil=float(args.get("max_diff_skew_mil", 2.0)),
            min_clearance_mil=float(args.get("clearance_mil", 6.0)),
            max_amplitude_mil=float(args.get("max_amplitude_mil", 80.0)),
        )
        res = tune_coupled_diff_pair(
            doc,
            str(args["diff_pair"]),
            target_length_mil=float(args["target_length_mil"]),
            cfg=cfg,
        )
        out = Path(args["output"]) if args.get("output") else files[0]
        doc.write(out)
        res["output_file"] = str(out)
        return res

    if name == "tracetune_validate_format":
        bridge = LcedaBridge()
        resp = bridge.format_validate(
            args["file_path"], lenient=bool(args.get("lenient", False))
        )
        val_ok = bool(resp.ok and isinstance(resp.value, dict) and resp.value.get("ok") is True)
        return {"ok": val_ok, "cli_ok": resp.ok, "value": resp.value, "error": resp.error}

    if name == "tracetune_verify_live":
        return verify_live_project(
            args["target"],
            lceda_bin=args.get("lceda_bin"),
            run_native_drc=bool(args.get("run_native_drc", False)),
            screenshot_out=args.get("screenshot_out"),
            lenient=bool(args.get("lenient", False)),
        )

    if name == "tracetune_render_svg":
        files = find_epcb2_files(args["target"])
        if not files:
            raise FileNotFoundError(f"No .epcb2 found at {args['target']}")
        doc = load_epcb2(files[0])
        report = analyze_board(doc)
        violations = run_all_constraint_checks(doc, report)
        out = render_epcb2_svg(doc, args["output_svg"], violations=violations)
        return {"svg_path": str(out), "violation_count": len(violations)}

    if name == "tracetune_semantic_diff":
        bf = find_epcb2_files(args["before"])
        af = find_epcb2_files(args["after"])
        if not bf or not af:
            raise FileNotFoundError("Could not locate before/after .epcb2 files")
        return compute_semantic_diff(load_epcb2(bf[0]), load_epcb2(af[0])).to_dict()

    if name == "tracetune_check_impedance":
        files = find_epcb2_files(args["target"])
        if not files:
            raise FileNotFoundError(f"No .epcb2 found at {args['target']}")
        doc = load_epcb2(files[0])
        return audit_board_impedance(
            doc,
            target_z0_ohm=float(args.get("target_z0_ohm", 50.0)),
            target_zdiff_ohm=float(args.get("target_zdiff_ohm", 100.0)),
            tolerance_pct=float(args.get("tolerance_pct", 10.0)),
            freq_ghz=float(args.get("freq_ghz", 1.6)),
            data_rate_mtps=float(args.get("data_rate_mtps", 1600.0)),
        )

    raise McpInvalidParamsError(f"Unknown tool: {name}")


def _jsonrpc_error(req_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}


def _negotiate_protocol_version(params: dict[str, Any]) -> str:
    requested = params.get("protocolVersion")
    if isinstance(requested, str) and requested in SUPPORTED_PROTOCOL_VERSIONS:
        return requested
    return DEFAULT_PROTOCOL_VERSION


def process_jsonrpc_message(raw_line: str) -> dict[str, Any] | None:
    """Process one newline-delimited JSON-RPC 2.0 request and return response dict (or None for notifications)."""
    line = raw_line.strip()
    if not line:
        return None

    try:
        msg = json.loads(line)
    except json.JSONDecodeError as exc:
        return _jsonrpc_error(None, -32700, f"Parse error: {exc.msg}")

    if not isinstance(msg, dict):
        return _jsonrpc_error(None, -32600, "Invalid Request: JSON-RPC message must be an object")

    has_id = "id" in msg
    req_id = msg.get("id")
    method = msg.get("method")

    if not isinstance(method, str) or not method:
        return _jsonrpc_error(req_id if has_id else None, -32600, "Invalid Request: missing string 'method'")

    # MCP notifications/* (and any JSON-RPC notification without 'id') must be silently ignored
    if method.startswith("notifications/"):
        return None
    if not has_id:
        return None

    params = msg.get("params")
    if params is None:
        params = {}
    elif not isinstance(params, dict):
        return _jsonrpc_error(req_id, -32602, "Invalid params: 'params' must be an object")

    if method == "initialize":
        result: dict[str, Any] = {
            "protocolVersion": _negotiate_protocol_version(params),
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "tracetune", "version": __version__},
        }
        return {"jsonrpc": "2.0", "id": req_id, "result": result}

    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}

    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS_SCHEMA}}

    if method == "tools/call":
        tool_name = params.get("name")
        tool_args = params.get("arguments")
        try:
            validated_args = _validate_tool_arguments(tool_name, tool_args)
        except McpInvalidParamsError as exc:
            return _jsonrpc_error(req_id, -32602, str(exc))

        try:
            payload = handle_tool_call(str(tool_name), validated_args)
            result = {
                "content": [
                    {
                        "type": "text",
                        "text": json.dumps(payload, ensure_ascii=False, indent=2),
                    }
                ],
                "isError": False,
            }
        except McpInvalidParamsError as exc:
            return _jsonrpc_error(req_id, -32602, str(exc))
        except Exception as exc:
            result = {
                "content": [
                    {
                        "type": "text",
                        "text": json.dumps(
                            {"error": str(exc), "error_type": type(exc).__name__},
                            ensure_ascii=False,
                            indent=2,
                        ),
                    }
                ],
                "isError": True,
            }
        return {"jsonrpc": "2.0", "id": req_id, "result": result}

    return _jsonrpc_error(req_id, -32601, f"Method not found: {method}")


def _reconfigure_utf8_stdio() -> None:
    """Ensure UTF-8 stdin/stdout on Windows so non-ASCII / CJK paths never crash stdio pipes."""
    for stream in (sys.stdin, sys.stdout):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def serve_stdio() -> None:
    """Serve MCP JSON-RPC 2.0 requests over stdin/stdout (newline-delimited JSON)."""
    _reconfigure_utf8_stdio()
    for raw_line in sys.stdin:
        response = process_jsonrpc_message(raw_line)
        if response is not None:
            sys.stdout.write(json.dumps(response, ensure_ascii=False) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    serve_stdio()
