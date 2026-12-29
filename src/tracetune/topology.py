"""Per-net connectivity graph, topology classification (P2P / Fly-by / T-branch), and stub analysis.

Supports:
- LINE and ARC trace edges (exact arc lengths)
- VIA layer bridging, including mid-segment VIA intersections
- Standalone PAD & COMPONENT footprint PAD connectivity bridges (both multi-layer & SMD)
"""

from __future__ import annotations

import math
from collections import defaultdict, deque
from dataclasses import dataclass, field
from typing import Any

from tracetune.analyzer import compute_arc_length
from tracetune.codec import EpcbDocument
from tracetune.geometry import (
    LAYER_MULTI,
    extract_component_pads,
    point_to_segment_distance,
)


@dataclass
class NetTopologyInfo:
    net_name: str
    topology: str  # "POINT_TO_POINT" | "FLY_BY" | "T_BRANCH" | "DISCONNECTED" | "EMPTY"
    connected_components: int
    branch_nodes: int
    via_count: int
    layer_count: int
    max_stub_mil: float
    stub_locations: list[tuple[float, float, int, float]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "net_name": self.net_name,
            "topology": self.topology,
            "connected_components": self.connected_components,
            "branch_nodes": self.branch_nodes,
            "via_count": self.via_count,
            "layer_count": self.layer_count,
            "max_stub_mil": round(self.max_stub_mil, 3),
            "stub_count": len(self.stub_locations),
        }


def _pt_key(x: float, y: float, layer_id: int) -> tuple[int, int, int]:
    # Quantize to 0.1 mil grid so floating-point endpoint matches are exact
    return (round(x * 10.0), round(y * 10.0), layer_id)


