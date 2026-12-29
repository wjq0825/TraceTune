"""Lightweight SVG visualizer for .epcb2 traces, arcs, pads, vias, planes, outlines, and violations."""

from __future__ import annotations

import html
import json
import math
from pathlib import Path
from typing import Any

from tracetune.codec import EpcbDocument
from tracetune.constraints import ConstraintViolation
from tracetune.geometry import parse_complex_polygon_rings, parse_poly_path_vertices

# Official JLCEDA Pro ELayerCode mapping: 1=Top, 2=Bottom, 11=Outline, 12=Multi, 15..18=Inner1..Inner4
LAYER_COLORS = {
    1: "#E53935",   # Top copper (red)
    2: "#1E88E5",   # Bottom copper (blue)
    11: "#FDD835",  # Board outline (yellow)
    12: "#F59E0B",  # Multi-layer (amber/gold)
    15: "#43A047",  # Inner1 (green)
    16: "#FB8C00",  # Inner2 (orange)
    17: "#AB47BC",  # Inner3 (purple)
    18: "#26C6DA",  # Inner4 (cyan)
}

LAYER_TOP = 1
LAYER_BOTTOM = 2
LAYER_OUTLINE = 11
LAYER_MULTI = 12


def _esc(value: Any) -> str:
    return html.escape(str(value), quote=True)


def _extract_layer_id_from_keyed_id(rec_id: str, fallback: int = 15) -> int:
    if rec_id.startswith("["):
        try:
            arr = json.loads(rec_id)
            if isinstance(arr, list) and len(arr) >= 2 and isinstance(arr[1], int):
                return int(arr[1])
        except json.JSONDecodeError:
            pass
    return fallback


def _tessellate_pcb_arc(
    x1: float,
    y1: float,
    x2: float,
    y2: float,
    angle_deg: float,
    arc_type: str = "DOT",
) -> list[tuple[float, float]]:
    """Tessellate a JLCEDA TPcbArc into polyline points in PCB coordinates."""
    if abs(angle_deg) < 1e-4 or abs(angle_deg) >= 360.0 - 1e-4:
        return [(x1, y1), (x2, y2)]

    dx = x2 - x1
    dy = y2 - y1
    chord = math.hypot(dx, dy)
    if chord < 1e-6:
        return [(x1, y1), (x2, y2)]

    theta = math.radians(angle_deg)
    mx = 0.5 * (x1 + x2)
    my = 0.5 * (y1 + y2)
    # Left-hand unit normal (CCW 90 deg from chord)
    nx = -dy / chord
    ny = dx / chord

    if abs(abs(angle_deg) - 180.0) < 1e-4:
        d = 0.0
    else:
        tan_half = math.tan(0.5 * theta)
        if abs(tan_half) < 1e-9:
            return [(x1, y1), (x2, y2)]
        d = (0.5 * chord) / tan_half

    cx = mx + d * nx
    cy = my + d * ny
    radius = math.hypot(x1 - cx, y1 - cy)
    if radius < 1e-6 or not math.isfinite(radius):
        return [(x1, y1), (x2, y2)]

    start_a = math.atan2(y1 - cy, x1 - cx)
    steps = max(8, min(72, int(math.ceil(abs(angle_deg) / 6.0))))
    pts: list[tuple[float, float]] = []
    for k in range(steps + 1):
        a = start_a + theta * (k / steps)
        pts.append((cx + radius * math.cos(a), cy + radius * math.sin(a)))
    # Pin exact endpoints
    pts[0] = (x1, y1)
    pts[-1] = (x2, y2)
    return pts


