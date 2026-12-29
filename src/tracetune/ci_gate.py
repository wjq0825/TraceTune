"""Hardware-CI quality gate for TraceTune with SARIF 2.1.0 & GitHub PR Summary output.

Runs a complete deterministic hardware sign-off pipeline over one or more `.epcb2`
files or `.eprj3` project directories:
1. Net length / ToF / equal-length group & differential pair skew analysis
2. High-speed SI & geometry constraint checks (skew, 3W crosstalk, sharp corners,
   split-plane crossings, diff-pair coupling, T-branch/fly-by stubs)
3. IPC-2141 stackup characteristic impedance (Z0), dielectric loss, and UI timing budget
4. Optional official `lceda-pro format validate` schema compliance verification

Outputs:
- SARIF 2.1.0 JSON for native GitHub Code Scanning & PR line annotations
- GitHub PR Summary Markdown (pass/fail badge, skew/timing table, impedance & top violations)
- Strict non-zero exit code (1) when configured hardware gates fail
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from tracetune import __version__
from tracetune.analyzer import BoardAnalysisReport, analyze_board
from tracetune.codec import find_epcb2_files, load_epcb2, parse_record_line
from tracetune.constraints import ConstraintViolation, run_all_constraint_checks
from tracetune.geometry import point_to_segment_distance
from tracetune.impedance import audit_board_impedance
from tracetune.lceda_bridge import LcedaBridge, discover_lceda_executable

SARIF_SCHEMA_URI = "https://json.schemastore.org/sarif-2.1.0.json"
TRACETUNE_INFO_URI = "https://github.com/wjq0825/TraceTune"


@dataclass(frozen=True)
class _SarifRuleMeta:
    rule_id: str
    name: str
    short_description: str
    full_description: str
    default_level: str  # "error" | "warning" | "note"
    tags: tuple[str, ...]
    precision: str = "high"

    def to_reporting_descriptor(self) -> dict[str, Any]:
        return {
            "id": self.rule_id,
            "name": self.name,
            "shortDescription": {"text": self.short_description},
            "fullDescription": {"text": self.full_description},
            "defaultConfiguration": {"level": self.default_level},
            "properties": {
                "tags": list(self.tags),
                "precision": self.precision,
            },
        }


SARIF_RULE_CATALOG: dict[str, _SarifRuleMeta] = {
    "EXCESS_SKEW": _SarifRuleMeta(
        rule_id="EXCESS_SKEW",
        name="ExcessEqualLengthGroupSkew",
        short_description="Equal-length group skew exceeds configured limit",
        full_description=(
            "Total trace + pad length spread within an equal-length bus group exceeds "
            "the configured skew tolerance, risking setup/hold timing violations."
        ),
        default_level="error",
        tags=("pcb", "signal-integrity", "timing", "length-matching"),
        precision="very-high",
    ),
    "DIFF_PAIR_SKEW": _SarifRuleMeta(
        rule_id="DIFF_PAIR_SKEW",
        name="DifferentialPairIntraSkew",
        short_description="Differential pair intra-pair skew exceeds limit",
        full_description=(
            "Length mismatch between P and N members of a differential pair exceeds "
            "the configured intra-pair skew limit, degrading common-mode rejection and eye margin."
        ),
        default_level="error",
        tags=("pcb", "signal-integrity", "differential-pair", "timing"),
        precision="very-high",
    ),
    "SPLIT_PLANE_CROSSING": _SarifRuleMeta(
        rule_id="SPLIT_PLANE_CROSSING",
        name="SplitReferencePlaneCrossing",
        short_description="High-speed signal trace crosses reference plane split or void",
        full_description=(
            "A signal trace routes over a discontinuity or cutout in its adjacent reference "
            "ground/power plane, disrupting the return current path and causing EMI/impedance spikes."
        ),
        default_level="error",
        tags=("pcb", "signal-integrity", "emc", "return-path"),
        precision="high",
    ),
    "SHARP_CORNER": _SarifRuleMeta(
        rule_id="SHARP_CORNER",
        name="SharpTraceCorner",
        short_description="90-degree or acute trace corner detected",
        full_description=(
            "Same-net trace junction forms an angle sharper than recommended high-speed "
            "45-degree mitered routing practice (acid-trap risk and parasitic capacitance)."
        ),
        default_level="warning",
        tags=("pcb", "signal-integrity", "dfm", "geometry"),
        precision="very-high",
    ),
    "3W_CROSSTALK": _SarifRuleMeta(
        rule_id="3W_CROSSTALK",
        name="ThreeWCrosstalkSpacing",
        short_description="Parallel traces violate 3W center-to-center crosstalk spacing",
        full_description=(
            "Adjacent different-net traces run in parallel closer than 3x trace width "
            "center-to-center, elevating near-end and far-end crosstalk."
        ),
        default_level="warning",
        tags=("pcb", "signal-integrity", "crosstalk"),
        precision="high",
    ),
    "DIFF_PAIR_UNCOUPLED": _SarifRuleMeta(
        rule_id="DIFF_PAIR_UNCOUPLED",
        name="DifferentialPairUncoupled",
        short_description="Differential pair coupled-length ratio below threshold",
        full_description=(
            "P and N traces of a differential pair spend too much length outside the coupled "
            "spacing corridor, impairing differential impedance uniformity."
        ),
        default_level="warning",
        tags=("pcb", "signal-integrity", "differential-pair"),
        precision="high",
    ),
    "STUB_LENGTH_EXCEEDED": _SarifRuleMeta(
        rule_id="STUB_LENGTH_EXCEEDED",
        name="StubLengthExceeded",
        short_description="T-branch or fly-by stub length exceeds reflection limit",
        full_description=(
            "An unterminated trace stub exceeds the high-speed reflection threshold and may "
            "cause signal ringing and eye closure."
        ),
        default_level="warning",
        tags=("pcb", "signal-integrity", "topology", "reflections"),
        precision="high",
    ),
    "IMPEDANCE_OUT_OF_SPEC": _SarifRuleMeta(
        rule_id="IMPEDANCE_OUT_OF_SPEC",
        name="CharacteristicImpedanceOutOfSpec",
        short_description="IPC-2141 characteristic impedance Z0 or Zdiff exceeds tolerance",
        full_description=(
            "Computed microstrip/stripline single-ended Z0 or edge-coupled differential Zdiff "
            "from stackup LAYER_PHYS geometry deviates beyond the allowed percentage tolerance."
        ),
        default_level="error",
        tags=("pcb", "signal-integrity", "impedance", "stackup"),
        precision="high",
    ),
    "TIMING_BUDGET_EXCEEDED": _SarifRuleMeta(
        rule_id="TIMING_BUDGET_EXCEEDED",
        name="HighSpeedTimingBudgetExceeded",
        short_description="Equal-length group flight-time skew exceeds UI timing margin",
        full_description=(
            "Stackup-calibrated time-of-flight skew exceeds the 5% Unit Interval (UI) "
            "routing skew budget at the configured bus data rate."
        ),
        default_level="error",
        tags=("pcb", "signal-integrity", "timing", "ddr"),
        precision="very-high",
    ),
    "LCEDA_FORMAT_INVALID": _SarifRuleMeta(
        rule_id="LCEDA_FORMAT_INVALID",
        name="LcedaFormatValidationError",
        short_description="Official JLCEDA Pro format validation failed",
        full_description=(
            "The .epcb2 file failed official `lceda-pro format validate` schema/structure checks "
            "or required validation could not run."
        ),
        default_level="error",
        tags=("pcb", "lceda-pro", "schema", "hardware-ci"),
        precision="very-high",
    ),
    "LCEDA_FORMAT_WARNING": _SarifRuleMeta(
        rule_id="LCEDA_FORMAT_WARNING",
        name="LcedaFormatValidationWarning",
        short_description="Official JLCEDA Pro format validation warning",
        full_description=(
            "The .epcb2 file produced a warning during official `lceda-pro format validate`."
        ),
        default_level="warning",
        tags=("pcb", "lceda-pro", "schema", "hardware-ci"),
        precision="high",
    ),
}


@dataclass
class GateConfig:
    """Configurable thresholds and switches for the TraceTune hardware-CI gate."""

    max_group_skew_mil: float = 5.0
    max_diff_skew_mil: float = 2.0
    target_z0_ohm: float = 50.0
    target_zdiff_ohm: float = 100.0
    impedance_tolerance_pct: float = 10.0
    freq_ghz: float = 1.6
    data_rate_mtps: float = 1600.0
    max_errors: int = 0
    max_warnings: int | None = None
    max_impedance_out_of_spec: int | None = 0
    require_timing_pass: bool = True
    validate_format: str = "auto"  # "auto" | "require" | "off"
    lceda_bin: str | Path | None = None
    lenient_format: bool = False
    repo_root: Path | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "max_group_skew_mil": self.max_group_skew_mil,
            "max_diff_skew_mil": self.max_diff_skew_mil,
            "target_z0_ohm": self.target_z0_ohm,
            "target_zdiff_ohm": self.target_zdiff_ohm,
            "impedance_tolerance_pct": self.impedance_tolerance_pct,
            "freq_ghz": self.freq_ghz,
            "data_rate_mtps": self.data_rate_mtps,
            "max_errors": self.max_errors,
            "max_warnings": self.max_warnings,
            "max_impedance_out_of_spec": self.max_impedance_out_of_spec,
            "require_timing_pass": self.require_timing_pass,
            "validate_format": self.validate_format,
            "lenient_format": self.lenient_format,
        }


@dataclass
class FormatValidateSummary:
    """Normalized summary of optional `lceda-pro format validate` execution."""

    status: str  # "PASS" | "FAIL" | "SKIPPED"
    error_count: int = 0
    warning_count: int = 0
    problems: list[dict[str, Any]] = field(default_factory=list)
    error_message: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "error_count": self.error_count,
            "warning_count": self.warning_count,
            "problem_count": len(self.problems),
            "error_message": self.error_message,
        }


@dataclass
class _EpcbLineIndex:
    """Maps nets, groups, and trace segments to 1-based physical lines in an .epcb2 file."""

    net_lines: dict[str, int] = field(default_factory=dict)
    group_lines: dict[str, int] = field(default_factory=dict)
    net_first_trace_line: dict[str, int] = field(default_factory=dict)
    traces_by_net_layer: dict[tuple[str, int], list[tuple[int, float, float, float, float]]] = field(
        default_factory=dict
    )
    traces_by_net: dict[str, list[tuple[int, float, float, float, float]]] = field(
        default_factory=dict
    )


def _build_epcb2_line_index(path: Path) -> _EpcbLineIndex:
    idx = _EpcbLineIndex()
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return idx

    in_pcb = False
    for line_no, raw in enumerate(text.splitlines(), start=1):
        if not raw.strip():
            continue
        try:
            rec = parse_record_line(raw, line_no=line_no)
        except ValueError:
            continue

        rtype = rec.type.upper()
        if rtype == "DOCHEAD":
            doc_type = str(rec.body.get("docType", rec.body.get("type", ""))).upper()
            in_pcb = doc_type == "PCB"
            continue
        if not in_pcb:
            continue

        if rtype == "NET":
            net_name = str(rec.body.get("netName") or "")
            if not net_name and rec.id.startswith("["):
                try:
                    arr = json.loads(rec.id)
                    if isinstance(arr, list) and len(arr) >= 2:
                        net_name = str(arr[1])
                except json.JSONDecodeError:
                    pass
            if net_name and net_name not in idx.net_lines:
                idx.net_lines[net_name] = line_no
            eq_grp = rec.body.get("equalLengthGroupName")
            if eq_grp and str(eq_grp) not in idx.group_lines:
                idx.group_lines[str(eq_grp)] = line_no
            diff_grp = rec.body.get("differentialName")
            if diff_grp and str(diff_grp) not in idx.group_lines:
                idx.group_lines[str(diff_grp)] = line_no
        elif rtype == "LINE":
            net_name = str(rec.body.get("netName") or "")
            if not net_name:
                continue
            try:
                lid = int(rec.body.get("layerId", 1))
                x1 = float(rec.body["startX"])
                y1 = float(rec.body["startY"])
                x2 = float(rec.body["endX"])
                y2 = float(rec.body["endY"])
            except (KeyError, TypeError, ValueError):
                continue
            entry = (line_no, x1, y1, x2, y2)
            idx.net_first_trace_line.setdefault(net_name, line_no)
            idx.traces_by_net_layer.setdefault((net_name, lid), []).append(entry)
            idx.traces_by_net.setdefault(net_name, []).append(entry)
    return idx


def _resolve_violation_line(idx: _EpcbLineIndex, v: ConstraintViolation) -> int:
    if v.x is not None and v.y is not None and v.net_names:
        best_line: int | None = None
        best_dist = math.inf
        for net in v.net_names:
            candidates = (
                idx.traces_by_net_layer.get((net, v.layer_id), [])
                if v.layer_id is not None
                else []
            )
            if not candidates:
                candidates = idx.traces_by_net.get(net, [])
            for line_no, x1, y1, x2, y2 in candidates:
                d = point_to_segment_distance(v.x, v.y, x1, y1, x2, y2)
                if d < best_dist:
                    best_dist = d
                    best_line = line_no
        if best_line is not None:
            return best_line

    for net in v.net_names:
        if net in idx.net_lines:
            return idx.net_lines[net]
        if net in idx.net_first_trace_line:
            return idx.net_first_trace_line[net]
    return 1


def _resolve_impedance_line(idx: _EpcbLineIndex, net_name: str, layer_id: int) -> int:
    segs = idx.traces_by_net_layer.get((net_name, layer_id))
    if segs:
        return segs[0][0]
    if net_name in idx.net_first_trace_line:
        return idx.net_first_trace_line[net_name]
    return idx.net_lines.get(net_name, 1)


def _resolve_timing_line(idx: _EpcbLineIndex, group_name: str) -> int:
    return idx.group_lines.get(group_name, 1)


def _to_relative_posix_uri(path: Path, repo_root: Path | None) -> str:
    resolved = path.resolve()
    base = repo_root.resolve() if repo_root is not None else Path.cwd().resolve()
    try:
        rel = resolved.relative_to(base)
        return rel.as_posix()
    except ValueError:
        return resolved.name


def _run_format_validate(path: Path, cfg: GateConfig) -> FormatValidateSummary:
    mode = cfg.validate_format.lower().strip()
    if mode == "off":
        return FormatValidateSummary(status="SKIPPED")
    if mode not in ("auto", "require"):
        raise ValueError(f"Invalid validate_format mode: {cfg.validate_format!r}")

    exe = discover_lceda_executable(cfg.lceda_bin)
    if exe is None:
        if mode == "require":
            return FormatValidateSummary(
                status="FAIL",
                error_count=1,
                error_message="lceda-pro executable not found (required by validate_format='require')",
            )
        return FormatValidateSummary(status="SKIPPED")

    try:
        bridge = LcedaBridge(executable=exe)
        resp = bridge.format_validate(path, lenient=cfg.lenient_format)
    except Exception as exc:
        return FormatValidateSummary(
            status="FAIL",
            error_count=1,
            error_message=f"lceda-pro format validate invocation failed: {exc}",
        )

    if not resp.ok or not isinstance(resp.value, dict):
        return FormatValidateSummary(
            status="FAIL",
            error_count=1,
            error_message=resp.error or "lceda-pro format validate returned non-zero status",
        )

    val_ok = bool(resp.value.get("ok"))
    summary = resp.value.get("summary") or {}
    err_cnt = int(summary.get("error", 0))
    warn_cnt = int(summary.get("warning", 0))
    problems = list(resp.value.get("problems") or [])

    passed = val_ok and err_cnt == 0
    return FormatValidateSummary(
        status="PASS" if passed else "FAIL",
        error_count=err_cnt if not passed else 0,
        warning_count=warn_cnt,
        problems=problems,
        error_message=None if passed else f"format validate reported {err_cnt} error(s)",
    )


@dataclass
class BoardGateResult:
    """Complete hardware-CI evaluation result for one `.epcb2` board."""

    file_path: Path
    display_uri: str
    analysis: BoardAnalysisReport
    violations: list[ConstraintViolation]
    impedance: dict[str, Any]
    format_validate: FormatValidateSummary
    error_count: int
    warning_count: int
    impedance_out_of_spec_count: int
    timing_fail_count: int
    passed: bool
    failure_reasons: list[str]
    diff_impedance_out_of_spec_count: int = 0
    line_index: _EpcbLineIndex = field(default_factory=_EpcbLineIndex, repr=False)

    def to_dict(self) -> dict[str, Any]:
        return {
            "file": str(self.file_path),
            "uri": self.display_uri,
            "passed": self.passed,
            "failure_reasons": list(self.failure_reasons),
            "counts": {
                "errors": self.error_count,
                "warnings": self.warning_count,
                "impedance_out_of_spec": self.impedance_out_of_spec_count,
                "single_ended_impedance_out_of_spec": (
                    self.impedance_out_of_spec_count - self.diff_impedance_out_of_spec_count
                ),
                "diff_impedance_out_of_spec": self.diff_impedance_out_of_spec_count,
                "timing_failures": self.timing_fail_count,
            },
            "analysis": self.analysis.to_dict(),
            "violations": [v.to_dict() for v in self.violations],
            "impedance": self.impedance,
            "format_validate": self.format_validate.to_dict(),
        }


@dataclass
class CiGateReport:
    """Aggregate hardware-CI gate report across one or more boards."""

    config: GateConfig
    boards: list[BoardGateResult]
    passed: bool
    total_errors: int
    total_warnings: int
    total_impedance_out_of_spec: int
    total_timing_failures: int
    format_failures: int
    failure_reasons: list[str]

    @property
    def exit_code(self) -> int:
        return 0 if self.passed else 1

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": __version__,
            "passed": self.passed,
            "exit_code": self.exit_code,
            "failure_reasons": list(self.failure_reasons),
            "summary": {
                "boards_checked": len(self.boards),
                "boards_passed": sum(1 for b in self.boards if b.passed),
                "total_errors": self.total_errors,
                "total_warnings": self.total_warnings,
                "total_impedance_out_of_spec": self.total_impedance_out_of_spec,
                "total_timing_failures": self.total_timing_failures,
                "format_failures": self.format_failures,
            },
            "config": self.config.to_dict(),
            "boards": [b.to_dict() for b in self.boards],
        }


def evaluate_board(file_path: str | Path, cfg: GateConfig | None = None) -> BoardGateResult:
    """Run all TraceTune hardware-CI checks against a single `.epcb2` file."""
    gate_cfg = cfg or GateConfig()
    path = Path(file_path).resolve()
    display_uri = _to_relative_posix_uri(path, gate_cfg.repo_root)
    line_index = _build_epcb2_line_index(path)

    doc = load_epcb2(path)
    analysis = analyze_board(doc)
    violations = run_all_constraint_checks(
        doc,
        analysis,
        max_group_skew_mil=gate_cfg.max_group_skew_mil,
        max_diff_skew_mil=gate_cfg.max_diff_skew_mil,
    )
    impedance = audit_board_impedance(
        doc,
        target_z0_ohm=gate_cfg.target_z0_ohm,
        target_zdiff_ohm=gate_cfg.target_zdiff_ohm,
        tolerance_pct=gate_cfg.impedance_tolerance_pct,
        freq_ghz=gate_cfg.freq_ghz,
        data_rate_mtps=gate_cfg.data_rate_mtps,
    )
    fmt = _run_format_validate(path, gate_cfg)

    error_count = sum(1 for v in violations if v.severity.upper() == "ERROR")
    warning_count = sum(1 for v in violations if v.severity.upper() == "WARNING")
    se_imp_oos = int(impedance.get("out_of_spec_count", 0))
    diff_imp_oos = int(impedance.get("diff_out_of_spec_count", 0))
    imp_oos = se_imp_oos + diff_imp_oos
    timing_fails = [
        tb for tb in impedance.get("timing_budgets", []) if not bool(tb.get("timing_pass", True))
    ]
    timing_fail_count = len(timing_fails)

    reasons: list[str] = []
    if error_count > gate_cfg.max_errors:
        reasons.append(
            f"{display_uri}: ERROR violations ({error_count}) exceed max_errors ({gate_cfg.max_errors})"
        )
    if gate_cfg.max_warnings is not None and warning_count > gate_cfg.max_warnings:
        reasons.append(
            f"{display_uri}: WARNING violations ({warning_count}) exceed max_warnings ({gate_cfg.max_warnings})"
        )
    if (
        gate_cfg.max_impedance_out_of_spec is not None
        and imp_oos > gate_cfg.max_impedance_out_of_spec
    ):
        reasons.append(
            f"{display_uri}: impedance out-of-spec items ({imp_oos}: {se_imp_oos} SE, {diff_imp_oos} diff) "
            f"exceed limit ({gate_cfg.max_impedance_out_of_spec}) for Z0={gate_cfg.target_z0_ohm:.1f} ohm / "
            f"Zdiff={gate_cfg.target_zdiff_ohm:.1f} ohm (±{gate_cfg.impedance_tolerance_pct:.0f}%)"
        )
    if gate_cfg.require_timing_pass and timing_fail_count > 0:
        bad_groups = ", ".join(
            f"{tb['group_name']} ({tb['skew_pct_of_ui']:.2f}% UI)" for tb in timing_fails
        )
        reasons.append(
            f"{display_uri}: timing budget failed for {timing_fail_count} group(s): {bad_groups}"
        )
    if fmt.status == "FAIL":
        reasons.append(
            f"{display_uri}: lceda-pro format validate FAILED ({fmt.error_message or 'schema error'})"
        )

    return BoardGateResult(
        file_path=path,
        display_uri=display_uri,
        analysis=analysis,
        violations=violations,
        impedance=impedance,
        format_validate=fmt,
        error_count=error_count,
        warning_count=warning_count,
        impedance_out_of_spec_count=imp_oos,
        diff_impedance_out_of_spec_count=diff_imp_oos,
        timing_fail_count=timing_fail_count,
        passed=(len(reasons) == 0),
        failure_reasons=reasons,
        line_index=line_index,
    )


def discover_targets(targets: list[str | Path]) -> list[Path]:
    """Expand files/project folders into a deterministic, deduplicated list of `.epcb2` paths."""
    seen: set[Path] = set()
    ordered: list[Path] = []
    for t in targets:
        for fp in find_epcb2_files(t):
            rp = fp.resolve()
            if rp not in seen:
                seen.add(rp)
                ordered.append(rp)
    return ordered


def run_ci_gate(
    targets: list[str | Path],
    cfg: GateConfig | None = None,
) -> CiGateReport:
    """Run TraceTune hardware-CI gate over one or more `.epcb2` files or `.eprj3` folders."""
    gate_cfg = cfg or GateConfig()
    files = discover_targets(targets)
    if not files:
        joined = ", ".join(str(t) for t in targets)
        raise FileNotFoundError(f"No .epcb2 files found under target(s): {joined}")

    boards = [evaluate_board(fp, gate_cfg) for fp in files]
    total_errors = sum(b.error_count for b in boards)
    total_warnings = sum(b.warning_count for b in boards)
    total_imp_oos = sum(b.impedance_out_of_spec_count for b in boards)
    total_timing_fails = sum(b.timing_fail_count for b in boards)
    format_failures = sum(1 for b in boards if b.format_validate.status == "FAIL")

    failure_reasons: list[str] = []
    for b in boards:
        failure_reasons.extend(b.failure_reasons)

    # Also enforce aggregate limits when multiple boards each stay within per-board limit
    if len(boards) > 1:
        if total_errors > gate_cfg.max_errors and all(
            b.error_count <= gate_cfg.max_errors for b in boards
        ):
            failure_reasons.append(
                f"Aggregate ERROR violations ({total_errors}) exceed max_errors ({gate_cfg.max_errors})"
            )
        if (
            gate_cfg.max_warnings is not None
            and total_warnings > gate_cfg.max_warnings
            and all(b.warning_count <= gate_cfg.max_warnings for b in boards)
        ):
            failure_reasons.append(
                f"Aggregate WARNING violations ({total_warnings}) exceed max_warnings ({gate_cfg.max_warnings})"
            )
        if (
            gate_cfg.max_impedance_out_of_spec is not None
            and total_imp_oos > gate_cfg.max_impedance_out_of_spec
            and all(
                b.impedance_out_of_spec_count <= gate_cfg.max_impedance_out_of_spec
                for b in boards
            )
        ):
            failure_reasons.append(
                f"Aggregate impedance out-of-spec nets ({total_imp_oos}) exceed limit "
                f"({gate_cfg.max_impedance_out_of_spec})"
            )

    return CiGateReport(
        config=gate_cfg,
        boards=boards,
        passed=(len(failure_reasons) == 0),
        total_errors=total_errors,
        total_warnings=total_warnings,
        total_impedance_out_of_spec=total_imp_oos,
        total_timing_failures=total_timing_fails,
        format_failures=format_failures,
        failure_reasons=failure_reasons,
    )


def _sarif_level(severity: str) -> str:
    sev = severity.upper()
    if sev == "ERROR":
        return "error"
    if sev == "WARNING":
        return "warning"
    return "note"


def _fingerprint(uri: str, rule_id: str, line_no: int, message: str) -> str:
    raw = f"{uri}|{rule_id}|{line_no}|{message}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:32]


def to_sarif_dict(report: CiGateReport) -> dict[str, Any]:
    """Convert a `CiGateReport` into a strict SARIF 2.1.0 dictionary for GitHub Code Scanning."""
    rules: list[dict[str, Any]] = []
    rule_indices: dict[str, int] = {}

    def _ensure_rule(rule_id: str, fallback_level: str = "warning") -> int:
        if rule_id in rule_indices:
            return rule_indices[rule_id]
        meta = SARIF_RULE_CATALOG.get(rule_id)
        if meta is not None:
            desc = meta.to_reporting_descriptor()
        else:
            desc = {
                "id": rule_id,
                "name": rule_id.title().replace("_", ""),
                "shortDescription": {"text": f"TraceTune hardware rule {rule_id}"},
                "defaultConfiguration": {"level": fallback_level},
                "properties": {"tags": ["pcb", "signal-integrity", "hardware-ci"]},
            }
        idx = len(rules)
        rules.append(desc)
        rule_indices[rule_id] = idx
        return idx

    # Pre-register core catalog rules in deterministic order for clean SARIF metadata
    for core_rule_id in SARIF_RULE_CATALOG:
        _ensure_rule(core_rule_id)

    results: list[dict[str, Any]] = []
    imp_level = "error" if report.config.max_impedance_out_of_spec is not None else "warning"

    for board in report.boards:
        uri = board.display_uri

        # 1. SI & Geometry constraint violations
        for v in board.violations:
            lvl = _sarif_level(v.severity)
            r_idx = _ensure_rule(v.rule, fallback_level=lvl)
            line_no = max(1, _resolve_violation_line(board.line_index, v))
            props: dict[str, Any] = {
                "board": uri,
                "net_names": list(v.net_names),
                "measured": round(v.measured, 3),
                "limit": round(v.limit, 3),
                "unit": v.unit,
            }
            if v.layer_id is not None:
                props["layer_id"] = v.layer_id
            if v.x is not None and v.y is not None:
                props["x_mil"] = round(v.x, 3)
                props["y_mil"] = round(v.y, 3)

            results.append(
                {
                    "ruleId": v.rule,
                    "ruleIndex": r_idx,
                    "level": lvl,
                    "message": {"text": v.message},
                    "locations": [
                        {
                            "physicalLocation": {
                                "artifactLocation": {"uri": uri},
                                "region": {"startLine": line_no, "startColumn": 1},
                            }
                        }
                    ],
                    "partialFingerprints": {
                        "primaryLocationLineHash": _fingerprint(uri, v.rule, line_no, v.message)
                    },
                    "properties": props,
                }
            )

        # 2. Impedance out-of-spec findings
        for item in board.impedance.get("impedances", []):
            if item.get("within_spec", True):
                continue
            r_idx = _ensure_rule("IMPEDANCE_OUT_OF_SPEC", fallback_level=imp_level)
            line_no = max(
                1,
                _resolve_impedance_line(
                    board.line_index, str(item["net_name"]), int(item["layer_id"])
                ),
            )
            msg = (
                f"Net '{item['net_name']}' on L{item['layer_id']} ({item['topology']}, "
                f"W={item['width_mil']:.2f} mil) has Z0={item['z0_ohm']:.2f} ohm "
                f"({item['deviation_pct']:+.1f}% vs target {item['target_z0_ohm']:.1f} ohm "
                f"±{report.config.impedance_tolerance_pct:.0f}%)"
            )
            results.append(
                {
                    "ruleId": "IMPEDANCE_OUT_OF_SPEC",
                    "ruleIndex": r_idx,
                    "level": imp_level,
                    "message": {"text": msg},
                    "locations": [
                        {
                            "physicalLocation": {
                                "artifactLocation": {"uri": uri},
                                "region": {"startLine": line_no, "startColumn": 1},
                            }
                        }
                    ],
                    "partialFingerprints": {
                        "primaryLocationLineHash": _fingerprint(
                            uri, "IMPEDANCE_OUT_OF_SPEC", line_no, msg
                        )
                    },
                    "properties": {
                        "board": uri,
                        "net_names": [item["net_name"]],
                        "layer_id": item["layer_id"],
                        "topology": item["topology"],
                        "z0_ohm": item["z0_ohm"],
                        "target_z0_ohm": item["target_z0_ohm"],
                        "deviation_pct": item["deviation_pct"],
                        "loss_db_per_inch": item["loss_db_per_inch"],
                    },
                }
            )

        # 2b. Differential impedance (Zdiff) out-of-spec findings
        for item in board.impedance.get("diff_impedances", []):
            if item.get("within_spec", True):
                continue
            r_idx = _ensure_rule("IMPEDANCE_OUT_OF_SPEC", fallback_level=imp_level)
            members = list(item.get("members") or [])
            if members:
                line_no = max(
                    1,
                    _resolve_impedance_line(
                        board.line_index, str(members[0]), int(item["layer_id"])
                    ),
                )
            else:
                line_no = max(1, _resolve_timing_line(board.line_index, str(item["diff_pair"])))
            msg = (
                f"Differential pair '{item['diff_pair']}' on L{item['layer_id']} ({item['topology']}, "
                f"W={item['width_mil']:.2f} mil, S={item['edge_gap_mil']:.2f} mil) has "
                f"Zdiff={item['zdiff_ohm']:.2f} ohm ({item['deviation_pct']:+.1f}% vs target "
                f"{item['target_zdiff_ohm']:.1f} ohm ±{report.config.impedance_tolerance_pct:.0f}%)"
            )
            results.append(
                {
                    "ruleId": "IMPEDANCE_OUT_OF_SPEC",
                    "ruleIndex": r_idx,
                    "level": imp_level,
                    "message": {"text": msg},
                    "locations": [
                        {
                            "physicalLocation": {
                                "artifactLocation": {"uri": uri},
                                "region": {"startLine": line_no, "startColumn": 1},
                            }
                        }
                    ],
                    "partialFingerprints": {
                        "primaryLocationLineHash": _fingerprint(
                            uri, "IMPEDANCE_OUT_OF_SPEC", line_no, msg
                        )
                    },
                    "properties": {
                        "board": uri,
                        "diff_pair": item["diff_pair"],
                        "net_names": members,
                        "layer_id": item["layer_id"],
                        "topology": item["topology"],
                        "zdiff_ohm": item["zdiff_ohm"],
                        "target_zdiff_ohm": item["target_zdiff_ohm"],
                        "edge_gap_mil": item["edge_gap_mil"],
                        "deviation_pct": item["deviation_pct"],
                    },
                }
            )

        # 3. High-speed UI timing budget failures
        for tb in board.impedance.get("timing_budgets", []):
            if tb.get("timing_pass", True):
                continue
            r_idx = _ensure_rule("TIMING_BUDGET_EXCEEDED", fallback_level="error")
            line_no = max(1, _resolve_timing_line(board.line_index, str(tb["group_name"])))
            msg = (
                f"Equal-length group '{tb['group_name']}' flight-time skew {tb['skew_ps']:.2f} ps "
                f"uses {tb['skew_pct_of_ui']:.2f}% of {tb['ui_ps']:.1f} ps UI "
                f"(@ {tb['data_rate_mtps']:.0f} MT/s, limit <= 5.0% UI)"
            )
            results.append(
                {
                    "ruleId": "TIMING_BUDGET_EXCEEDED",
                    "ruleIndex": r_idx,
                    "level": "error",
                    "message": {"text": msg},
                    "locations": [
                        {
                            "physicalLocation": {
                                "artifactLocation": {"uri": uri},
                                "region": {"startLine": line_no, "startColumn": 1},
                            }
                        }
                    ],
                    "partialFingerprints": {
                        "primaryLocationLineHash": _fingerprint(
                            uri, "TIMING_BUDGET_EXCEEDED", line_no, msg
                        )
                    },
                    "properties": {
                        "board": uri,
                        "group_name": tb["group_name"],
                        "skew_ps": tb["skew_ps"],
                        "ui_ps": tb["ui_ps"],
                        "skew_pct_of_ui": tb["skew_pct_of_ui"],
                        "data_rate_mtps": tb["data_rate_mtps"],
                    },
                }
            )

        # 4. Official `lceda-pro format validate` errors/warnings
        emitted_fmt_error = False
        for prob in board.format_validate.problems:
            psev = str(prob.get("severity", "")).lower()
            if psev not in ("error", "warning"):
                continue
            rule_id = "LCEDA_FORMAT_INVALID" if psev == "error" else "LCEDA_FORMAT_WARNING"
            if psev == "error":
                emitted_fmt_error = True
            r_idx = _ensure_rule(rule_id, fallback_level=psev)
            line_no = max(1, int(prob.get("fileLine") or 1))
            code = prob.get("code") or "FORMAT"
            text_msg = f"[{code}] {prob.get('message', 'Format validation problem')}"
            if prob.get("hint"):
                text_msg += f" (Hint: {prob['hint']})"
            results.append(
                {
                    "ruleId": rule_id,
                    "ruleIndex": r_idx,
                    "level": psev,
                    "message": {"text": text_msg},
                    "locations": [
                        {
                            "physicalLocation": {
                                "artifactLocation": {"uri": uri},
                                "region": {"startLine": line_no, "startColumn": 1},
                            }
                        }
                    ],
                    "partialFingerprints": {
                        "primaryLocationLineHash": _fingerprint(uri, rule_id, line_no, text_msg)
                    },
                    "properties": {
                        "board": uri,
                        "lceda_code": code,
                    },
                }
            )

        if board.format_validate.status == "FAIL" and not emitted_fmt_error:
            r_idx = _ensure_rule("LCEDA_FORMAT_INVALID", fallback_level="error")
            msg = board.format_validate.error_message or "Official lceda-pro format validate failed"
            results.append(
                {
                    "ruleId": "LCEDA_FORMAT_INVALID",
                    "ruleIndex": r_idx,
                    "level": "error",
                    "message": {"text": msg},
                    "locations": [
                        {
                            "physicalLocation": {
                                "artifactLocation": {"uri": uri},
                                "region": {"startLine": 1, "startColumn": 1},
                            }
                        }
                    ],
                    "partialFingerprints": {
                        "primaryLocationLineHash": _fingerprint(
                            uri, "LCEDA_FORMAT_INVALID", 1, msg
                        )
                    },
                    "properties": {"board": uri},
                }
            )

    now_utc = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return {
        "$schema": SARIF_SCHEMA_URI,
        "version": "2.1.0",
        "runs": [
            {
                "tool": {
                    "driver": {
                        "name": "TraceTune",
                        "version": __version__,
                        "semanticVersion": __version__,
                        "informationUri": TRACETUNE_INFO_URI,
                        "rules": rules,
                    }
                },
                "invocations": [
                    {
                        "executionSuccessful": True,
                        "endTimeUtc": now_utc,
                        "properties": {
                            "gatePassed": report.passed,
                            "exitCode": report.exit_code,
                            "failureReasons": list(report.failure_reasons),
                            "boardsChecked": len(report.boards),
                        },
                    }
                ],
                "results": results,
            }
        ],
    }


def write_sarif(report: CiGateReport, path: str | Path) -> Path:
    """Serialize `CiGateReport` as SARIF 2.1.0 JSON to `path`."""
    out = Path(path)
    out.parent.mkdir(parents=True, exist_ok=True)
    payload = to_sarif_dict(report)
    out.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return out


def _escape_md(text: str) -> str:
    return text.replace("|", "\\|").replace("\n", " ")


def render_pr_summary_markdown(
    report: CiGateReport,
    max_top_violations: int = 20,
) -> str:
    """Render a GitHub PR / Job Summary Markdown report with badge, skew table, and top violations."""
    badge_label = "PASS" if report.passed else "FAIL"
    badge_color = "2ea043" if report.passed else "cf222e"
    status_icon = "✅ PASS" if report.passed else "❌ FAIL"
    badge_md = (
        f"![TraceTune Hardware CI](https://img.shields.io/badge/"
        f"TraceTune%20Hardware%20CI-{badge_label}-{badge_color}?style=for-the-badge)"
    )

    cfg = report.config
    warn_gate = f"<= {cfg.max_warnings}" if cfg.max_warnings is not None else "advisory"
    imp_gate = (
        f"<= {cfg.max_impedance_out_of_spec}"
        if cfg.max_impedance_out_of_spec is not None
        else "advisory"
    )
    fmt_statuses = sorted({b.format_validate.status for b in report.boards})
    fmt_summary = ", ".join(fmt_statuses) if fmt_statuses else "SKIPPED"

    lines: list[str] = [
        "# TraceTune Hardware CI Quality Gate",
        "",
        badge_md,
        "",
        f"**Overall Status:** {status_icon} · **Boards Checked:** `{len(report.boards)}` · "
        f"**TraceTune:** `v{__version__}`",
        "",
        "## Gate Scorecard",
        "",
        "| Metric | Measured | Gate Policy | Status |",
        "| :--- | :---: | :---: | :---: |",
        f"| Constraint `ERROR` Violations | `{report.total_errors}` | `<= {cfg.max_errors}` | "
        f"{'✅' if report.total_errors <= cfg.max_errors else '❌'} |",
        f"| Constraint `WARNING` Violations | `{report.total_warnings}` | `{warn_gate}` | "
        f"{'✅' if (cfg.max_warnings is None or report.total_warnings <= cfg.max_warnings) else '❌'} |",
        f"| Impedance Out-of-Spec (`Z0={cfg.target_z0_ohm:.0f}Ω` / `Zdiff={cfg.target_zdiff_ohm:.0f}Ω ±{cfg.impedance_tolerance_pct:.0f}%`) "
        f"| `{report.total_impedance_out_of_spec}` | `{imp_gate}` | "
        f"{'✅' if (cfg.max_impedance_out_of_spec is None or report.total_impedance_out_of_spec <= cfg.max_impedance_out_of_spec) else '❌'} |",
        f"| Timing Budget Failures (`<= 5% UI @ {cfg.data_rate_mtps:.0f} MT/s`) "
        f"| `{report.total_timing_failures}` | `{'0 required' if cfg.require_timing_pass else 'advisory'}` | "
        f"{'✅' if (not cfg.require_timing_pass or report.total_timing_failures == 0) else '❌'} |",
        f"| Official `lceda-pro format validate` | `{fmt_summary}` | `{cfg.validate_format}` | "
        f"{'✅' if report.format_failures == 0 else '❌'} |",
    ]

    if report.failure_reasons:
        lines.extend(["", "### Gate Failure Reasons", ""])
        for reason in report.failure_reasons:
            lines.append(f"- ❌ {reason}")

    # High-Speed Skew & Timing Table
    skew_rows: list[str] = []
    for board in report.boards:
        timing_by_group = {
            str(tb["group_name"]): tb for tb in board.impedance.get("timing_budgets", [])
        }
        for dp in board.analysis.differential_pairs:
            ok = dp.skew_mil <= cfg.max_diff_skew_mil
            skew_rows.append(
                f"| `{board.display_uri}` | `{dp.group_name}` | Diff Pair | {len(dp.members)} | "
                f"{dp.min_length_mil:.2f} | {dp.max_length_mil:.2f} | "
                f"{dp.skew_mil:.2f} / {cfg.max_diff_skew_mil:.1f} | {dp.skew_ps:.2f} | "
                f"— | {'✅ PASS' if ok else '❌ FAIL'} |"
            )
        for grp in board.analysis.equal_length_groups:
            tb = timing_by_group.get(grp.group_name)
            ui_str = f"{tb['skew_pct_of_ui']:.2f}% UI" if tb else "—"
            skew_ok = grp.skew_mil <= cfg.max_group_skew_mil
            timing_ok = True if (tb is None or not cfg.require_timing_pass) else bool(tb["timing_pass"])
            ok = skew_ok and timing_ok
            skew_rows.append(
                f"| `{board.display_uri}` | `{grp.group_name}` | Equal-Length | {len(grp.members)} | "
                f"{grp.min_length_mil:.2f} | {grp.max_length_mil:.2f} | "
                f"{grp.skew_mil:.2f} / {cfg.max_group_skew_mil:.1f} | {grp.skew_ps:.2f} | "
                f"{ui_str} | {'✅ PASS' if ok else '❌ FAIL'} |"
            )

    lines.extend(["", "## High-Speed Skew & Timing Summary", ""])
    if skew_rows:
        lines.extend(
            [
                "| Board | Group / Pair | Kind | Nets | Min (mil) | Max (mil) | Skew / Limit (mil) | Skew (ps) | UI Margin | Status |",
                "| :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
                *skew_rows,
            ]
        )
    else:
        lines.append("_No equal-length groups or differential pairs declared in checked board(s)._")

    # Impedance Outliers Table (single-ended Z0 and differential Zdiff out-of-spec items)
    oos_rows: list[str] = []
    for board in report.boards:
        for item in board.impedance.get("impedances", []):
            if not item.get("within_spec", True):
                oos_rows.append(
                    f"| `{board.display_uri}` | `{item['net_name']}` (SE) | L{item['layer_id']} ({item['topology']}) | "
                    f"{item['width_mil']:.2f} | {item['z0_ohm']:.2f} Ω | {item['deviation_pct']:+.1f}% | "
                    f"{item['loss_db_per_inch']:.3f} dB/in |"
                )
        for item in board.impedance.get("diff_impedances", []):
            if not item.get("within_spec", True):
                oos_rows.append(
                    f"| `{board.display_uri}` | `{item['diff_pair']}` (Diff) | L{item['layer_id']} ({item['topology']}) | "
                    f"W={item['width_mil']:.2f}, S={item['edge_gap_mil']:.2f} | {item['zdiff_ohm']:.2f} Ω | "
                    f"{item['deviation_pct']:+.1f}% | — |"
                )
    if oos_rows:
        shown = oos_rows[:max_top_violations]
        lines.extend(
            [
                "",
                f"## Impedance Out-of-Spec Items (Target `Z0={cfg.target_z0_ohm:.1f} Ω` / `Zdiff={cfg.target_zdiff_ohm:.1f} Ω ±{cfg.impedance_tolerance_pct:.0f}%`)",
                "",
                "| Board | Net / Diff Pair | Layer / Topology | Geometry (mil) | Measured | Deviation | Loss |",
                "| :--- | :--- | :--- | :---: | :---: | :---: | :---: |",
                *shown,
            ]
        )
        if len(oos_rows) > max_top_violations:
            lines.append(
                f"\n_Showing top {max_top_violations} of {len(oos_rows)} out-of-spec impedance items._"
            )

    # Top Violations Table (constraint violations sorted ERROR -> WARNING)
    all_v: list[tuple[int, str, ConstraintViolation]] = []
    for board in report.boards:
        for v in board.violations:
            rank = 0 if v.severity.upper() == "ERROR" else (1 if v.severity.upper() == "WARNING" else 2)
            all_v.append((rank, board.display_uri, v))
    all_v.sort(key=lambda item: (item[0], item[1], item[2].rule, ",".join(item[2].net_names)))

    lines.extend(["", "## Top Violations", ""])
    if all_v:
        lines.extend(
            [
                "| Severity | Board | Rule | Nets | Location | Measured vs Limit | Message |",
                "| :---: | :--- | :--- | :--- | :---: | :---: | :--- |",
            ]
        )
        for _, uri, v in all_v[:max_top_violations]:
            sev_badge = "🔴 ERROR" if v.severity.upper() == "ERROR" else "🟡 WARNING"
            nets = ", ".join(f"`{n}`" for n in v.net_names) or "—"
            if v.layer_id is not None and v.x is not None and v.y is not None:
                loc = f"L{v.layer_id} ({v.x:.0f}, {v.y:.0f})"
            elif v.layer_id is not None:
                loc = f"L{v.layer_id}"
            else:
                loc = "Board"
            lines.append(
                f"| {sev_badge} | `{uri}` | `{v.rule}` | {nets} | {loc} | "
                f"{v.measured:.2f} / {v.limit:.2f} {v.unit} | {_escape_md(v.message)} |"
            )
        if len(all_v) > max_top_violations:
            lines.append(
                f"\n_Showing top {max_top_violations} of {len(all_v)} total constraint violations._"
            )
    else:
        lines.append("✅ **0 constraint violations detected.**")

    lines.extend(
        [
            "",
            "---",
            f"_Generated by TraceTune Hardware CI Gate v{__version__} "
            f"(group skew <= {cfg.max_group_skew_mil:.1f} mil, diff skew <= {cfg.max_diff_skew_mil:.1f} mil, "
            f"Z0 = {cfg.target_z0_ohm:.1f} Ω ±{cfg.impedance_tolerance_pct:.0f}%, "
            f"data rate = {cfg.data_rate_mtps:.0f} MT/s)._",
        ]
    )
    return "\n".join(lines) + "\n"


def write_pr_summary(report: CiGateReport, path: str | Path, max_top_violations: int = 20) -> Path:
    """Write GitHub PR Summary Markdown to `path`."""
    out = Path(path)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(
        render_pr_summary_markdown(report, max_top_violations=max_top_violations),
        encoding="utf-8",
    )
    return out


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="tracetune-ci-gate",
        description=(
            "Hardware-CI quality gate for JLCEDA Pro (.epcb2/.eprj3) boards with "
            "SARIF 2.1.0 & GitHub PR Summary Markdown reporting."
        ),
    )
    parser.add_argument(
        "targets",
        nargs="+",
        type=Path,
        help="One or more .epcb2 files, .eprj3 folders, or directories containing .epcb2 boards",
    )
    parser.add_argument("--sarif", type=Path, default=None, help="Output SARIF 2.1.0 JSON path")
    parser.add_argument("--summary", type=Path, default=None, help="Output PR Summary Markdown path")
    parser.add_argument(
        "--github-step-summary",
        action="store_true",
        help="Append PR Summary Markdown to $GITHUB_STEP_SUMMARY when running in GitHub Actions",
    )
    parser.add_argument("--json-out", type=Path, default=None, help="Output full gate report JSON path")
    parser.add_argument("--json", action="store_true", help="Print machine-readable JSON summary to stdout")
    parser.add_argument("--max-group-skew", type=float, default=5.0, help="Equal-length skew limit (mil)")
    parser.add_argument("--max-diff-skew", type=float, default=2.0, help="Diff-pair intra skew limit (mil)")
    parser.add_argument("--max-errors", type=int, default=0, help="Max allowed ERROR violations (default 0)")
    parser.add_argument(
        "--max-warnings",
        type=int,
        default=None,
        help="Optional max allowed WARNING violations (unset = warnings are advisory)",
    )
    parser.add_argument(
        "--fail-on-warning",
        action="store_true",
        help="Shortcut for --max-warnings 0",
    )
    parser.add_argument("--target-z0", type=float, default=50.0, help="Target single-ended Z0 (ohms)")
    parser.add_argument("--target-zdiff", type=float, default=100.0, help="Target differential Zdiff (ohms)")
    parser.add_argument("--impedance-tolerance", type=float, default=10.0, help="Allowed Z0 tolerance (%%)")
    parser.add_argument(
        "--max-impedance-oos",
        type=int,
        default=0,
        help="Max allowed out-of-spec impedance nets (use -1 for advisory/no-fail)",
    )
    parser.add_argument("--freq-ghz", type=float, default=1.6, help="Dielectric loss frequency (GHz)")
    parser.add_argument("--data-rate", type=float, default=1600.0, help="Bus data rate for UI timing (MT/s)")
    parser.add_argument(
        "--no-timing-gate",
        action="store_true",
        help="Report timing budget as advisory without failing the CI gate",
    )
    parser.add_argument(
        "--validate-format",
        choices=["auto", "require", "off"],
        default="auto",
        help="Official lceda-pro format validate policy (default: auto)",
    )
    parser.add_argument("--lceda-bin", type=Path, default=None, help="Explicit path to lceda-pro executable")
    parser.add_argument("--lenient-format", action="store_true", help="Pass --lenient to format validate")
    parser.add_argument("--repo-root", type=Path, default=None, help="Base directory for SARIF relative URIs")
    parser.add_argument(
        "--top-violations",
        type=int,
        default=20,
        help="Maximum violations shown in Markdown PR Summary table",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    max_warnings = 0 if args.fail_on_warning else args.max_warnings
    max_imp_oos = None if args.max_impedance_oos < 0 else args.max_impedance_oos

    cfg = GateConfig(
        max_group_skew_mil=args.max_group_skew,
        max_diff_skew_mil=args.max_diff_skew,
        target_z0_ohm=args.target_z0,
        target_zdiff_ohm=args.target_zdiff,
        impedance_tolerance_pct=args.impedance_tolerance,
        freq_ghz=args.freq_ghz,
        data_rate_mtps=args.data_rate,
        max_errors=args.max_errors,
        max_warnings=max_warnings,
        max_impedance_out_of_spec=max_imp_oos,
        require_timing_pass=not args.no_timing_gate,
        validate_format=args.validate_format,
        lceda_bin=args.lceda_bin,
        lenient_format=args.lenient_format,
        repo_root=args.repo_root,
    )

    try:
        report = run_ci_gate(args.targets, cfg=cfg)
    except FileNotFoundError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    if args.sarif is not None:
        write_sarif(report, args.sarif)

    md_summary: str | None = None
    if args.summary is not None or args.github_step_summary:
        md_summary = render_pr_summary_markdown(report, max_top_violations=args.top_violations)
    if args.summary is not None and md_summary is not None:
        args.summary.parent.mkdir(parents=True, exist_ok=True)
        args.summary.write_text(md_summary, encoding="utf-8")
    if args.github_step_summary and md_summary is not None:
        gh_summary = os.environ.get("GITHUB_STEP_SUMMARY")
        if gh_summary:
            with Path(gh_summary).open("a", encoding="utf-8") as fh:
                fh.write("\n" + md_summary)

    if args.json_out is not None:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        args.json_out.write_text(
            json.dumps(report.to_dict(), ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

    if args.json:
        print(json.dumps(report.to_dict(), ensure_ascii=False, indent=2))
    else:
        status = "PASS" if report.passed else "FAIL"
        print(
            f"TraceTune Hardware CI Gate [{status}]: "
            f"boards={len(report.boards)}, errors={report.total_errors}, "
            f"warnings={report.total_warnings}, imp_oos={report.total_impedance_out_of_spec}, "
            f"timing_fail={report.total_timing_failures}, format_fail={report.format_failures}"
        )
        for reason in report.failure_reasons:
            print(f"  - FAIL: {reason}")
        if args.sarif is not None:
            print(f"  SARIF 2.1.0 written -> {args.sarif}")
        if args.summary is not None:
            print(f"  PR Summary written  -> {args.summary}")

    return report.exit_code


if __name__ == "__main__":
    raise SystemExit(main())
