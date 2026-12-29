"""Command-line entry point for TraceTune."""

from __future__ import annotations

import argparse
import inspect
import json
import sys
from dataclasses import replace
from pathlib import Path

from tracetune.analyzer import analyze_board
from tracetune.ci_gate import main as ci_gate_main
from tracetune.codec import find_epcb2_files, load_epcb2
from tracetune.constraints import run_all_constraint_checks
from tracetune.diff import compute_semantic_diff
from tracetune.impedance import audit_board_impedance
from tracetune.lceda_bridge import LcedaBridge
from tracetune.live_workflow import verify_live_project
from tracetune.llm_advisor import (
    BUILTIN_PROVIDERS,
    build_advisor_prompt,
    request_tuning_policy,
    validate_tuning_policy,
)
import tracetune.meander as meander_mod
from tracetune.meander import MeanderConfig, tune_equal_length_group
from tracetune.reporter import (
    generate_html_dashboard,
    generate_markdown_report,
    write_markdown_report,
)
from tracetune.visualizer import render_epcb2_svg


def _run_constraints_compat(
    doc,
    report,
    *,
    max_group_skew_mil: float = 5.0,
    max_diff_skew_mil: float = 2.0,
    mode: str = "auto",
):
    """Call run_all_constraint_checks, forwarding `mode` when supported."""
    kwargs: dict[str, object] = {
        "max_group_skew_mil": max_group_skew_mil,
        "max_diff_skew_mil": max_diff_skew_mil,
    }
    if "mode" in inspect.signature(run_all_constraint_checks).parameters:
        kwargs["mode"] = mode
    return run_all_constraint_checks(doc, report, **kwargs)