def _collect_transformed_pads(doc: EpcbDocument) -> list[dict[str, Any]]:
    """Collect both standalone PCB PADs and COMPONENT-transformed embedded FOOTPRINT PADs."""
    pads: list[dict[str, Any]] = []

    for rec in doc.iter_pcb_records("PAD"):
        body = rec.body
        cx = body.get("centerX", body.get("x"))
        cy = body.get("centerY", body.get("y"))
        if cx is None or cy is None:
            continue
        pads.append(
            {
                "cx": float(cx),
                "cy": float(cy),
                "angle": float(body.get("padAngle", 0.0)),
                "layer_id": int(body.get("layerId", LAYER_MULTI)),
                "net_name": str(body.get("netName") or ""),
                "num": str(body.get("num") or ""),
                "default_pad": body.get("defaultPad") if isinstance(body.get("defaultPad"), dict) else None,
                "hole": body.get("hole") if isinstance(body.get("hole"), dict) else None,
                "mirrored": False,
            }
        )

    footprints: dict[str, list[tuple[str, dict[str, Any]]]] = {}
    for sec in doc.sections:
        if sec.doc_type.upper() == "FOOTPRINT":
            fp_pads = [(r.id, r.body) for r in sec.records if r.type.upper() == "PAD"]
            if fp_pads:
                footprints[sec.uuid] = fp_pads

    if not footprints:
        return pads

    comp_fp: dict[str, str] = {}
    for rec in doc.iter_pcb_records("ATTR"):
        if rec.body.get("key") == "Footprint" and rec.body.get("parentId") and rec.body.get("value"):
            comp_fp[str(rec.body["parentId"])] = str(rec.body["value"])

    pad_net_map: dict[tuple[str, str], str] = {}
    for rec in doc.iter_pcb_records("PAD_NET"):
        if rec.id.startswith("["):
            try:
                arr = json.loads(rec.id)
                if isinstance(arr, list) and len(arr) >= 4:
                    pad_net_map[(str(arr[1]), str(arr[3]))] = str(rec.body.get("padNet") or "")
            except json.JSONDecodeError:
                pass

    for comp in doc.iter_pcb_records("COMPONENT"):
        fp_uuid = comp_fp.get(comp.id)
        if not fp_uuid or fp_uuid not in footprints:
            continue
        cx = float(comp.body.get("x", 0.0))
        cy = float(comp.body.get("y", 0.0))
        comp_angle = float(comp.body.get("angle", 0.0))
        comp_layer = int(comp.body.get("layerId", LAYER_TOP))
        layer_repl = comp.body.get("layerIdReplacements")
        if not isinstance(layer_repl, dict):
            layer_repl = {}
        rad = math.radians(comp_angle)
        cos_a, sin_a = math.cos(rad), math.sin(rad)

        for local_id, pb in footprints[fp_uuid]:
            lx = float(pb.get("centerX", 0.0))
            ly = float(pb.get("centerY", 0.0))
            mirrored = comp_layer == LAYER_BOTTOM
            if mirrored:
                ly = -ly
            bx = cx + lx * cos_a - ly * sin_a
            by = cy + lx * sin_a + ly * cos_a

            pad_layer_raw = int(pb.get("layerId", LAYER_TOP))
            repl = layer_repl.get(str(pad_layer_raw), layer_repl.get(pad_layer_raw))
            if isinstance(repl, int):
                board_layer = repl
            elif pad_layer_raw == LAYER_MULTI:
                board_layer = LAYER_MULTI
            elif mirrored and pad_layer_raw == LAYER_TOP:
                board_layer = LAYER_BOTTOM
            elif mirrored and pad_layer_raw == LAYER_BOTTOM:
                board_layer = LAYER_TOP
            else:
                board_layer = pad_layer_raw

            pad_ang = float(pb.get("padAngle", 0.0))
            world_ang = comp_angle + (-pad_ang if mirrored else pad_ang)
            net = pad_net_map.get((comp.id, local_id), str(pb.get("netName") or ""))
            pads.append(
                {
                    "cx": bx,
                    "cy": by,
                    "angle": world_ang,
                    "layer_id": board_layer,
                    "net_name": net,
                    "num": str(pb.get("num") or ""),
                    "default_pad": pb.get("defaultPad") if isinstance(pb.get("defaultPad"), dict) else None,
                    "hole": pb.get("hole") if isinstance(pb.get("hole"), dict) else None,
                    "mirrored": mirrored,
                }
            )

    return pads


