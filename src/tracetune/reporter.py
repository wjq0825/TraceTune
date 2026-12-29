"""Markdown and self-contained HTML engineering report generators for TraceTune."""

from __future__ import annotations

import html
from pathlib import Path
from typing import Any

from tracetune.analyzer import BoardAnalysisReport
from tracetune.constraints import ConstraintViolation
from tracetune.meander import TuningSummary


def _esc(value: Any) -> str:
    return html.escape(str(value), quote=True)


def generate_markdown_report(
    board_name: str,
    before_report: BoardAnalysisReport,
    before_violations: list[ConstraintViolation],
    tuning_summary: TuningSummary | None = None,
    after_report: BoardAnalysisReport | None = None,
    after_violations: list[ConstraintViolation] | None = None,
    format_validate_result: dict[str, Any] | None = None,
) -> str:
    """Render a structured Chinese/English Markdown engineering verification report."""
    lines: list[str] = [
        f"# TraceTune 高速 PCB 约束分析与调优报告 — `{board_name}`",
        "",
        "## 1. 板级概览",
        f"- **总网络数**：{len(before_report.net_stats)}",
        f"- **总走线段数（调优前）**：{before_report.total_segments}",
        f"- **等长组数量**：{len(before_report.equal_length_groups)}",
        f"- **差分对数量**：{len(before_report.differential_pairs)}",
        f"- **约束违例数（调优前）**：{len(before_violations)}",
    ]

    if after_report is not None and after_violations is not None:
        lines.append(f"- **总走线段数（调优后）**：{after_report.total_segments}")
        lines.append(f"- **约束违例数（调优后）**：{len(after_violations)}")

    if format_validate_result is not None:
        val_ok = format_validate_result.get("ok")
        summ = format_validate_result.get("summary") or {}
        lines.append(
            f"- **官方 `lceda-pro format validate` 校验**："
            f"{'PASS' if val_ok else 'FAIL'} (error={summ.get('error', '?')}, warning={summ.get('warning', '?')})"
        )

    if before_report.equal_length_groups:
        lines.extend(["", "## 2. 等长组（Equal-Length Groups）", ""])
        lines.append("| 组名 | 成员数 | 最短 (mil) | 最长 (mil) | Skew (mil) | Skew (ps) |")
        lines.append("| :--- | :---: | :---: | :---: | :---: | :---: |")
        for g in before_report.equal_length_groups:
            lines.append(
                f"| `{g.group_name}` | {len(g.members)} | {g.min_length_mil:.2f} | "
                f"{g.max_length_mil:.2f} | {g.skew_mil:.2f} | {g.skew_ps:.2f} |"
            )

    if before_report.differential_pairs:
        lines.extend(["", "## 3. 差分对（Differential Pairs）", ""])
        lines.append("| 差分对 | P/N 范围 (mil) | 对内 Skew (mil) | 对内 Skew (ps) |")
        lines.append("| :--- | :---: | :---: | :---: |")
        for dp in before_report.differential_pairs:
            lines.append(
                f"| `{dp.group_name}` | [{dp.min_length_mil:.2f}, {dp.max_length_mil:.2f}] | "
                f"{dp.skew_mil:.2f} | {dp.skew_ps:.2f} |"
            )

    if tuning_summary is not None:
        lines.extend(
            [
                "",
                f"## 4. 自动 45° 避障等长调优结果（`{tuning_summary.group_name}` · 模式 `{tuning_summary.mode}`）",
                "",
                f"- **调优模式**：`{tuning_summary.mode}`",
                f"- **目标基准长度**：`{tuning_summary.target_length_mil:.2f} mil`",
                f"- **调优前组内长度 Skew**：`{tuning_summary.before_skew_mil:.2f} mil`（ToF `{tuning_summary.before_skew_ps:.2f} ps`）",
                f"- **调优后组内长度 Skew**：`{tuning_summary.after_skew_mil:.2f} mil`（ToF `{tuning_summary.after_skew_ps:.2f} ps`）",
                "",
                "| 网络名 | 调优前 (mil) | 调优后 (mil) | 补长 (mil) | 剩余差值 (mil) | 状态 |",
                "| :--- | :---: | :---: | :---: | :---: | :---: |",
            ]
        )
        for o in tuning_summary.outcomes:
            lines.append(
                f"| `{o.net_name}` | {o.before_length_mil:.2f} | {o.after_length_mil:.2f} | "
                f"+{o.added_length_mil:.2f} | {o.remaining_shortfall_mil:.3f} | `{o.status}` |"
            )

    active_v = after_violations if after_violations is not None else before_violations
    if active_v:
        lines.extend(["", "## 5. 约束违例明细", ""])
        lines.append("| 严重度 | 规则 | 涉及网络 | 实测值 | 阈值 | 说明 |")
        lines.append("| :---: | :--- | :--- | :---: | :---: | :--- |")
        for v in active_v:
            nets = ", ".join(f"`{n}`" for n in v.net_names)
            lines.append(
                f"| `{v.severity}` | `{v.rule}` | {nets} | {v.measured:.2f} {v.unit} | "
                f"{v.limit:.2f} {v.unit} | {v.message} |"
            )
    else:
        lines.extend(["", "## 5. 约束违例明细", "", "所有高速约束核查均已通过（0 违例）。"])

    return "\n".join(lines) + "\n"


