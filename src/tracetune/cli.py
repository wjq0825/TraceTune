"""Command-line entry point for TraceTune."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from tracetune.analyzer import analyze_board
from tracetune.codec import find_epcb2_files, load_epcb2
from tracetune.constraints import run_all_constraint_checks
from tracetune.diff import compute_semantic_diff
from tracetune.lceda_bridge import LcedaBridge
from tracetune.live_workflow import verify_live_project
from tracetune.meander import MeanderConfig, tune_equal_length_group
from tracetune.reporter import (
    generate_html_dashboard,
    generate_markdown_report,
    write_markdown_report,
)
from tracetune.visualizer import render_epcb2_svg


def cmd_analyze(args: argparse.Namespace) -> int:
    files = find_epcb2_files(args.target)
    if not files:
        print(f"Error: no .epcb2 file found under {args.target}", file=sys.stderr)
        return 1

    target_file = files[0]
    doc = load_epcb2(target_file)
    report = analyze_board(doc)
    violations = run_all_constraint_checks(
        doc,
        report,
        max_group_skew_mil=args.max_group_skew,
        max_diff_skew_mil=args.max_diff_skew,
    )

    if args.json:
        payload = report.to_dict()
        payload["violations"] = [v.to_dict() for v in violations]
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    print(f"TraceTune Analysis: {target_file}")
    print(
        f"Total nets: {len(report.net_stats)} | Total trace segments: {report.total_segments} "
        f"| Violations: {len(violations)}"
    )
    if report.differential_pairs:
        print("\n[Differential Pairs]")
        for dp in report.differential_pairs:
            print(
                f"  - {dp.group_name}: skew={dp.skew_mil:.2f} mil ({dp.skew_ps:.2f} ps), "
                f"range=[{dp.min_length_mil:.2f}, {dp.max_length_mil:.2f}] mil"
            )
    if report.equal_length_groups:
        print("\n[Equal-Length Groups]")
        for grp in report.equal_length_groups:
            print(
                f"  - {grp.group_name} ({len(grp.members)} nets): skew={grp.skew_mil:.2f} mil "
                f"({grp.skew_ps:.2f} ps), max={grp.max_length_mil:.2f} mil"
            )
    if violations:
        print("\n[Constraint Violations]")
        for v in violations:
            print(f"  - [{v.severity}] {v.rule}: {v.message}")
    return 0


def cmd_tune(args: argparse.Namespace) -> int:
    files = find_epcb2_files(args.target)
    if not files:
        print(f"Error: no .epcb2 file found under {args.target}", file=sys.stderr)
        return 1

    target_file = files[0]
    doc = load_epcb2(target_file)
    cfg = MeanderConfig(
        target_group_skew_mil=args.max_group_skew,
        target_diff_skew_mil=args.max_diff_skew,
        min_clearance_mil=args.clearance,
        max_amplitude_mil=args.max_amplitude,
    )
    summary = tune_equal_length_group(doc, args.group, cfg=cfg)
    out_path = args.output or target_file
    doc.write(out_path)

    if args.json:
        payload = summary.to_dict()
        payload["output_file"] = str(out_path)
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    print(f"TraceTune Tuned Group '{summary.group_name}' -> {out_path}")
    print(
        f"Skew: {summary.before_skew_mil:.2f} mil -> {summary.after_skew_mil:.2f} mil "
        f"(target length {summary.target_length_mil:.2f} mil)"
    )
    for o in summary.outcomes:
        print(
            f"  - {o.net_name}: {o.before_length_mil:.2f} -> {o.after_length_mil:.2f} mil "
            f"(+{o.added_length_mil:.2f} mil, {o.status})"
        )
    return 0


def cmd_validate(args: argparse.Namespace) -> int:
    files = find_epcb2_files(args.target)
    if not files:
        print(f"Error: no .epcb2 file found under {args.target}", file=sys.stderr)
        return 1
    bridge = LcedaBridge(executable=args.lceda_bin)
    resp = bridge.format_validate(files[0], lenient=args.lenient)
    print(json.dumps({"ok": resp.ok, "value": resp.value, "error": resp.error}, ensure_ascii=False, indent=2))
    return 0 if resp.ok else 1


def cmd_render(args: argparse.Namespace) -> int:
    files = find_epcb2_files(args.target)
    if not files:
        print(f"Error: no .epcb2 file found under {args.target}", file=sys.stderr)
        return 1
    doc = load_epcb2(files[0])
    report = analyze_board(doc)
    violations = run_all_constraint_checks(doc, report)
    out = render_epcb2_svg(doc, args.output, violations=violations)
    print(f"Rendered SVG -> {out} ({len(violations)} violations highlighted)")
    return 0


def cmd_report(args: argparse.Namespace) -> int:
    files = find_epcb2_files(args.target)
    if not files:
        print(f"Error: no .epcb2 file found under {args.target}", file=sys.stderr)
        return 1
    doc = load_epcb2(files[0])
    before_rep = analyze_board(doc)
    before_v = run_all_constraint_checks(doc, before_rep)

    summary = None
    after_rep = None
    after_v = None
    if args.group:
        summary = tune_equal_length_group(doc, args.group)
        after_rep = analyze_board(doc)
        after_v = run_all_constraint_checks(doc, after_rep)

    if args.html and summary is not None and after_rep is not None and after_v is not None:
        import tempfile

        before_doc = load_epcb2(files[0])
        diff_rep = compute_semantic_diff(before_doc, doc)
        with tempfile.TemporaryDirectory() as td:
            b_svg = render_epcb2_svg(before_doc, Path(td) / "b.svg", violations=before_v).read_text(encoding="utf-8")
            a_svg = render_epcb2_svg(doc, Path(td) / "a.svg", violations=after_v).read_text(encoding="utf-8")
        html = generate_html_dashboard(
            board_name=files[0].name,
            before_svg=b_svg,
            after_svg=a_svg,
            tuning_summary=summary,
            before_violations=before_v,
            after_violations=after_v,
            non_line_identical=diff_rep.non_line_records_identical,
        )
        out = write_markdown_report(args.output, html)
        print(f"Generated HTML visual dashboard -> {out}")
        return 0

    md = generate_markdown_report(
        board_name=files[0].name,
        before_report=before_rep,
        before_violations=before_v,
        tuning_summary=summary,
        after_report=after_rep,
        after_violations=after_v,
    )
    out = write_markdown_report(args.output, md)
    print(f"Generated Markdown report -> {out}")
    return 0


def cmd_diff(args: argparse.Namespace) -> int:
    b_files = find_epcb2_files(args.before)
    a_files = find_epcb2_files(args.after)
    if not b_files or not a_files:
        print("Error: could not locate .epcb2 file(s) for diff", file=sys.stderr)
        return 1
    rep = compute_semantic_diff(load_epcb2(b_files[0]), load_epcb2(a_files[0]))
    if args.json:
        print(json.dumps(rep.to_dict(), ensure_ascii=False, indent=2))
        return 0
    print(f"Semantic PCB Diff: {b_files[0].name} -> {a_files[0].name}")
    print(
        f"Modified nets: {len(rep.modified_nets)} | Untouched nets: {len(rep.untouched_nets)} "
        f"| Non-LINE lossless: {rep.non_line_records_identical}"
    )
    for m in rep.modified_nets:
        print(
            f"  - {m.net_name}: {m.before_length_mil:.2f} -> {m.after_length_mil:.2f} mil "
            f"({m.delta_length_mil:+.2f} mil, segs {m.before_segments}->{m.after_segments})"
        )
    return 0


def cmd_verify_live(args: argparse.Namespace) -> int:
    res = verify_live_project(
        args.target,
        lceda_bin=args.lceda_bin,
        run_native_drc=args.native_drc,
        screenshot_out=args.screenshot,
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res.get("all_format_valid") else 1


def cmd_serve_mcp(_args: argparse.Namespace) -> int:
    from tracetune.mcp_server import serve_stdio

    serve_stdio()
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="tracetune",
        description="High-speed PCB constraint analyzer & length-matching optimizer for JLCEDA Pro",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_analyze = sub.add_parser("analyze", help="Analyze net lengths, skew, and SI/geometry constraints")
    p_analyze.add_argument("target", type=Path, help="Path to .epcb2 file or .eprj3 project directory")
    p_analyze.add_argument("--max-group-skew", type=float, default=5.0, help="Equal-length group skew limit (mil)")
    p_analyze.add_argument("--max-diff-skew", type=float, default=2.0, help="Differential pair skew limit (mil)")
    p_analyze.add_argument("--json", action="store_true", help="Output machine-readable JSON")
    p_analyze.set_defaults(func=cmd_analyze)

    p_tune = sub.add_parser("tune", help="Auto-generate obstacle-avoiding 45-degree meanders for a group")
    p_tune.add_argument("target", type=Path, help="Path to .epcb2 file or .eprj3 project directory")
    p_tune.add_argument("--group", required=True, help="Equal-length group or differential pair name")
    p_tune.add_argument("-o", "--output", type=Path, default=None, help="Output .epcb2 path (defaults to in-place)")
    p_tune.add_argument("--max-group-skew", type=float, default=5.0)
    p_tune.add_argument("--max-diff-skew", type=float, default=2.0)
    p_tune.add_argument("--clearance", type=float, default=6.0, help="Minimum edge-to-edge clearance (mil)")
    p_tune.add_argument("--max-amplitude", type=float, default=80.0, help="Maximum meander amplitude (mil)")
    p_tune.add_argument("--json", action="store_true", help="Output machine-readable JSON")
    p_tune.set_defaults(func=cmd_tune)

    p_val = sub.add_parser("validate", help="Validate .epcb2 via official lceda-pro CLI")
    p_val.add_argument("target", type=Path, help="Path to .epcb2 file or .eprj3 project directory")
    p_val.add_argument("--lceda-bin", type=Path, default=None, help="Explicit path to lceda-pro.exe")
    p_val.add_argument("--lenient", action="store_true")
    p_val.set_defaults(func=cmd_validate)

    p_ren = sub.add_parser("render", help="Render .epcb2 layout and violations to SVG")
    p_ren.add_argument("target", type=Path, help="Path to .epcb2 file or .eprj3 project directory")
    p_ren.add_argument("-o", "--output", type=Path, required=True, help="Output SVG file path")
    p_ren.set_defaults(func=cmd_render)

    p_rep = sub.add_parser("report", help="Generate Markdown or HTML engineering analysis & tuning report")
    p_rep.add_argument("target", type=Path, help="Path to .epcb2 file or .eprj3 project directory")
    p_rep.add_argument("--group", default=None, help="Optional group to simulate/tune in the report")
    p_rep.add_argument("--html", action="store_true", help="Write interactive side-by-side HTML dashboard")
    p_rep.add_argument("-o", "--output", type=Path, required=True, help="Output report file path")
    p_rep.set_defaults(func=cmd_report)

    p_diff = sub.add_parser("diff", help="Compute semantic net/length/lossless diff between two .epcb2 files")
    p_diff.add_argument("before", type=Path, help="Before .epcb2 file or .eprj3 directory")
    p_diff.add_argument("after", type=Path, help="After .epcb2 file or .eprj3 directory")
    p_diff.add_argument("--json", action="store_true", help="Output machine-readable JSON")
    p_diff.set_defaults(func=cmd_diff)

    p_live = sub.add_parser("verify-live", help="Run official lceda-pro format validate and optional headless DRC")
    p_live.add_argument("target", type=Path, help="Path to .epcb2 file or .eprj3 project directory")
    p_live.add_argument("--lceda-bin", type=Path, default=None, help="Explicit path to lceda-pro.exe")
    p_live.add_argument("--native-drc", action="store_true", help="Open headless session and run eda.pcb_Drc")
    p_live.add_argument("--screenshot", type=Path, default=None, help="Optional rendered PCB screenshot path")
    p_live.set_defaults(func=cmd_verify_live)

    p_mcp = sub.add_parser("serve-mcp", help="Run TraceTune MCP JSON-RPC 2.0 server over stdio")
    p_mcp.set_defaults(func=cmd_serve_mcp)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