def _pad_extent(pad: dict[str, Any]) -> float:
    dp = pad.get("default_pad")
    if isinstance(dp, dict):
        w = dp.get("width")
        h = dp.get("height")
        if isinstance(w, (int, float)) and isinstance(h, (int, float)):
            return 0.5 * math.hypot(float(w), float(h))
    hole = pad.get("hole")
    if isinstance(hole, dict):
        d = hole.get("diameter", hole.get("width"))
        if isinstance(d, (int, float)):
            return 0.6 * float(d)
    return 15.0


def _collect_planes_and_slots(
    doc: EpcbDocument,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Collect copper planes (POUR, LAYER_FILL, FILL, closed ref POLY) and board cutouts (FILL L12)."""
    planes: list[dict[str, Any]] = []
    slots: list[dict[str, Any]] = []

    for rec in doc.iter_pcb_records("POUR"):
        rings = parse_complex_polygon_rings(rec.body.get("path"))
        if not rings:
            continue
        planes.append(
            {
                "kind": "POUR",
                "layer_id": int(rec.body.get("layerId", 15)),
                "net_name": str(rec.body.get("netName") or ""),
                "name": str(rec.body.get("name") or rec.id),
                "rings": rings,
            }
        )

    for rec in doc.iter_pcb_records("LAYER_FILL"):
        default_lid = _extract_layer_id_from_keyed_id(rec.id, fallback=15)
        fills = rec.body.get("fill")
        if not isinstance(fills, list):
            continue
        for idx, item in enumerate(fills):
            if not isinstance(item, dict):
                continue
            rings = parse_complex_polygon_rings(item.get("path"))
            if not rings:
                continue
            planes.append(
                {
                    "kind": "LAYER_FILL",
                    "layer_id": int(item.get("layerId", default_lid)),
                    "net_name": str(item.get("netName") or ""),
                    "name": str(item.get("id") or f"{rec.id}#{idx}"),
                    "rings": rings,
                }
            )

    for rec in doc.iter_pcb_records("FILL"):
        lid = int(rec.body.get("layerId", LAYER_TOP))
        rings = parse_complex_polygon_rings(rec.body.get("path"))
        if not rings:
            continue
        entry = {
            "kind": "SLOT" if lid == LAYER_MULTI else "FILL",
            "layer_id": lid,
            "net_name": str(rec.body.get("netName") or ""),
            "name": str(rec.id),
            "rings": rings,
        }
        if lid == LAYER_MULTI:
            slots.append(entry)
        else:
            planes.append(entry)

    # Also render closed reference-plane POLY records (e.g. Case 2 split GND planes on Layer 2)
    for rec in doc.iter_pcb_records("POLY"):
        lid = int(rec.body.get("layerId", 0))
        if lid == LAYER_OUTLINE:
            continue
        net_upper = str(rec.body.get("netName") or "").upper()
        if lid not in (2, 15, 16, 17, 18) and "GND" not in net_upper and "PWR" not in net_upper and "VCC" not in net_upper:
            continue
        rings = parse_complex_polygon_rings(rec.body.get("path"))
        if rings and len(rings[0]) >= 3:
            planes.append(
                {
                    "kind": "POLY_PLANE",
                    "layer_id": lid,
                    "net_name": str(rec.body.get("netName") or ""),
                    "name": str(rec.id),
                    "rings": rings,
                }
            )

    return planes, slots


def _collect_board_outlines(doc: EpcbDocument) -> list[list[tuple[float, float]]]:
    """Collect board outlines from BOARD singleton records and POLY records on layer 11."""
    outlines: list[list[tuple[float, float]]] = []
    for rec in doc.iter_pcb_records("BOARD"):
        rings = parse_complex_polygon_rings(rec.body.get("path"))
        if rings and len(rings[0]) >= 2:
            ring = list(rings[0])
            if ring[0] != ring[-1]:
                ring.append(ring[0])
            outlines.append(ring)

    for rec in doc.iter_pcb_records("POLY"):
        if int(rec.body.get("layerId", 0)) != LAYER_OUTLINE:
            continue
        verts = parse_poly_path_vertices(rec.body.get("path", []))
        if len(verts) >= 2:
            outlines.append(verts)

    return outlines


def _rings_to_svg_path_d(
    rings: list[list[tuple[float, float]]],
    ty_fn,
) -> str:
    """Convert outer + inner cutout rings to a single SVG path `d` string for `fill-rule='evenodd'`."""
    cmds: list[str] = []
    for ring in rings:
        if len(ring) < 3:
            continue
        pts = [f"{vx:.2f},{ty_fn(vy):.2f}" for vx, vy in ring]
        cmds.append("M " + " L ".join(pts) + " Z")
    return " ".join(cmds)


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
    arcs = doc.iter_pcb_records("ARC")
    vias = doc.iter_pcb_records("VIA")
    pads = _collect_transformed_pads(doc)
    outlines = _collect_board_outlines(doc)
    planes, slots = _collect_planes_and_slots(doc)
    regions = [
        r
        for r in doc.iter_pcb_records("REGION")
        if str(r.body.get("regionType", "")).upper() == "PROHIBIT"
    ]

    arc_polylines: list[tuple[Any, list[tuple[float, float]]]] = []
    for rec in arcs:
        pts = _tessellate_pcb_arc(
            float(rec.body["startX"]),
            float(rec.body["startY"]),
            float(rec.body["endX"]),
            float(rec.body["endY"]),
            float(rec.body.get("angle", 0.0)),
            str(rec.body.get("arcType") or "DOT"),
        )
        arc_polylines.append((rec, pts))
        for px, py in pts:
            xs.append(px)
            ys.append(py)

    for r in lines:
        xs.extend([float(r.body["startX"]), float(r.body["endX"])])
        ys.extend([float(r.body["startY"]), float(r.body["endY"])])
    for r in vias:
        cx = r.body.get("centerX", r.body.get("x"))
        cy = r.body.get("centerY", r.body.get("y"))
        if cx is not None and cy is not None:
            xs.append(float(cx))
            ys.append(float(cy))
    for pad in pads:
        ext = _pad_extent(pad)
        xs.extend([pad["cx"] - ext, pad["cx"] + ext])
        ys.extend([pad["cy"] - ext, pad["cy"] + ext])
    for verts in outlines:
        for vx, vy in verts:
            xs.append(vx)
            ys.append(vy)
    for plane in planes + slots:
        for ring in plane["rings"]:
            for vx, vy in ring:
                xs.append(vx)
                ys.append(vy)
    for r in regions:
        for ring in parse_complex_polygon_rings(r.body.get("path")):
            for vx, vy in ring:
                xs.append(vx)
                ys.append(vy)

    if not xs or not ys:
        min_x, max_x, min_y, max_y = 0.0, 1000.0, 0.0, 600.0
    else:
        pad_margin = 40.0
        min_x, max_x = min(xs) - pad_margin, max(xs) + pad_margin
        min_y, max_y = min(ys) - pad_margin, max(ys) + pad_margin

    vb_w = max(100.0, max_x - min_x)
    vb_h = max(100.0, max_y - min_y)

    # Flip Y so visual orientation matches PCB convention
    def ty(y: float) -> float:
        return max_y + min_y - y

    parts: list[str] = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="{min_x:.2f} {min_y:.2f} {vb_w:.2f} {vb_h:.2f}" '
        f'width="1200" height="{int(1200 * vb_h / vb_w)}">',
        f"<title>{_esc(title)}</title>",
        f'<rect x="{min_x:.2f}" y="{min_y:.2f}" width="{vb_w:.2f}" height="{vb_h:.2f}" fill="#0F172A"/>',
    ]

    # 1. Copper Planes (POUR, LAYER_FILL, FILL, reference POLY) with fill-rule="evenodd" to expose voids/splits
    for plane in planes:
        lid = plane["layer_id"]
        color = LAYER_COLORS.get(lid, "#64748B")
        rings = plane["rings"]
        d_str = _rings_to_svg_path_d(rings, ty)
        if not d_str:
            continue
        label = f"{plane['kind']} {plane['name']} (L{lid}, net={plane['net_name'] or 'none'})"
        parts.append(
            f'<path d="{d_str}" fill="{color}" fill-opacity="0.16" fill-rule="evenodd" '
            f'stroke="{color}" stroke-width="1.5" stroke-opacity="0.55">'
            f"<title>{_esc(label)}</title></path>"
        )
        # Highlight inner void/cutout rings so split-plane cutouts are unmistakably visible
        for void_idx, hole_ring in enumerate(rings[1:], start=1):
            if len(hole_ring) < 3:
                continue
            pts_str = " ".join(f"{vx:.2f},{ty(vy):.2f}" for vx, vy in hole_ring)
            void_label = f"Plane Void #{void_idx} in {plane['name']} (L{lid})"
            parts.append(
                f'<polygon points="{pts_str}" fill="#0F172A" fill-opacity="0.55" '
                f'stroke="#F59E0B" stroke-width="2" stroke-dasharray="6,4">'
                f"<title>{_esc(void_label)}</title></polygon>"
            )

    # 2. Board Cutout Slots (FILL on layerId == 12 / MULTI)
    for slot in slots:
        d_str = _rings_to_svg_path_d(slot["rings"], ty)
        if not d_str:
            continue
        slot_title = f"Board Slot/Cutout {slot['name']}"
        parts.append(
            f'<path d="{d_str}" fill="#020617" fill-opacity="0.92" fill-rule="evenodd" '
            f'stroke="#FACC15" stroke-width="2" stroke-dasharray="5,3">'
            f"<title>{_esc(slot_title)}</title></path>"
        )

    # 3. Keepout REGIONs (PROHIBIT TRACK)
    for r in regions:
        rings = parse_complex_polygon_rings(r.body.get("path"))
        if rings:
            d_str = _rings_to_svg_path_d(rings, ty)
            ko_name = str(r.body.get("name") or r.id)
            ko_title = f"Keepout REGION {ko_name}"
            parts.append(
                f'<path d="{d_str}" fill="#F43F5E" fill-opacity="0.18" fill-rule="evenodd" '
                f'stroke="#F43F5E" stroke-width="2" stroke-dasharray="6,4">'
                f"<title>{_esc(ko_title)}</title></path>"
            )

    # 4. Board Outlines (BOARD singleton + POLY layer 11)
    for verts in outlines:
        if len(verts) >= 2:
            pts_str = " ".join(f"{vx:.2f},{ty(vy):.2f}" for vx, vy in verts)
            parts.append(
                f'<polyline points="{pts_str}" fill="none" stroke="#FACC15" stroke-width="3" opacity="0.9"/>'
            )

    hl = highlight_nets or set()

    # 5. Pads (standalone PAD + COMPONENT/FOOTPRINT transformed PADs)
    for pad in pads:
        cx = pad["cx"]
        cy = ty(pad["cy"])
        ang = -float(pad["angle"])  # Negate angle because Y axis is flipped
        lid = pad["layer_id"]
        net = pad["net_name"]
        num = pad["num"]
        if net and net in hl:
            fill_col, stroke_col = "#22D3EE", "#0E7490"
        elif lid == LAYER_MULTI:
            fill_col, stroke_col = "#F59E0B", "#92400E"
        elif lid == LAYER_BOTTOM:
            fill_col, stroke_col = "#60A5FA", "#1E40AF"
        else:
            fill_col, stroke_col = "#F87171", "#991B1B"

        pad_label = f"Pad {num or '?'} (L{lid}, net={net or 'none'})"
        tf = f' transform="rotate({ang:.2f} {cx:.2f} {cy:.2f})"' if abs(ang) > 1e-3 else ""
        dp = pad.get("default_pad")
        rendered_shape = False
        if isinstance(dp, dict):
            ptype = str(dp.get("padType") or "ELLIPSE").upper()
            if ptype == "ELLIPSE":
                w = max(2.0, float(dp.get("width", 20.0)))
                h = max(2.0, float(dp.get("height", w)))
                parts.append(
                    f'<ellipse cx="{cx:.2f}" cy="{cy:.2f}" rx="{w * 0.5:.2f}" ry="{h * 0.5:.2f}"'
                    f'{tf} fill="{fill_col}" fill-opacity="0.88" stroke="{stroke_col}" stroke-width="1">'
                    f"<title>{_esc(pad_label)}</title></ellipse>"
                )
                rendered_shape = True
            elif ptype in ("RECT", "OVAL"):
                w = max(2.0, float(dp.get("width", 20.0)))
                h = max(2.0, float(dp.get("height", w)))
                rad = 0.5 * min(w, h) if ptype == "OVAL" else max(0.0, float(dp.get("radius", 0.0)))
                parts.append(
                    f'<rect x="{cx - w * 0.5:.2f}" y="{cy - h * 0.5:.2f}" width="{w:.2f}" height="{h:.2f}" '
                    f'rx="{rad:.2f}" ry="{rad:.2f}"{tf} fill="{fill_col}" fill-opacity="0.88" '
                    f'stroke="{stroke_col}" stroke-width="1">'
                    f"<title>{_esc(pad_label)}</title></rect>"
                )
                rendered_shape = True
            elif ptype == "POLYGON" and isinstance(dp.get("path"), list):
                p_verts = parse_poly_path_vertices(dp["path"])
                if len(p_verts) >= 3:
                    rad_a = math.radians(float(pad["angle"]))
                    ca, sa = math.cos(rad_a), math.sin(rad_a)
                    mir = -1.0 if pad.get("mirrored") else 1.0
                    world_pts = []
                    for vx, vy in p_verts:
                        lvy = vy * mir
                        wx = pad["cx"] + vx * ca - lvy * sa
                        wy = pad["cy"] + vx * sa + lvy * ca
                        world_pts.append(f"{wx:.2f},{ty(wy):.2f}")
                    parts.append(
                        f'<polygon points="{" ".join(world_pts)}" fill="{fill_col}" fill-opacity="0.88" '
                        f'stroke="{stroke_col}" stroke-width="1"><title>{_esc(pad_label)}</title></polygon>'
                    )
                    rendered_shape = True

        if not rendered_shape:
            r_fb = _pad_extent(pad)
            parts.append(
                f'<circle cx="{cx:.2f}" cy="{cy:.2f}" r="{r_fb:.2f}" '
                f'fill="{fill_col}" fill-opacity="0.88" stroke="{stroke_col}" stroke-width="1">'
                f"<title>{_esc(pad_label)}</title></circle>"
            )

        hole = pad.get("hole")
        if isinstance(hole, dict) and str(hole.get("holeType") or "NONE").upper() != "NONE":
            htype = str(hole.get("holeType") or "CIRCLE").upper()
            if htype == "SLOT" and isinstance(hole.get("width"), (int, float)) and isinstance(hole.get("height"), (int, float)):
                hw = float(hole["width"])
                hh = float(hole["height"])
                hrad = 0.5 * min(hw, hh)
                parts.append(
                    f'<rect x="{cx - hw * 0.5:.2f}" y="{cy - hh * 0.5:.2f}" width="{hw:.2f}" height="{hh:.2f}" '
                    f'rx="{hrad:.2f}" ry="{hrad:.2f}"{tf} fill="#0F172A"/>'
                )
            else:
                hd = hole.get("diameter", hole.get("width"))
                if isinstance(hd, (int, float)) and float(hd) > 0:
                    parts.append(
                        f'<circle cx="{cx:.2f}" cy="{cy:.2f}" r="{float(hd) * 0.5:.2f}" fill="#0F172A"/>'
                    )

    # 6. Traces (LINE + ARC)
    for r in lines:
        net = str(r.body.get("netName") or "")
        lid = int(r.body.get("layerId", 1))
        w = max(2.0, float(r.body.get("width", 5.0)))
        color = "#22D3EE" if net in hl else LAYER_COLORS.get(lid, "#94A3B8")
        trace_title = f"{net or 'unassigned'} (L{lid}, W={w:.1f} mil)"
        parts.append(
            f'<line x1="{float(r.body["startX"]):.2f}" y1="{ty(float(r.body["startY"])):.2f}" '
            f'x2="{float(r.body["endX"]):.2f}" y2="{ty(float(r.body["endY"])):.2f}" '
            f'stroke="{color}" stroke-width="{w:.2f}" stroke-linecap="round">'
            f"<title>{_esc(trace_title)}</title></line>"
        )

    for r, pts in arc_polylines:
        if len(pts) < 2:
            continue
        net = str(r.body.get("netName") or "")
        lid = int(r.body.get("layerId", 1))
        w = max(2.0, float(r.body.get("width", 5.0)))
        color = "#22D3EE" if net in hl else LAYER_COLORS.get(lid, "#94A3B8")
        pts_str = " ".join(f"{px:.2f},{ty(py):.2f}" for px, py in pts)
        arc_title = f"ARC {net or 'unassigned'} (L{lid}, W={w:.1f} mil)"
        parts.append(
            f'<polyline points="{pts_str}" fill="none" stroke="{color}" '
            f'stroke-width="{w:.2f}" stroke-linecap="round" stroke-linejoin="round">'
            f"<title>{_esc(arc_title)}</title></polyline>"
        )

    # 7. Vias
    for r in vias:
        cx = r.body.get("centerX", r.body.get("x"))
        cy = r.body.get("centerY", r.body.get("y"))
        if cx is None or cy is None:
            continue
        diam = float(r.body.get("viaDiameter", r.body.get("diameter", r.body.get("outerDiameter", 24.0))))
        hole = float(r.body.get("holeDiameter", diam * 0.5))
        net = str(r.body.get("netName") or "")
        via_title = f"VIA ({net or 'unassigned'})"
        parts.append(
            f'<circle cx="{float(cx):.2f}" cy="{ty(float(cy)):.2f}" r="{diam * 0.5:.2f}" '
            f'fill="#CBD5E1" stroke="#475569" stroke-width="1">'
            f"<title>{_esc(via_title)}</title></circle>"
        )
        parts.append(
            f'<circle cx="{float(cx):.2f}" cy="{ty(float(cy)):.2f}" r="{hole * 0.5:.2f}" fill="#0F172A"/>'
        )

    # 8. Violation markers
    for v in violations or []:
        if v.x is not None and v.y is not None:
            v_title = f"[{v.severity}] {v.rule}: {v.message}"
            parts.append(
                f'<circle cx="{v.x:.2f}" cy="{ty(v.y):.2f}" r="14" fill="none" '
                f'stroke="#F43F5E" stroke-width="3" stroke-dasharray="5,3">'
                f"<title>{_esc(v_title)}</title></circle>"
            )

    parts.append("</svg>")
    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("\n".join(parts) + "\n", encoding="utf-8")
    return out