def write_markdown_report(path: str | Path, content: str) -> Path:
    out = Path(path)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(content, encoding="utf-8")
    return out


def generate_html_dashboard(
    board_name: str,
    before_svg: str,
    after_svg: str,
    tuning_summary: TuningSummary,
    before_violations: list[ConstraintViolation],
    after_violations: list[ConstraintViolation],
    format_validate_result: dict[str, Any] | None = None,
    non_line_identical: bool | None = None,
) -> str:
    """Generate a self-contained side-by-side HTML visual dashboard for demos & reviews."""
    val_badge = "N/A"
    val_cls = "badge-neutral"
    if format_validate_result is not None:
        ok = bool(format_validate_result.get("ok"))
        summ = format_validate_result.get("summary") or {}
        val_badge = f"{'PASS' if ok else 'FAIL'} (error={summ.get('error', '?')}, warning={summ.get('warning', '?')})"
        val_cls = "badge-ok" if ok else "badge-err"

    rows = []
    for o in tuning_summary.outcomes:
        st_cls = "badge-ok" if o.status == "MATCHED" else "badge-warn"
        rows.append(
            f"<tr><td><code>{_esc(o.net_name)}</code></td><td>{o.before_length_mil:.2f}</td>"
            f"<td>{o.after_length_mil:.2f}</td><td>+{o.added_length_mil:.2f}</td>"
            f"<td>{o.remaining_shortfall_mil:.3f}</td>"
            f'<td><span class="badge {st_cls}">{_esc(o.status)}</span></td></tr>'
        )
    rows_html = "\n".join(rows)

    v_rows = []
    for v in after_violations:
        nets_escaped = ", ".join(f"<code>{_esc(n)}</code>" for n in v.net_names)
        v_rows.append(
            f"<tr><td><code>{_esc(v.severity)}</code></td><td><code>{_esc(v.rule)}</code></td>"
            f"<td>{nets_escaped}</td><td>{v.measured:.2f} {_esc(v.unit)}</td>"
            f"<td>{v.limit:.2f} {_esc(v.unit)}</td><td>{_esc(v.message)}</td></tr>"
        )
    v_html = (
        "\n".join(v_rows)
        if v_rows
        else '<tr><td colspan="6" style="text-align:center;color:#4ade80;">0 violations remaining</td></tr>'
    )
    lossless_str = (
        "YES (100% byte-identical)"
        if non_line_identical
        else ("NO" if non_line_identical is False else "N/A")
    )

    is_delay_mode = str(tuning_summary.mode).lower() == "delay"
    mode_label = "Delay (ToF ps)" if is_delay_mode else "Length (mil)"
    mode_badge_cls = "badge-ok" if is_delay_mode else "badge-neutral"

    len_val_color = "#94a3b8" if is_delay_mode else ("#4ade80" if tuning_summary.after_skew_mil <= tuning_summary.before_skew_mil else "#f59e0b")
    len_hint = (
        "Velocity compensation delta (microstrip vs stripline)"
        if is_delay_mode
        else "Physical trace + pad length spread"
    )
    tof_improved = tuning_summary.after_skew_ps <= max(1.0, tuning_summary.before_skew_ps)
    tof_val_color = "#4ade80" if tof_improved else "#f59e0b"
    tof_hint = (
        "Primary objective (stackup-calibrated ToF)"
        if is_delay_mode
        else "Stackup-calibrated flight-time spread"
    )
    viol_color = "#4ade80" if len(after_violations) <= len(before_violations) else "#f43f5e"

    safe_board = _esc(board_name)
    safe_group = _esc(tuning_summary.group_name)
    safe_val_badge = _esc(val_badge)
    safe_lossless = _esc(lossless_str)
    safe_mode = _esc(mode_label)

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8"/>
<title>TraceTune Visual Report — {safe_board}</title>
<style>
  body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif; background:#0b1120; color:#e2e8f0; margin:0; padding:24px; }}
  .wrap {{ max-width: 1360px; margin: 0 auto; }}
  h1 {{ margin: 0 0 8px; font-size: 24px; color:#f8fafc; }}
  .sub {{ color:#94a3b8; margin-bottom:20px; font-size:14px; line-height:1.6; }}
  .cards {{ display:grid; grid-template-columns: repeat(auto-fit, minmax(220px, 1fr)); gap:14px; margin-bottom:20px; }}
  .card {{ background:#111827; border:1px solid #1e293b; border-radius:12px; padding:16px; }}
  .card.primary {{ border-color:#22c55e66; box-shadow: 0 0 0 1px #22c55e22 inset; }}
  .card .lbl {{ color:#94a3b8; font-size:12px; text-transform:uppercase; letter-spacing:0.04em; }}
  .card .val {{ font-size:21px; font-weight:700; margin-top:6px; color:#38bdf8; }}
  .card .hint {{ color:#64748b; font-size:12px; margin-top:4px; }}
  .svg-grid {{ display:grid; grid-template-columns: 1fr 1fr; gap:16px; margin-bottom:24px; }}
  .svg-box {{ background:#0f172a; border:1px solid #1e293b; border-radius:12px; padding:12px; }}
  .svg-box h3 {{ margin:0 0 10px; font-size:14px; color:#cbd5e1; }}
  .svg-box svg {{ width:100%; height:auto; border-radius:8px; }}
  table {{ width:100%; border-collapse:collapse; background:#111827; border-radius:12px; overflow:hidden; margin-bottom:24px; }}
  th, td {{ padding:10px 12px; border-bottom:1px solid #1e293b; text-align:left; font-size:13px; }}
  th {{ background:#1e293b; color:#cbd5e1; }}
  .badge {{ padding:2px 8px; border-radius:999px; font-size:12px; font-weight:600; }}
  .badge-ok {{ background:#064e3b; color:#6ee7b7; }}
  .badge-warn {{ background:#78350f; color:#fcd34d; }}
  .badge-err {{ background:#7f1d1d; color:#fca5a5; }}
  .badge-neutral {{ background:#334155; color:#cbd5e1; }}
</style>
</head>
<body>
<div class="wrap">
  <h1>TraceTune 高速 PCB 自动等长调优报告 — <code>{safe_board}</code></h1>
  <div class="sub">Group: <code>{safe_group}</code> · Mode: <span class="badge {mode_badge_cls}">{safe_mode}</span> · Non-LINE Lossless Preservation: <b>{safe_lossless}</b> · Official Validator: <span class="badge {val_cls}">{safe_val_badge}</span></div>
  <div class="cards">
    <div class="card{' primary' if not is_delay_mode else ''}">
      <div class="lbl">Length Skew (mil)</div>
      <div class="val" style="color:{len_val_color};">{tuning_summary.before_skew_mil:.2f} &rarr; {tuning_summary.after_skew_mil:.2f} mil</div>
      <div class="hint">{_esc(len_hint)}</div>
    </div>
    <div class="card{' primary' if is_delay_mode else ''}">
      <div class="lbl">ToF Skew (ps)</div>
      <div class="val" style="color:{tof_val_color};">{tuning_summary.before_skew_ps:.2f} &rarr; {tuning_summary.after_skew_ps:.2f} ps</div>
      <div class="hint">{_esc(tof_hint)}</div>
    </div>
    <div class="card">
      <div class="lbl">Violations</div>
      <div class="val" style="color:{viol_color};">{len(before_violations)} &rarr; {len(after_violations)}</div>
      <div class="hint">SI &amp; geometry constraint checks</div>
    </div>
    <div class="card">
      <div class="lbl">Target Baseline</div>
      <div class="val">{tuning_summary.target_length_mil:.2f} mil</div>
      <div class="hint">Tuning mode: {safe_mode}</div>
    </div>
  </div>
  <div class="svg-grid">
    <div class="svg-box"><h3>Before Tuning</h3>{before_svg}</div>
    <div class="svg-box"><h3>After TraceTune 45&deg; Obstacle-Avoiding Meander</h3>{after_svg}</div>
  </div>
  <h2>Per-Net Tuning Results</h2>
  <table>
    <thead><tr><th>Net</th><th>Before (mil)</th><th>After (mil)</th><th>Added (mil)</th><th>Shortfall (mil)</th><th>Status</th></tr></thead>
    <tbody>{rows_html}</tbody>
  </table>
  <h2>Post-Tuning Constraint Violations</h2>
  <table>
    <thead><tr><th>Severity</th><th>Rule</th><th>Nets</th><th>Measured</th><th>Limit</th><th>Message</th></tr></thead>
    <tbody>{v_html}</tbody>
  </table>
</div>
</body>
</html>
"""
