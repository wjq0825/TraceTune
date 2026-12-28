"""Markdown engineering report generator for TraceTune analyses and tuning runs."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from tracetune.analyzer import BoardAnalysisReport
from tracetune.constraints import ConstraintViolation
from tracetune.meander import TuningSummary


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
                f"## 4. 自动 45° 避障等长调优结果（`{tuning_summary.group_name}`）",
                "",
                f"- **目标基准长度**：`{tuning_summary.target_length_mil:.2f} mil`",
                f"- **调优前组内 Skew**：`{tuning_summary.before_skew_mil:.2f} mil`",
                f"- **调优后组内 Skew**：`{tuning_summary.after_skew_mil:.2f} mil`",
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
            f"<tr><td><code>{o.net_name}</code></td><td>{o.before_length_mil:.2f}</td>"
            f"<td>{o.after_length_mil:.2f}</td><td>+{o.added_length_mil:.2f}</td>"
            f"<td>{o.remaining_shortfall_mil:.3f}</td>"
            f'<td><span class="badge {st_cls}">{o.status}</span></td></tr>'
        )
    rows_html = "\n".join(rows)

    v_rows = []
    for v in after_violations:
        v_rows.append(
            f"<tr><td><code>{v.severity}</code></td><td><code>{v.rule}</code></td>"
            f"<td>{', '.join(v.net_names)}</td><td>{v.measured:.2f} {v.unit}</td>"
            f"<td>{v.limit:.2f} {v.unit}</td><td>{v.message}</td></tr>"
        )
    v_html = (
        "\n".join(v_rows)
        if v_rows
        else '<tr><td colspan="6" style="text-align:center;color:#4ade80;">0 violations remaining</td></tr>'
    )
    lossless_str = "YES (100% byte-identical)" if non_line_identical else ("NO" if non_line_identical is False else "N/A")

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8"/>
<title>TraceTune Visual Report — {board_name}</title>
<style>
  body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif; background:#0b1120; color:#e2e8f0; margin:0; padding:24px; }}
  .wrap {{ max-width: 1360px; margin: 0 auto; }}
  h1 {{ margin: 0 0 8px; font-size: 24px; color:#f8fafc; }}
  .sub {{ color:#94a3b8; margin-bottom:20px; font-size:14px; }}
  .cards {{ display:grid; grid-template-columns: repeat(4, 1fr); gap:14px; margin-bottom:20px; }}
  .card {{ background:#111827; border:1px solid #1e293b; border-radius:12px; padding:16px; }}
  .card .lbl {{ color:#94a3b8; font-size:12px; text-transform:uppercase; }}
  .card .val {{ font-size:22px; font-weight:700; margin-top:6px; color:#38bdf8; }}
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
  <h1>TraceTune 高速 PCB 自动等长调优报告 — <code>{board_name}</code></h1>
  <div class="sub">Group: <code>{tuning_summary.group_name}</code> · Non-LINE Lossless Preservation: <b>{lossless_str}</b> · Official Validator: <span class="badge {val_cls}">{val_badge}</span></div>
  <div class="cards">
    <div class="card"><div class="lbl">Skew Before</div><div class="val">{tuning_summary.before_skew_mil:.2f} mil</div></div>
    <div class="card"><div class="lbl">Skew After</div><div class="val" style="color:#4ade80;">{tuning_summary.after_skew_mil:.2f} mil</div></div>
    <div class="card"><div class="lbl">Violations</div><div class="val">{len(before_violations)} &rarr; {len(after_violations)}</div></div>
    <div class="card"><div class="lbl">Target Length</div><div class="val">{tuning_summary.target_length_mil:.2f} mil</div></div>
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
