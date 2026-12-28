"""Multi-vendor LLM compatibility verification harness for TraceTune.

Runs the exact same TraceTune version and benchmark case (Case 1: DDR_BYTE0)
across all configured model vendors, validates the returned tuning policy,
executes deterministic 45-degree meander tuning + lceda-pro format validate,
and writes a reproducible compatibility matrix report.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from tracetune.analyzer import analyze_board
from tracetune.codec import load_epcb2
from tracetune.constraints import run_all_constraint_checks
from tracetune.lceda_bridge import LcedaBridge, discover_lceda_executable
from tracetune.llm_advisor import (
    BUILTIN_PROVIDERS,
    request_tuning_policy,
    validate_tuning_policy,
)
from tracetune.meander import MeanderConfig, tune_equal_length_group


def run_for_provider(key: str, board_path: Path) -> dict:
    cfg = BUILTIN_PROVIDERS[key]
    doc = load_epcb2(board_path)
    report = analyze_board(doc)
    violations = run_all_constraint_checks(doc, report)
    payload = report.to_dict()
    payload["violations"] = [v.to_dict() for v in violations]
    valid_groups = {g.group_name for g in report.equal_length_groups} | {
        d.group_name for d in report.differential_pairs
    }

    if not os.environ.get(cfg.api_key_env) and cfg.vendor != "Ollama Local":
        return {
            "provider_key": key,
            "vendor": cfg.vendor,
            "model": cfg.model,
            "status": "SKIPPED_NO_API_KEY",
            "api_key_env": cfg.api_key_env,
        }

    try:
        resp = request_tuning_policy(cfg, payload)
        policy = resp["policy"]
        ok, msg = validate_tuning_policy(policy, valid_groups)
        if not ok:
            return {
                "provider_key": key,
                "vendor": cfg.vendor,
                "model": cfg.model,
                "status": "FAILED_SCHEMA",
                "error": msg,
                "latency_ms": resp["latency_ms"],
            }

        mcfg = MeanderConfig(
            target_group_skew_mil=float(policy["max_group_skew_mil"]),
            target_diff_skew_mil=float(policy["max_diff_skew_mil"]),
            min_clearance_mil=float(policy["clearance_mil"]),
        )
        summary = tune_equal_length_group(doc, policy["target_group"], cfg=mcfg)
        fmt_ok = None
        if discover_lceda_executable() is not None:
            with tempfile.TemporaryDirectory() as td:
                out_epcb = Path(td) / "tuned.epcb2"
                doc.write(out_epcb)
                v = LcedaBridge().format_validate(out_epcb)
                fmt_ok = bool(v.ok and isinstance(v.value, dict) and v.value.get("ok"))

        passed = summary.after_skew_mil <= mcfg.target_group_skew_mil and (fmt_ok is not False)
        return {
            "provider_key": key,
            "vendor": cfg.vendor,
            "model": cfg.model,
            "status": "PASS" if passed else "FAIL_METRIC",
            "latency_ms": resp["latency_ms"],
            "target_group": policy["target_group"],
            "before_skew_mil": round(summary.before_skew_mil, 3),
            "after_skew_mil": round(summary.after_skew_mil, 3),
            "format_validate_ok": fmt_ok,
        }
    except Exception as exc:
        return {
            "provider_key": key,
            "vendor": cfg.vendor,
            "model": cfg.model,
            "status": "ERROR",
            "error": str(exc),
        }


def main() -> int:
    parser = argparse.ArgumentParser(description="Run TraceTune multi-vendor LLM compatibility matrix")
    parser.add_argument(
        "--providers",
        nargs="*",
        default=list(BUILTIN_PROVIDERS.keys()),
        help="Provider keys to test (default: all built-in providers)",
    )
    parser.add_argument(
        "--board",
        type=Path,
        default=ROOT / "examples" / "case1_ddr_byte_lane" / "ddr_byte0.epcb2",
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=ROOT / "outputs" / "model_compat_results.json",
    )
    args = parser.parse_args()

    results = []
    for key in args.providers:
        if key not in BUILTIN_PROVIDERS:
            print(f"Unknown provider '{key}', skipping", file=sys.stderr)
            continue
        res = run_for_provider(key, args.board)
        results.append(res)
        print(f"[{res['status']:18s}] {res['vendor']:18s} ({res['model']})")

    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
    passed = sum(1 for r in results if r["status"] == "PASS")
    print(f"\nVerified {passed}/{len(results)} vendors PASS. Saved -> {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
