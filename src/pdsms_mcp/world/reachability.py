"""Directional HGSS topology & reachability analyzer (ledges, Rock Climb, Surf, badges, warps)."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from typing import Any

from pdsms_mcp.hgss.permissions import LEDGE_DIRECTIONS, decode_permission_word
from pdsms_mcp.models import MapRef
from pdsms_mcp.profiles.hgss import get_badge_ruleset
from pdsms_mcp.world.index import WorldIndex, world_to_local


@dataclass
class ReachabilityResult:
    map_header_id: int
    ruleset: str
    badges: list[str]
    walkable_tile_count: int
    component_count: int
    largest_component_size: int
    warp_reachability: dict[str, bool] = field(default_factory=dict)
    npc_reachability: dict[str, bool] = field(default_factory=dict)
    exit_edges_connected: dict[str, int] = field(default_factory=dict)
    unmodeled_notes: list[str] = field(default_factory=list)
    # Only populated for strict terrain preflight; not included in public reports.
    component_labels: dict[tuple[int,int],int] = field(default_factory=dict)
    strong_component_labels: dict[tuple[int,int],int] = field(default_factory=dict)


def _unlocked_hms(ruleset_name: str, badges: set[str]) -> set[str]:
    rs = get_badge_ruleset(ruleset_name)
    reqs: dict[str, str] = rs["hm_requirements"]
    return {hm for hm, badge in reqs.items() if badge in badges}


def analyze_map_reachability(
    world: WorldIndex,
    map_ref: MapRef,
    *,
    badges: list[str] | None = None,
    ruleset: str | None = None,
    overrides: dict[int, bytes] | None = None,
    preserve_static_objects: bool = False,
) -> ReachabilityResult:
    """Build a directed graph over the map's tiles respecting ledges, Surf, Rock Climb, and BDHC height steps."""
    rs_name = ruleset or world.ruleset
    badge_list = list(badges or [])
    hms = _unlocked_hms(rs_name, set(badge_list))

    hdr = world.get_header(map_ref.header_id)
    mat = world.get_matrix(hdr.matrix_id)
    cells = mat.cells_for_header(hdr.header_id)
    ev = world.get_events(hdr.events_bank)

    # Static tile info cache within map
    tile_perm: dict[tuple[int, int], int] = {}
    tile_heights: dict[tuple[int, int], list[float]] = {}
    npc_static: set[tuple[int, int]] = set()
    for o in ev.object_events:
        # Stationary NPCs occupy their tile; moving NPCs are noted separately
        if o.x_range == 0 and o.z_range == 0:
            npc_static.add((o.x, o.z))

    for mx, mz, lid in cells:
        chunk = world.get_chunk(lid, overrides=overrides)
        grid = chunk.parse_permissions()
        bdhc = world.get_bdhc(lid, overrides=overrides)
        alt = mat.get_altitude(mx, mz)
        for lz in range(32):
            for lx in range(32):
                wx, wz = mx * 32 + lx, mz * 32 + lz
                tile_perm[(wx, wz)] = grid.get(lx, lz)
                cands = bdhc.query_candidates(lx, lz, matrix_altitude_tiles=alt)
                tile_heights[(wx, wz)] = [c.height_model for c in cands]

    def can_stand_on(wx: int, wz: int) -> bool:
        if preserve_static_objects and (wx,wz) in npc_static:
            return False
        word = tile_perm.get((wx, wz))
        if word is None:
            return False
        dec = decode_permission_word(word)
        if dec.behavior_byte in LEDGE_DIRECTIONS:
            return False  # cannot stand on ledge; jumped over directionally
        if dec.behavior_byte in (0x4B, 0x4C):
            return "rock_climb" in hms
        if dec.surfable:
            if dec.behavior_byte == 0x11 and "whirlpool" not in hms:
                return False
            if dec.behavior_byte == 0x13 and "waterfall" not in hms:
                return False
            return "surf" in hms
        return not dec.solid

    walkable = {pt for pt in tile_perm if can_stand_on(*pt)}

    def neighbors(wx: int, wz: int) -> list[tuple[int, int]]:
        out: list[tuple[int, int]] = []
        src_hs = tile_heights.get((wx, wz), [])
        for dx, dz in ((1, 0), (-1, 0), (0, 1), (0, -1)):
            nx, nz = wx + dx, wz + dz
            word = tile_perm.get((nx, nz))
            if word is None:
                continue
            dec = decode_permission_word(word)
            # Directional ledge jump (1-way over ledge onto landing tile!)
            if dec.behavior_byte in LEDGE_DIRECTIONS:
                ldx, ldz = LEDGE_DIRECTIONS[dec.behavior_byte]
                if (dx, dz) == (ldx, ldz):
                    land_x, land_z = nx + ldx, nz + ldz
                    if (land_x, land_z) in walkable:
                        out.append((land_x, land_z))
                continue
            if (nx, nz) not in walkable:
                continue
            dst_hs = tile_heights.get((nx, nz), [])
            # Height continuity check: require at least one height pair within 16 model units (1 tile step)
            # unless Rock Climb tile
            if dec.behavior_byte not in (0x4B, 0x4C) and src_hs and dst_hs:
                if not any(abs(a - b) <= 16.5 for a in src_hs for b in dst_hs):
                    continue
            out.append((nx, nz))
        return out

    # Compute weakly connected reachability from seeds (warps + chunk border entries + largest component)
    adj: dict[tuple[int, int], list[tuple[int, int]]] = {pt: neighbors(*pt) for pt in walkable}
    undir_visited: set[tuple[int, int]] = set()
    components: list[set[tuple[int, int]]] = []
    # Build undirected adjacency for component counting, plus directed BFS from primary seed
    rev_adj: dict[tuple[int, int], list[tuple[int, int]]] = {pt: [] for pt in walkable}
    for u, vs in adj.items():
        for v in vs:
            rev_adj[v].append(u)

    for pt in walkable:
        if pt in undir_visited:
            continue
        comp: set[tuple[int, int]] = set()
        q = deque([pt])
        undir_visited.add(pt)
        while q:
            cur = q.popleft()
            comp.add(cur)
            for nb in adj[cur] + rev_adj[cur]:
                if nb not in undir_visited:
                    undir_visited.add(nb)
                    q.append(nb)
        components.append(comp)

    components.sort(key=len, reverse=True)
    largest = components[0] if components else set()

    # Directed BFS from an anchor in the largest component (prefer first walkable warp or first tile)
    seed: tuple[int, int] | None = None
    for w in ev.warp_events:
        if (w.x, w.z) in largest:
            seed = (w.x, w.z)
            break
    if seed is None and largest:
        seed = min(largest)

    dir_reachable: set[tuple[int, int]] = set()
    if seed is not None:
        q = deque([seed])
        dir_reachable.add(seed)
        while q:
            cur = q.popleft()
            for nb in adj[cur]:
                if nb not in dir_reachable:
                    dir_reachable.add(nb)
                    q.append(nb)

    warp_reach: dict[str, bool] = {}
    for idx, w in enumerate(ev.warp_events):
        key = f"warp_{idx}@({w.x},{w.z})->hdr_{w.dest_header}"
        # Warp is reachable if its tile or any cardinal neighbor is in directed reachable set
        ok = (w.x, w.z) in dir_reachable or any(
            (w.x + dx, w.z + dz) in dir_reachable for dx, dz in ((1, 0), (-1, 0), (0, 1), (0, -1))
        )
        warp_reach[key] = ok

    npc_reach: dict[str, bool] = {}
    for o in ev.object_events:
        key = f"npc_{o.event_id}@({o.x},{o.z})"
        ok = any((o.x + dx, o.z + dz) in dir_reachable for dx, dz in ((0, 0), (1, 0), (-1, 0), (0, 1), (0, -1)))
        npc_reach[key] = ok

    # Count reachable map perimeter exit tiles by cardinal direction
    if cells:
        min_x = min(mx for mx, _, _ in cells) * 32
        max_x = (max(mx for mx, _, _ in cells) + 1) * 32 - 1
        min_z = min(mz for _, mz, _ in cells) * 32
        max_z = (max(mz for _, mz, _ in cells) + 1) * 32 - 1
        exits = {
            "north": sum(1 for x, z in dir_reachable if z == min_z),
            "south": sum(1 for x, z in dir_reachable if z == max_z),
            "west": sum(1 for x, z in dir_reachable if x == min_x),
            "east": sum(1 for x, z in dir_reachable if x == max_x),
        }
    else:
        exits = {"north": 0, "south": 0, "west": 0, "east": 0}

    notes = [
        "Static directed graph accounts for permissions, 1-way ledges, BDHC height continuity, "
        "Surf/Whirlpool/Waterfall/Rock Climb under configured badge ruleset.",
        "Dynamic story flags, Cut/Rock Smash script objects, and script warps remain UNKNOWN without in-game QA.",
    ]

    # Strict native-terrain preflight also preserves one-way boundaries.
    # Iterative Kosaraju avoids recursion limits on full outdoor maps.
    strong_labels={}
    if preserve_static_objects:
        visited=set();finished=[]
        for seed0 in sorted(walkable):
            if seed0 in visited:continue
            visited.add(seed0);stack=[(seed0,iter(adj[seed0]))]
            while stack:
                node,children=stack[-1]
                try:nxt=next(children)
                except StopIteration:
                    finished.append(node);stack.pop();continue
                if nxt not in visited:
                    visited.add(nxt);stack.append((nxt,iter(adj[nxt])))
        scc=0
        for seed0 in reversed(finished):
            if seed0 in strong_labels:continue
            strong_labels[seed0]=scc;stack=[seed0]
            while stack:
                for nxt in rev_adj[stack.pop()]:
                    if nxt not in strong_labels:
                        strong_labels[nxt]=scc;stack.append(nxt)
            scc+=1

    return ReachabilityResult(
        map_header_id=hdr.header_id,
        ruleset=rs_name,
        badges=badge_list,
        walkable_tile_count=len(walkable),
        component_count=len(components),
        largest_component_size=len(largest),
        warp_reachability=warp_reach,
        npc_reachability=npc_reach,
        exit_edges_connected=exits,
        unmodeled_notes=notes,
        component_labels={p:i for i,c in enumerate(components) for p in c} if preserve_static_objects else {},
        strong_component_labels=strong_labels,
    )