def analyze_net_topologies(doc: EpcbDocument) -> dict[str, NetTopologyInfo]:
    """Build per-net geometric connectivity graphs and classify P2P / Fly-by / T-branch topologies."""
    # Raw linear segments: (x1, y1, x2, y2, lid, width, length)
    lines_by_net: dict[str, list[tuple[float, float, float, float, int, float, float]]] = defaultdict(list)
    arcs_by_net: dict[str, list[tuple[tuple[int, int, int], tuple[int, int, int], float]]] = defaultdict(list)
    layers_by_net: dict[str, set[int]] = defaultdict(set)
    vias_by_net: dict[str, list[tuple[float, float, float]]] = defaultdict(list)
    pads_by_net: dict[str, list[tuple[float, float, int, float]]] = defaultdict(list)
    all_nets: set[str] = set()

    for rec in doc.iter_pcb_records("LINE"):
        net = str(rec.body.get("netName") or "")
        if not net:
            continue
        all_nets.add(net)
        lid = int(rec.body.get("layerId", 1))
        x1, y1 = float(rec.body["startX"]), float(rec.body["startY"])
        x2, y2 = float(rec.body["endX"]), float(rec.body["endY"])
        w = float(rec.body.get("width", 5.0))
        length = math.hypot(x2 - x1, y2 - y1)
        if _pt_key(x1, y1, lid) != _pt_key(x2, y2, lid):
            lines_by_net[net].append((x1, y1, x2, y2, lid, w, length))
            layers_by_net[net].add(lid)

    for rec in doc.iter_pcb_records("ARC"):
        net = str(rec.body.get("netName") or "")
        if not net:
            continue
        all_nets.add(net)
        lid = int(rec.body.get("layerId", 1))
        x1, y1 = float(rec.body["startX"]), float(rec.body["startY"])
        x2, y2 = float(rec.body["endX"]), float(rec.body["endY"])
        arc_len = compute_arc_length(x1, y1, x2, y2, float(rec.body.get("angle", 0.0)))
        u = _pt_key(x1, y1, lid)
        v = _pt_key(x2, y2, lid)
        if u != v:
            arcs_by_net[net].append((u, v, arc_len))
            layers_by_net[net].add(lid)

    for rec in doc.iter_pcb_records("VIA"):
        net = str(rec.body.get("netName") or "")
        if not net:
            continue
        cx = rec.body.get("centerX", rec.body.get("x"))
        cy = rec.body.get("centerY", rec.body.get("y"))
        if cx is not None and cy is not None:
            diam = float(rec.body.get("viaDiameter", rec.body.get("diameter", 24.0)))
            vias_by_net[net].append((float(cx), float(cy), diam * 0.5))
            all_nets.add(net)

    for rec in doc.iter_pcb_records("PAD"):
        net = str(rec.body.get("netName") or "")
        if not net:
            continue
        cx = rec.body.get("centerX", rec.body.get("x"))
        cy = rec.body.get("centerY", rec.body.get("y"))
        if cx is not None and cy is not None:
            lid_raw = int(rec.body.get("layerId", LAYER_MULTI))
            lid = 0 if lid_raw == LAYER_MULTI else lid_raw
            dp = rec.body.get("defaultPad") or {}
            rad = 0.5 * max(float(dp.get("width", 20.0) or 20.0), float(dp.get("height", 20.0) or 20.0))
            pads_by_net[net].append((float(cx), float(cy), lid, rad))
            all_nets.add(net)

    for p in extract_component_pads(doc):
        net = p["net_name"]
        if not net:
            continue
        pads_by_net[net].append((p["cx"], p["cy"], p["layer_id"], max(p["half_w"], p["half_h"], p["radius"])))
        all_nets.add(net)

    results: dict[str, NetTopologyInfo] = {}
    for net in sorted(all_nets):
        raw_lines = lines_by_net.get(net, [])
        raw_arcs = arcs_by_net.get(net, [])
        vias = vias_by_net.get(net, [])
        pads = pads_by_net.get(net, [])
        layers = layers_by_net.get(net, set())

        if not raw_lines and not raw_arcs:
            results[net] = NetTopologyInfo(
                net_name=net,
                topology="EMPTY",
                connected_components=0,
                branch_nodes=0,
                via_count=len(vias),
                layer_count=len(layers),
                max_stub_mil=0.0,
            )
            continue

        # Collect mid-segment split points from same-net VIAs and PADs
        # For each LINE segment, split at any same-net VIA or matching-layer PAD lying on the segment
        edges: list[tuple[tuple[int, int, int], tuple[int, int, int], float]] = list(raw_arcs)
        for x1, y1, x2, y2, lid, w, length in raw_lines:
            dx, dy = x2 - x1, y2 - y1
            len_sq = dx * dx + dy * dy
            splits: list[tuple[float, tuple[int, int, int]]] = []
            if len_sq > 1e-9:
                # Check vias
                for vx, vy, vr in vias:
                    tol = max(1.5, 0.5 * w + 0.5 * vr)
                    if point_to_segment_distance(vx, vy, x1, y1, x2, y2) <= tol:
                        t = ((vx - x1) * dx + (vy - y1) * dy) / len_sq
                        if 1e-4 < t < 1.0 - 1e-4:
                            splits.append((t, _pt_key(vx, vy, lid)))
                # Check pads on same layer or multi-layer
                for px, py, plid, prad in pads:
                    if plid != 0 and plid != lid:
                        continue
                    tol = max(1.5, 0.5 * w + 0.5 * prad)
                    if point_to_segment_distance(px, py, x1, y1, x2, y2) <= tol:
                        t = ((px - x1) * dx + (py - y1) * dy) / len_sq
                        if 1e-4 < t < 1.0 - 1e-4:
                            splits.append((t, _pt_key(px, py, lid)))

            u = _pt_key(x1, y1, lid)
            v = _pt_key(x2, y2, lid)
            if not splits:
                edges.append((u, v, length))
            else:
                splits.sort(key=lambda item: item[0])
                chain = [(0.0, u)] + splits + [(1.0, v)]
                for k in range(len(chain) - 1):
                    t0, n0 = chain[k]
                    t1, n1 = chain[k + 1]
                    if n0 != n1:
                        edges.append((n0, n1, max(0.0, (t1 - t0) * length)))

        adj: dict[tuple[int, int, int], list[tuple[tuple[int, int, int], float]]] = defaultdict(list)
        nodes_by_xy: dict[tuple[int, int], list[tuple[int, int, int]]] = defaultdict(list)
        all_nodes: set[tuple[int, int, int]] = set()
        for u, v, w in edges:
            adj[u].append((v, w))
            adj[v].append((u, w))
            all_nodes.add(u)
            all_nodes.add(v)
            nodes_by_xy[(u[0], u[1])].append(u)
            nodes_by_xy[(v[0], v[1])].append(v)

        def _add_zero_bridge(a: tuple[int, int, int], b: tuple[int, int, int]) -> None:
            if a == b:
                return
            if not any(nbr == b for nbr, _ in adj[a]):
                adj[a].append((b, 0.0))
                adj[b].append((a, 0.0))

        # Bridge layers at via coordinates (exact + within capture tolerance)
        for vx, vy, vr in vias:
            vxy = (round(vx * 10.0), round(vy * 10.0))
            co_nodes = list(dict.fromkeys(nodes_by_xy.get(vxy, [])))
            if len(co_nodes) < 2:
                cap = max(2.0, vr)
                co_nodes = [
                    nd for nd in all_nodes
                    if math.hypot(nd[0] / 10.0 - vx, nd[1] / 10.0 - vy) <= cap
                ]
            for i in range(len(co_nodes) - 1):
                _add_zero_bridge(co_nodes[i], co_nodes[i + 1])

        # Bridge traces landing on the same PAD (multi-layer through-hole or SMD pad capture)
        for px, py, plid, prad in pads:
            cap = max(2.0, prad + 1.0)
            co_nodes = [
                nd for nd in all_nodes
                if (plid == 0 or nd[2] == plid)
                and math.hypot(nd[0] / 10.0 - px, nd[1] / 10.0 - py) <= cap
            ]
            for i in range(len(co_nodes) - 1):
                _add_zero_bridge(co_nodes[i], co_nodes[i + 1])

        # Connected components via BFS
        visited: set[tuple[int, int, int]] = set()
        components = 0
        for node in adj:
            if node in visited:
                continue
            components += 1
            q = deque([node])
            visited.add(node)
            while q:
                cur = q.popleft()
                for nxt, _ in adj[cur]:
                    if nxt not in visited:
                        visited.add(nxt)
                        q.append(nxt)

        branch_nodes = [n for n, nbrs in adj.items() if len(nbrs) >= 3]
        leaves = [n for n, nbrs in adj.items() if len(nbrs) == 1]

        # Compute stub lengths: distance from each degree-1 leaf to nearest degree>=3 junction
        max_stub = 0.0
        stubs: list[tuple[float, float, int, float]] = []
        if branch_nodes:
            for leaf in leaves:
                cur = leaf
                prev = None
                dist = 0.0
                hit_branch = False
                seen_walk: set[tuple[int, int, int]] = {leaf}
                while True:
                    nbrs = adj[cur]
                    if len(nbrs) >= 3:
                        hit_branch = True
                        break
                    nxt_list = [(n, w) for n, w in nbrs if n != prev and n not in seen_walk]
                    if not nxt_list:
                        break
                    nxt, w = nxt_list[0]
                    dist += w
                    seen_walk.add(nxt)
                    prev, cur = cur, nxt
                if hit_branch and dist > 0.0:
                    stubs.append((leaf[0] / 10.0, leaf[1] / 10.0, leaf[2], dist))
                    if dist > max_stub:
                        max_stub = dist

        # Exclude the two longest main-trunk paths when measuring T-stub reflection risk
        if len(stubs) >= 3:
            stubs_sorted = sorted(stubs, key=lambda s: s[3])
            short_stubs = stubs_sorted[:-2]
            max_stub = max((s[3] for s in short_stubs), default=0.0)
            stubs = short_stubs
        else:
            max_stub = 0.0
            stubs = []

        if components > 1:
            topo = "DISCONNECTED"
        elif len(branch_nodes) >= 2:
            topo = "FLY_BY"
        elif len(branch_nodes) == 1:
            topo = "T_BRANCH"
        else:
            topo = "POINT_TO_POINT"

        results[net] = NetTopologyInfo(
            net_name=net,
            topology=topo,
            connected_components=components,
            branch_nodes=len(branch_nodes),
            via_count=len(vias),
            layer_count=len(layers),
            max_stub_mil=max_stub,
            stub_locations=stubs,
        )

    return results
