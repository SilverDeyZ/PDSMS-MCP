"""World-aware terrain selection and preflight. All writes remain transactional."""
from __future__ import annotations

import hashlib
import json
from math import floor,ceil

from pdsms_mcp.edit.operations import RectRegion, NativeTerrainOp, expand_region_cells
from pdsms_mcp.hgss.native_terrain import (
    inspect_geometry, apply_geometry, identical_canopy, FOREST_WORD, LAWN_WORDS, fail
)
from pdsms_mcp.models import ErrorCode, MapRef
from pdsms_mcp.world.index import world_to_local
from pdsms_mcp.world.reachability import analyze_map_reachability


def world_selection(world, mref: MapRef, region: RectRegion, mode: str, *, overrides=None, allow_lawn_canopy=False):
    cells=expand_region_cells(region)
    hdr=world.get_header(mref.header_id)
    if mref.matrix_id is not None and mref.matrix_id!=hdr.matrix_id:
        fail("Terrain map/matrix reference mismatch",ErrorCode.INVALID_OPERATION)
    mat=world.get_matrix(hdr.matrix_id)
    indices=[world_to_local(x,z) for x,z in cells]
    chunks={(mx,mz) for mx,mz,_,_ in indices}
    if len(chunks)!=1:
        fail("Terrain motif cannot cross chunk boundaries",ErrorCode.OUT_OF_BOUNDS)
    mx,mz=next(iter(chunks));lid=mat.get_land_id(mx,mz)
    if (mx,mz,lid) not in mat.cells_for_header(hdr.header_id):
        fail("Terrain motif outside map header",ErrorCode.OUT_OF_BOUNDS)
    if len(world.land_references.get(lid,[]))!=1:
        fail("Native terrain editing requires an unshared chunk",ErrorCode.SHARED_RESOURCE)
    chunk=world.get_chunk(lid,overrides=overrides)
    if chunk.read_only:fail("Chunk is read-only",ErrorCode.READ_ONLY_CHUNK)
    grid=chunk.parse_permissions()
    ev=world.get_events(hdr.events_bank)
    reserved={(w.x,w.z) for w in ev.warp_events}|{(bg.x,bg.z) for bg in ev.bg_events}
    reserved|={pt for obj in ev.object_events for pt in obj.movement_tiles()}
    reserved|={(ce.x+dx,ce.z+dz) for ce in ev.coord_events for dx in range(ce.w) for dz in range(ce.h)}
    props={b.local_tile_approx for b in chunk.parse_buildings()}
    bdhc=chunk.parse_bdhc(); heights=set();words={}
    for (wx,wz),(_,_,lx,lz) in zip(cells,indices):
        if (wx,wz) in reserved or (lx,lz) in props:
            fail(f"Terrain overlaps event/prop at {(wx,wz)}",ErrorCode.FOOTPRINT_OCCUPIED)
        word=grid.get(lx,lz)
        words[(wx,wz)]=word
        if (mode=="tree" and word!=FOREST_WORD) or (mode=="lawn" and word not in LAWN_WORDS):
            fail(f"Terrain/permission mismatch at {(wx,wz)}: {word:#06x}",ErrorCode.GEOMETRY_PERM_MISMATCH)
        candidates=bdhc.query_candidates(lx,lz,matrix_altitude_tiles=mat.get_altitude(mx,mz))
        if len(candidates)!=1 or candidates[0].slope_deg>0.1:
            fail("Terrain requires one flat BDHC surface",ErrorCode.SURFACE_AMBIGUOUS)
        heights.add(candidates[0].height_model)
    if len(heights)!=1:fail("Terrain crosses elevations",ErrorCode.SURFACE_AMBIGUOUS)
    rect=(region.x_min%32,region.z_min%32,region.x_max%32,region.z_max%32)
    selection=inspect_geometry(chunk.nsbmd_raw,rect,mode,next(iter(heights)),chunk_digest=chunk.sha256(),allow_lawn_canopy=allow_lawn_canopy)
    selection.digest=hashlib.sha256(json.dumps([world.rom.sha256,hdr.header_id,hdr.matrix_id,lid,
        region.model_dump(),selection.digest],sort_keys=True,separators=(",",":")).encode()).hexdigest()
    return lid,chunk,selection,words


