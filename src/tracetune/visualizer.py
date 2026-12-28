"""Lightweight SVG visualizer for .epcb2 traces, vias, outlines, and violations."""

from __future__ import annotations

from pathlib import Path

from tracetune.codec import EpcbDocument
from tracetune.constraints import ConstraintViolation
from tracetune.geometry import parse_poly_path_vertices

LAYER_COLORS = {
    1: "#E53935",   # Top copper (red)
    2: "#1E88E5",   # Bottom copper (blue)
    3: "#43A047",   # Inner 1
    4: "#FB8C00",   # Inner 2
    11: "#FDD835",  # Board outline (yellow)
}


def render_epcb2_svg(
    doc: EpcbDocument,
    output_path: str | Path,
    violations: list[ConstraintViolation] | None = None,
    highlight_nets: set[str] | None = None,
    title: str = "TraceTune PCB View",
) -> Path:
    """Render an .epcb2 document to a clean dark-theme SVG file."""
    xs: list[float] = []
    ys: list[float] = []

    lines = doc.iter_pcb_records("LINE")
    vias = doc.iter_pcb_records("VIA")
    polys = [r for r in doc.iter_pcb_records("POLY") if int(r.body.get("layerId", 0)) == 11]

    for r in lines:
        xs.extend([float(r.body["startX"]), float(r.body["endX"])])
        ys.extend([float(r.body["startY"]), float(r.body["endY"])])
    for r in vias:
        cx = r.body.get("centerX", r.body.get("x"))
        cy = r.body.get("centerY", r.body.get("y"))
        if cx is not None and cy is not None:
            xs.append(float(cx))
            ys.append(float(cy))
    for r in polys:
        for vx, vy in parse_poly_path_vertices(r.body.get("path", [])):
            xs.append(vx)
            ys.append(vy)

    if not xs or not ys:
        min_x, max_x, min_y, max_y = 0.0, 1000.0, 0.0, 600.0
    else:
        pad = 40.0
        min_x, max_x = min(xs) - pad, max(xs) + pad
        min_y, max_y = min(ys) - pad, max(ys) + pad

    vb_w = max(100.0, max_x - min_x)
    vb_h = max(100.0, max_y - min_y)

    # Flip Y so visual orientation matches PCB convention
    def ty(y: float) -> float:
        return max_y + min_y - y

    parts: list[str] = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="{min_x:.2f} {min_y:.2f} {vb_w:.2f} {vb_h:.2f}" '
        f'width="1200" height="{int(1200 * vb_h / vb_w)}">',
        f'<title>{title}</title>',
        f'<rect x="{min_x:.2f}" y="{min_y:.2f}" width="{vb_w:.2f}" height="{vb_h:.2f}" fill="#0F172A"/>',
    ]

    # Board outlines
    for r in polys:
        verts = parse_poly_path_vertices(r.body.get("path", []))
        if len(verts) >= 2:
            pts_str = " ".join(f"{vx:.2f},{ty(vy):.2f}" for vx, vy in verts)
            parts.append(
                f'<polyline points="{pts_str}" fill="none" stroke="#FACC15" stroke-width="3" opacity="0.85"/>'
            )

    # Traces
    hl = highlight_nets or set()
    for r in lines:
        net = str(r.body.get("netName") or "")
        lid = int(r.body.get("layerId", 1))
        w = max(2.0, float(r.body.get("width", 5.0)))
        color = "#22D3EE" if net in hl else LAYER_COLORS.get(lid, "#94A3B8")
        parts.append(
            f'<line x1="{float(r.body["startX"]):.2f}" y1="{ty(float(r.body["startY"])):.2f}" '
            f'x2="{float(r.body["endX"]):.2f}" y2="{ty(float(r.body["endY"])):.2f}" '
            f'stroke="{color}" stroke-width="{w:.2f}" stroke-linecap="round"/>'
        )

    # Vias
    for r in vias:
        cx = r.body.get("centerX", r.body.get("x"))
        cy = r.body.get("centerY", r.body.get("y"))
        if cx is None or cy is None:
            continue
        diam = float(r.body.get("viaDiameter", r.body.get("diameter", r.body.get("outerDiameter", 24.0))))
        hole = float(r.body.get("holeDiameter", diam * 0.5))
        parts.append(
            f'<circle cx="{float(cx):.2f}" cy="{ty(float(cy)):.2f}" r="{diam * 0.5:.2f}" '
            f'fill="#CBD5E1" stroke="#475569" stroke-width="1"/>'
        )
        parts.append(
            f'<circle cx="{float(cx):.2f}" cy="{ty(float(cy)):.2f}" r="{hole * 0.5:.2f}" fill="#0F172A"/>'
        )

    # Violation markers
    for v in violations or []:
        if v.x is not None and v.y is not None:
            parts.append(
                f'<circle cx="{v.x:.2f}" cy="{ty(v.y):.2f}" r="14" fill="none" '
                f'stroke="#F43F5E" stroke-width="3" stroke-dasharray="5,3"/>'
            )

    parts.append("</svg>")
    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("\n".join(parts) + "\n", encoding="utf-8")
    return out