def cmd_analyze(args: argparse.Namespace) -> int:
    files = find_epcb2_files(args.target)
    if not files:
        print(f"Error: no .epcb2 file found under {args.target}", file=sys.stderr)
        return 1

    target_file = files[0]
    doc = load_epcb2(target_file)
    report = analyze_board(doc)
    violations = _run_constraints_compat(
        doc,
        report,
        max_group_skew_mil=args.max_group_skew,
        max_diff_skew_mil=args.max_diff_skew,
        mode=args.mode,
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
        mode=args.mode,
        target_group_skew_mil=args.max_group_skew,
        target_diff_skew_mil=args.max_diff_skew,
        min_clearance_mil=args.clearance,
        max_amplitude_mil=args.max_amplitude,
    )

    if args.all:
        tune_all_fn = getattr(meander_mod, "tune_all_groups", None)
        if callable(tune_all_fn):
            raw_res = tune_all_fn(doc, cfg)
            if isinstance(raw_res, list):
                summaries = raw_res
            elif isinstance(raw_res, dict) and isinstance(raw_res.get("groups"), list):
                summaries = raw_res["groups"]
            else:
                summaries = [raw_res]
        else:
            # Tune equal-length groups first (coupled diff pairs stay synchronized inside their group),
            # then tune only standalone differential pairs not covered by any equal-length group.
            rep = analyze_board(doc)
            covered_nets: set[str] = set()
            summaries = []
            for grp in rep.equal_length_groups:
                summaries.append(tune_equal_length_group(doc, grp.group_name, cfg=cfg))
                covered_nets.update(m.net_name for m in grp.members)
            for dp in rep.differential_pairs:
                dp_nets = {m.net_name for m in dp.members}
                if not dp_nets.issubset(covered_nets):
                    summaries.append(tune_equal_length_group(doc, dp.group_name, cfg=cfg))

        out_path = args.output or target_file
        doc.write(out_path)
        if args.json:
            print(
                json.dumps(
                    {
                        "output_file": str(out_path),
                        "groups": [s.to_dict() if hasattr(s, "to_dict") else s for s in summaries],
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return 0
        print(f"TraceTune Batch-Tuned {len(summaries)} group(s) -> {out_path}")
        for s in summaries:
            if hasattr(s, "group_name"):
                print(
                    f"  - {s.group_name} ({s.mode}): skew {s.before_skew_mil:.2f} -> {s.after_skew_mil:.2f} mil "
                    f"({s.before_skew_ps:.2f} -> {s.after_skew_ps:.2f} ps)"
                )
            elif isinstance(s, dict):
                print(
                    f"  - {s.get('group_name')} ({s.get('mode', cfg.mode)}): "
                    f"skew {s.get('before_skew_mil', 0.0):.2f} -> {s.get('after_skew_mil', 0.0):.2f} mil"
                )
        return 0

    if not args.group:
        print("Error: specify either --group <name> or --all", file=sys.stderr)
        return 1

    summary = tune_equal_length_group(doc, args.group, cfg=cfg)
    out_path = args.output or target_file
    doc.write(out_path)

    if args.json:
        payload = summary.to_dict()
        payload["output_file"] = str(out_path)
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    print(f"TraceTune Tuned Group '{summary.group_name}' ({summary.mode}) -> {out_path}")
    print(
        f"Skew: {summary.before_skew_mil:.2f} -> {summary.after_skew_mil:.2f} mil "
        f"| Delay Skew: {summary.before_skew_ps:.2f} -> {summary.after_skew_ps:.2f} ps"
    )
    for o in summary.outcomes:
        print(
            f"  - {o.net_name}: {o.before_length_mil:.2f} -> {o.after_length_mil:.2f} mil "
            f"(+{o.added_length_mil:.2f} mil, {o.status})"
        )
    return 0


def cmd_impedance(args: argparse.Namespace) -> int:
    files = find_epcb2_files(args.target)
    if not files:
        print(f"Error: no .epcb2 file found under {args.target}", file=sys.stderr)
        return 1
    doc = load_epcb2(files[0])
    res = audit_board_impedance(
        doc,
        target_z0_ohm=args.target_z0,
        target_zdiff_ohm=args.target_zdiff,
        tolerance_pct=args.tolerance,
        freq_ghz=args.freq_ghz,
        data_rate_mtps=args.data_rate,
    )
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    print(f"TraceTune Stackup Impedance & Timing Audit: {files[0]}")
    print(
        f"Target Z0: {res['target_z0_ohm']:.1f} ohm (±{res['tolerance_pct']:.0f}%) | "
        f"Out-of-spec nets: {res['out_of_spec_count']}"
    )
    for item in res["impedances"]:
        flag = "OK" if item["within_spec"] else "WARN"
        print(
            f"  [{flag:4s}] {item['net_name']:16s} L{item['layer_id']:<2d} ({item['topology']:10s}) "
            f"W={item['width_mil']:.2f} mil -> Z0={item['z0_ohm']:.2f} ohm ({item['deviation_pct']:+.1f}%), "
            f"vp={item['velocity_mil_per_ps']:.2f} mil/ps, loss={item['loss_db_per_inch']:.3f} dB/in"
        )
    if res.get("diff_impedances"):
        print("\n[Differential Pair Impedance]")
        for item in res["diff_impedances"]:
            flag = "OK" if item.get("within_spec", True) else "WARN"
            print(
                f"  [{flag:4s}] {item.get('diff_pair', item.get('group_name', '?')):16s} "
                f"Zdiff={item.get('zdiff_ohm', 0.0):.2f} ohm"
            )
    if res["timing_budgets"]:
        print("\n[DDR / High-Speed Timing Budget]")
        for tb in res["timing_budgets"]:
            st = "PASS" if tb["timing_pass"] else "FAIL"
            print(
                f"  [{st}] {tb['group_name']}: skew={tb['skew_ps']:.2f} ps / UI={tb['ui_ps']:.1f} ps "
                f"({tb['skew_pct_of_ui']:.2f}% UI @ {tb['data_rate_mtps']:.0f} MT/s)"
            )
    return 0


def cmd_validate(args: argparse.Namespace) -> int:
    files = find_epcb2_files(args.target)
    if not files:
        print(f"Error: no .epcb2 file found under {args.target}", file=sys.stderr)
        return 1
    bridge = LcedaBridge(executable=args.lceda_bin)
    resp = bridge.format_validate(files[0], lenient=args.lenient)
    is_valid = bool(resp.ok and isinstance(resp.value, dict) and resp.value.get("ok") is True)
    print(
        json.dumps(
            {"ok": is_valid, "cli_ok": resp.ok, "value": resp.value, "error": resp.error},
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0 if is_valid else 1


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
    before_v = _run_constraints_compat(doc, before_rep, mode=args.mode)

    summary = None
    after_rep = None
    after_v = None
    if args.group:
        summary = tune_equal_length_group(doc, args.group, cfg=MeanderConfig(mode=args.mode))
        after_rep = analyze_board(doc)
        after_v = _run_constraints_compat(doc, after_rep, mode=args.mode)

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
        lenient=args.lenient,
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))
    ok = bool(res.get("all_format_valid"))
    if args.native_drc:
        drc = res.get("native_drc") or {}
        drc_val = drc.get("value") if isinstance(drc.get("value"), dict) else {}
        drc_inner = drc_val.get("result") if isinstance(drc_val.get("result"), dict) else drc_val
        ok = ok and bool(drc.get("ok")) and bool(drc_inner.get("ok", True)) and (drc_inner.get("passed") is not False)
    if args.screenshot is not None:
        shot = res.get("screenshot") or {}
        ok = ok and bool(shot.get("ok"))
    return 0 if ok else 1


def cmd_advise(args: argparse.Namespace) -> int:
    if args.list_providers:
        entries = [
            {
                "key": key,
                "vendor": cfg.vendor,
                "protocol": cfg.protocol,
                "model": cfg.model,
                "base_url": cfg.base_url,
                "api_key_env": cfg.api_key_env,
            }
            for key, cfg in BUILTIN_PROVIDERS.items()
        ]
        if args.json:
            print(json.dumps(entries, ensure_ascii=False, indent=2))
            return 0
        print("TraceTune Built-in LLM Advisor Providers:")
        for e in entries:
            print(
                f"  - {e['key']:12s} | {e['vendor']:18s} | {e['model']:26s} | "
                f"{e['protocol']:17s} | env={e['api_key_env']}"
            )
        return 0

    if args.target is None:
        print("Error: target .epcb2/.eprj3 path is required (or pass --list-providers)", file=sys.stderr)
        return 2

    if args.provider not in BUILTIN_PROVIDERS:
        print(
            f"Error: unknown provider '{args.provider}'. Choose from: {', '.join(sorted(BUILTIN_PROVIDERS))}",
            file=sys.stderr,
        )
        return 2

    files = find_epcb2_files(args.target)
    if not files:
        print(f"Error: no .epcb2 file found under {args.target}", file=sys.stderr)
        return 1

    provider = BUILTIN_PROVIDERS[args.provider]
    if args.model:
        provider = replace(provider, model=args.model)
    if args.base_url:
        provider = replace(provider, base_url=args.base_url)

    doc = load_epcb2(files[0])
    report = analyze_board(doc)
    violations = run_all_constraint_checks(doc, report)
    analysis_payload = report.to_dict()
    analysis_payload["violations"] = [v.to_dict() for v in violations]
    valid_groups = {g.group_name for g in report.equal_length_groups} | {
        d.group_name for d in report.differential_pairs
    }

    if args.dry_run:
        dry_payload = {
            "dry_run": True,
            "file": str(files[0]),
            "provider": {
                "key": args.provider,
                "vendor": provider.vendor,
                "protocol": provider.protocol,
                "model": provider.model,
                "base_url": provider.base_url,
                "api_key_env": provider.api_key_env,
            },
            "valid_groups": sorted(valid_groups),
            "prompt": build_advisor_prompt(analysis_payload),
        }
        if args.json:
            print(json.dumps(dry_payload, ensure_ascii=False, indent=2))
        else:
            print(f"TraceTune LLM Advisor Dry-Run [{provider.vendor} / {provider.model}]")
            print(f"Board: {files[0]} | Valid groups: {', '.join(sorted(valid_groups)) or '(none)'}")
            print("\n" + dry_payload["prompt"])
        return 0

    try:
        resp = request_tuning_policy(
            provider,
            analysis_payload,
            api_key=args.api_key,
            timeout_s=args.timeout,
        )
    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    policy = resp["policy"]
    valid, msg = validate_tuning_policy(policy, valid_groups)
    resp["policy_valid"] = valid
    resp["validation_message"] = msg

    if args.apply:
        if not valid:
            print(f"Error: refusing to apply invalid LLM policy: {msg}", file=sys.stderr)
            return 1
        mcfg = MeanderConfig(
            mode=args.mode,
            target_group_skew_mil=float(policy["max_group_skew_mil"]),
            target_diff_skew_mil=float(policy["max_diff_skew_mil"]),
            min_clearance_mil=float(policy["clearance_mil"]),
        )
        summary = tune_equal_length_group(doc, str(policy["target_group"]), cfg=mcfg)
        out_path = args.output or files[0]
        doc.write(out_path)
        resp["applied"] = True
        resp["output_file"] = str(out_path)
        resp["tuning_summary"] = summary.to_dict()

    if args.json:
        print(json.dumps(resp, ensure_ascii=False, indent=2))
        return 0 if valid else 1

    print(
        f"TraceTune LLM Advisor [{resp['vendor']} / {resp['model']}] "
        f"({resp['latency_ms']:.1f} ms) | valid={valid} ({msg})"
    )
    print(json.dumps(policy, ensure_ascii=False, indent=2))
    if resp.get("applied"):
        ts = resp["tuning_summary"]
        print(
            f"Applied policy -> {resp['output_file']}: skew "
            f"{ts['before_skew_mil']:.2f} -> {ts['after_skew_mil']:.2f} mil "
            f"({ts['before_skew_ps']:.2f} -> {ts['after_skew_ps']:.2f} ps)"
        )
    return 0 if valid else 1


def cmd_ci_gate(args: argparse.Namespace) -> int:
    return int(ci_gate_main(list(args.ci_args)))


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
    p_analyze.add_argument(
        "--mode",
        choices=["auto", "length", "delay"],
        default="auto",
        help="Skew evaluation mode: auto (multilayer ToF/length), length (mil), or delay (ps)",
    )
    p_analyze.add_argument("--json", action="store_true", help="Output machine-readable JSON")
    p_analyze.set_defaults(func=cmd_analyze)

    p_tune = sub.add_parser("tune", help="Auto-generate obstacle-avoiding 45-degree meanders for a group")
    p_tune.add_argument("target", type=Path, help="Path to .epcb2 file or .eprj3 project directory")
    p_tune.add_argument("--group", default=None, help="Equal-length group or differential pair name")
    p_tune.add_argument("--all", action="store_true", help="Automatically tune all differential pairs and equal-length groups")
    p_tune.add_argument("--mode", choices=["length", "delay"], default="length", help="Match by physical length (mil) or stackup ToF delay (ps)")
    p_tune.add_argument("-o", "--output", type=Path, default=None, help="Output .epcb2 path (defaults to in-place)")
    p_tune.add_argument("--max-group-skew", type=float, default=5.0)
    p_tune.add_argument("--max-diff-skew", type=float, default=2.0)
    p_tune.add_argument("--clearance", type=float, default=6.0, help="Minimum edge-to-edge clearance (mil)")
    p_tune.add_argument("--max-amplitude", type=float, default=80.0, help="Maximum meander amplitude (mil)")
    p_tune.add_argument("--json", action="store_true", help="Output machine-readable JSON")
    p_tune.set_defaults(func=cmd_tune)

    p_imp = sub.add_parser("impedance", help="Audit IPC-2141 stackup impedance Z0, insertion loss, and DDR timing margin")
    p_imp.add_argument("target", type=Path, help="Path to .epcb2 file or .eprj3 project directory")
    p_imp.add_argument("--target-z0", type=float, default=50.0, help="Target single-ended impedance (ohms)")
    p_imp.add_argument("--target-zdiff", type=float, default=100.0, help="Target differential impedance (ohms)")
    p_imp.add_argument("--tolerance", type=float, default=10.0, help="Allowed impedance deviation (%%)")
    p_imp.add_argument("--freq-ghz", type=float, default=1.6, help="Evaluation frequency for dielectric loss (GHz)")
    p_imp.add_argument("--data-rate", type=float, default=1600.0, help="Bus data rate for UI timing budget (MT/s)")
    p_imp.add_argument("--json", action="store_true", help="Output machine-readable JSON")
    p_imp.set_defaults(func=cmd_impedance)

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
    p_rep.add_argument("--mode", choices=["length", "delay"], default="length", help="Tuning mode when --group is provided")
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
    p_live.add_argument("--lenient", action="store_true", help="Use --lenient for format validate (recommended for JLCEDA Pro GUI-saved files)")
    p_live.set_defaults(func=cmd_verify_live)

    p_adv = sub.add_parser("advise", help="Query a multi-vendor LLM SI advisor for a validated tuning policy")
    p_adv.add_argument("target", nargs="?", type=Path, default=None, help="Path to .epcb2 file or .eprj3 project directory")
    p_adv.add_argument("--provider", default="deepseek", help="Built-in LLM vendor key (use --list-providers to inspect)")
    p_adv.add_argument("--model", default=None, help="Optional model ID override")
    p_adv.add_argument("--base-url", default=None, help="Optional API base URL override")
    p_adv.add_argument("--api-key", default=None, help="Optional explicit API key (defaults to vendor env var)")
    p_adv.add_argument("--timeout", type=int, default=45, help="HTTP request timeout in seconds")
    p_adv.add_argument("--list-providers", action="store_true", help="List built-in model providers and exit")
    p_adv.add_argument("--dry-run", action="store_true", help="Build and display the advisor prompt without making network calls")
    p_adv.add_argument("--apply", action="store_true", help="Apply validated tuning policy immediately")
    p_adv.add_argument("--mode", choices=["length", "delay"], default="length", help="Tuning mode when --apply is set")
    p_adv.add_argument("-o", "--output", type=Path, default=None, help="Output .epcb2 path when --apply is set")
    p_adv.add_argument("--json", action="store_true", help="Output machine-readable JSON")
    p_adv.set_defaults(func=cmd_advise)

    p_ci = sub.add_parser(
        "ci-gate",
        help="Run hardware-CI quality gate with SARIF 2.1.0 & GitHub PR Summary output",
        add_help=False,
    )
    p_ci.add_argument("ci_args", nargs=argparse.REMAINDER)
    p_ci.set_defaults(func=cmd_ci_gate)

    p_mcp = sub.add_parser("serve-mcp", help="Run TraceTune MCP JSON-RPC 2.0 server over stdio")
    p_mcp.set_defaults(func=cmd_serve_mcp)

    return parser


def main(argv: list[str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    if raw_argv and raw_argv[0] == "ci-gate":
        return int(ci_gate_main(raw_argv[1:]))
    parser = build_parser()
    args = parser.parse_args(raw_argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