def inspect_world(world,mref,region,mode,*,overrides=None):
    lid,chunk,s,words=world_selection(world,mref,region,mode,overrides=overrides)
    return {"family":"tree01","land_id":lid,"chunk_sha256":chunk.sha256(),
            "world_region":region.model_dump(),"complete":True,
            "permission_words":[{"world_x":x,"world_z":z,"word":v} for (x,z),v in sorted(words.items())],
            **s.report()}


def stage_native_terrain(world,op:NativeTerrainOp,staged_chunks):
    kind=op.op.split("_")[0]
    lid,chunk,target,old=world_selection(world,op.map_ref,op.target.region,"tree",overrides=staged_chunks)
    dlid,_,donor,dwords=world_selection(world,op.map_ref,op.donor.region,
          "tree" if kind=="replace" else "lawn",overrides=staged_chunks)
    if lid!=dlid:fail("Terrain source/donor must be in same unshared chunk",ErrorCode.OUT_OF_BOUNDS)
    if target.digest!=op.target.selection_digest or donor.digest!=op.donor.selection_digest:
        fail("Terrain selection digest is stale; inspect current staged revision",ErrorCode.VALIDATION_STALE)
    # Permission values must be exact transforms of the actual donor mask,
    # not arbitrary paint; include unchanged words for replace.
    def shift(words,src,dst):
        dx=dst.x_min-src.x_min;dz=dst.z_min-src.z_min
        return {(x+dx,z+dz):v for (x,z),v in words.items()}
    narrowing=op.lawn_donor is not None or op.retained_side is not None
    lawn=None;retained=None;cleared=None
    if narrowing:
        if kind!="replace" or op.lawn_donor is None or op.retained_side is None:
            fail("Narrowing requires replace, retained_side and lawn_donor",ErrorCode.INVALID_OPERATION)
        llid,_,lawn,lwords=world_selection(world,op.map_ref,op.lawn_donor.region,"lawn",overrides=staged_chunks)
        if llid!=lid or lawn.digest!=op.lawn_donor.selection_digest:
            fail("Lawn selection is stale or incompatible",ErrorCode.VALIDATION_STALE)
        r=op.target.region
        if r.x_max-r.x_min!=3 or op.donor.region.x_max-op.donor.region.x_min!=1 or op.lawn_donor.region.x_max-op.lawn_donor.region.x_min!=1:
            fail("Narrowing requires 4x2 target and two native 2x2 donors",ErrorCode.INVALID_OPERATION)
        left=RectRegion(x_min=r.x_min,z_min=r.z_min,x_max=r.x_min+1,z_max=r.z_max)
        right=RectRegion(x_min=r.x_min+2,z_min=r.z_min,x_max=r.x_max,z_max=r.z_max)
        retained,cleared=(right,left) if op.retained_side=="right" else (left,right)
    if not narrowing and len(old)!=len(dwords):
        fail("Terrain source and donor dimensions differ",ErrorCode.INVALID_OPERATION)
    expected=old.copy()
    wanted=shift(dwords,op.donor.region,op.target.region)
    if narrowing:
        wanted=shift(dwords,op.donor.region,retained)
        wanted.update(shift(lwords,op.lawn_donor.region,cleared))
    if kind=="move":
        expected.update(dwords)
        wanted.update(shift(old,op.target.region,op.donor.region))
    submitted={(c.world_x,c.world_z):(c.expected_old_word,c.new_word) for c in op.permissions}
    if len(submitted)!=len(op.permissions) or submitted!={p:(expected[p],wanted[p]) for p in expected}:
        fail("Provide exactly every affected footprint tile with expected old and donor-derived new permission",ErrorCode.GEOMETRY_PERM_MISMATCH)
    same_canopy=(kind=="replace" and not narrowing and identical_canopy(chunk.nsbmd_raw,target,donor,
                   (op.target.region.x_min-op.donor.region.x_min)*16,
                   (op.target.region.z_min-op.donor.region.z_min)*16))
    if kind in ("move","replace") and not same_canopy:
        moving=target if kind=="move" else donor
        dest=op.donor.region if kind=="move" else (retained if narrowing else op.target.region)
        src=op.target.region if kind=="move" else op.donor.region
        dx=(dest.x_min-src.x_min)*16;dz=(dest.z_min-src.z_min)*16
        mx,mz,_,_=world_to_local(dest.x_min,dest.z_min)
        b=moving.bounds_model
        canopy={(mx*32+x,mz*32+z) for x in range(floor((b[0][0]+dx+256)/16),ceil((b[0][1]+dx+256)/16))
              for z in range(floor((b[2][0]+dz+256)/16),ceil((b[2][1]+dz+256)/16))}
        hdr=world.get_header(op.map_ref.header_id);ev=world.get_events(hdr.events_bank)
        reserved={(w.x,w.z) for w in ev.warp_events}|{(bg.x,bg.z) for bg in ev.bg_events}
        reserved|={pt for obj in ev.object_events for pt in obj.movement_tiles()}
        reserved|={(ce.x+i,ce.z+j) for ce in ev.coord_events for i in range(ce.w) for j in range(ce.h)}
        props={(mx*32+x,mz*32+z) for x,z in (b.local_tile_approx for b in chunk.parse_buildings())}
        if canopy & (reserved|props):
            fail("New tree canopy overlaps event/prop beyond its floor",ErrorCode.FOOTPRINT_OCCUPIED)
    out,shapes=apply_geometry(chunk.nsbmd_raw,target,donor,operation=kind,lawn_donor=lawn,retained_side=op.retained_side)
    new=chunk.clone();new.set_nsbmd(out)
    grid=new.parse_permissions()
    for (x,z),v in wanted.items():grid.set(x%32,z%32,v)
    new.set_permissions(grid)
    if new.bdhc_raw!=chunk.bdhc_raw or new.buildings_raw!=chunk.buildings_raw:
        fail("Native terrain changed an unrelated section")
    # Recheck resulting footprint geometry and mask using the normal selector.
    new_overrides={**staged_chunks,lid:new.to_bytes()}
    if narrowing:
        world_selection(world,op.map_ref,retained,"tree",overrides=new_overrides)
        world_selection(world,op.map_ref,cleared,"lawn",overrides=new_overrides,allow_lawn_canopy=True)
    else:
        world_selection(world,op.map_ref,op.target.region,"tree" if kind=="replace" else "lawn",overrides=new_overrides)
    if kind=="move":
        world_selection(world,op.map_ref,op.donor.region,"tree",overrides=new_overrides)
    # Reject merges of previously separate components with fixed event objects
    # conservatively blocked (including Rock Smash/Cut; no assumptions about
    # dynamic story flags). Also reject newly reachable map exits/warps.
    for badges in ([],["zephyr","hive","plain","fog"]):
        before=analyze_map_reachability(world,op.map_ref,badges=badges,
              overrides=staged_chunks,preserve_static_objects=True)
        after=analyze_map_reachability(world,op.map_ref,badges=badges,
              overrides=new_overrides,preserve_static_objects=True)
        def merged(old_labels,new_labels):
            by_new={}
            for p,i in old_labels.items():
                if p in new_labels:by_new.setdefault(new_labels[p],set()).add(i)
            return any(len(v)>1 for v in by_new.values())
        if (merged(before.component_labels,after.component_labels) or
                merged(before.strong_component_labels,after.strong_component_labels) or
                any(ok and not before.warp_reachability.get(k,False) for k,ok in after.warp_reachability.items()) or
                any(n>before.exit_edges_connected.get(k,0) for k,n in after.exit_edges_connected.items())):
            fail("Native terrain would open an unapproved route/warp or merge blocked components",ErrorCode.REGION_DISCONNECTED)
    return lid,new.to_bytes(),shapes,{"operation":kind,"source":target.report(),"donor":donor.report(),
                                      "shape_indices":shapes,"permissions":len(wanted)}
