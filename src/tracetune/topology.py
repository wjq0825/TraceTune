"""Per-net connectivity graph, topology classification (P2P / Fly-by / T-branch), and stub analysis."""

from __future__ import annotations

import math
from collections import defaultdict, deque
from dataclasses import dataclass, field
from typing import Any

from tracetune.codec import EpcbDocument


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
    edges_by_net: dict[str, list[tuple[tuple[int, int, int], tuple[int, int, int], float]]] = defaultdict(list)
    layers_by_net: dict[str, set[int]] = defaultdict(set)
    vias_by_net: dict[str, list[tuple[float, float]]] = defaultdict(list)
    all_nets: set[str] = set()

    for rec in doc.iter_pcb_records("LINE"):
        net = str(rec.body.get("netName") or "")
        if not net:
            continue
        all_nets.add(net)
        lid = int(rec.body.get("layerId", 1))
        x1, y1 = float(rec.body["startX"]), float(rec.body["startY"])
        x2, y2 = float(rec.body["endX"]), float(rec.body["endY"])
        length = math.hypot(x2 - x1, y2 - y1)
        u = _pt_key(x1, y1, lid)
        v = _pt_key(x2, y2, lid)
        if u != v:
            edges_by_net[net].append((u, v, length))
            layers_by_net[net].add(lid)

    for rec in doc.iter_pcb_records("VIA"):
        net = str(rec.body.get("netName") or "")
        if not net:
            continue
        cx = rec.body.get("centerX", rec.body.get("x"))
        cy = rec.body.get("centerY", rec.body.get("y"))
        if cx is not None and cy is not None:
            vias_by_net[net].append((float(cx), float(cy)))
            all_nets.add(net)

    results: dict[str, NetTopologyInfo] = {}
    for net in sorted(all_nets):
        edges = edges_by_net.get(net, [])
        vias = vias_by_net.get(net, [])
        layers = layers_by_net.get(net, set())

        if not edges:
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

        adj: dict[tuple[int, int, int], list[tuple[tuple[int, int, int], float]]] = defaultdict(list)
        nodes_by_xy: dict[tuple[int, int], list[tuple[int, int, int]]] = defaultdict(list)
        for u, v, w in edges:
            adj[u].append((v, w))
            adj[v].append((u, w))
            nodes_by_xy[(u[0], u[1])].append(u)
            nodes_by_xy[(v[0], v[1])].append(v)

        # Bridge layers at via coordinates
        for vx, vy in vias:
            vxy = (round(vx * 10.0), round(vy * 10.0))
            co_nodes = list(dict.fromkeys(nodes_by_xy.get(vxy, [])))
            for i in range(len(co_nodes) - 1):
                adj[co_nodes[i]].append((co_nodes[i + 1], 0.0))
                adj[co_nodes[i + 1]].append((co_nodes[i], 0.0))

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
                while True:
                    nbrs = adj[cur]
                    if len(nbrs) >= 3:
                        hit_branch = True
                        break
                    nxt_list = [(n, w) for n, w in nbrs if n != prev]
                    if not nxt_list:
                        break
                    nxt, w = nxt_list[0]
                    dist += w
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
