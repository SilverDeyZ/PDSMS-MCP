"""Smart Drawing atlas, real-ROM, safety, add/remove, and native seam regression."""
import os
from pathlib import Path

import pytest

from pdsms_mcp.edit.engine import EditEngine
from pdsms_mcp.hgss.land import LandChunk
from pdsms_mcp.hgss.nsbmd import NsbmdDocument
from pdsms_mcp.hgss.smart_grass import CORE, CONTOURS, FAMILY, decode_quads, motif, _half, _halo
from pdsms_mcp.integrations.hg_engine import export_patch_bundle, apply_bundle_to_narc, verify_narc_against_bundle
from pdsms_mcp.integrations.java_worker import Java3dWorker
from pdsms_mcp.models import ErrorCode, MapRef, PdsmsError
from pdsms_mcp.world.index import WorldIndex

ROM_PATH=os.environ.get("PDSMS_ROM_PATH")
real=pytest.mark.skipif(not ROM_PATH or not Path(ROM_PATH).is_file(),reason="Requires read-only HGSS ROM")

@pytest.mark.parametrize("neighbors,wanted",[
    ({(0,-1)},("egrass_u",0,8)),({(0,1)},("egrass_u",0,0)),
    ({(-1,0)},("egrass_v",8,0)),({(1,0)},("egrass_v",0,0)),
    ({(-1,-1)},("egrass_ro",8,8)),({(1,-1)},("egrass_ro",0,8)),
    ({(-1,1)},("egrass_ro",8,0)),({(1,1)},("egrass_ro",0,0)),
    ({(0,-1),(1,0)},("egrass_ri",8,0)),({(0,-1),(-1,0)},("egrass_ri",0,0)),
    ({(0,1),(1,0)},("egrass_ri",8,8)),({(0,1),(-1,0)},("egrass_ri",0,8)),
])
def test_native_atlas_quadrants(neighbors,wanted):
    assert motif(neighbors,0,0)==wanted
    assert motif(neighbors|{(0,0)},0,0) is None

@pytest.fixture
def world(tmp_path):
    return WorldIndex.open_rom(ROM_PATH,project_alias="smart",workspace_root=str(tmp_path/"ws"))

def _op(x,z,X,Z,remove=False,header=67):
    op={"op":"remove_grass" if remove else "place_grass",
        "map_ref":{"header_id":header,"matrix_id":0},
        "region":{"kind":"rect","x_min":x,"z_min":z,"x_max":X,"z_max":Z},"smart_drawing":True}
    if not remove:op["encounter_policy"]="require_handoff"
    return op

def _read(engine,tx,lid):
    return LandChunk.from_bytes(lid,engine.get_staged_overrides(tx)[lid])

def _mask_and_border(chunk,offset=2,y=18.0):
    doc=NsbmdDocument.from_bytes(chunk.nsbmd_raw)
    core=set();border={}
    for s in doc.shapes:
        if s.material_name not in FAMILY:continue
        for q in decode_quads(doc,s.index):
            if q.y!=y:continue
            for cell in q.cells(offset):
                if s.material_name==CORE:
                    assert cell not in core
                    core.add(cell)
                else:
                    assert cell not in border
                    a=q.clipped({cell},offset)[0]
                    border[cell]=(s.material_name,round(min(v[3] for v in a.vertices)%16),round(min(v[4] for v in a.vertices)%16))
    return core,border

@real
def test_native_contours_match_vanilla(world):
    matches=uvmatches=0
    for lid in [1,2,3,8,10,18]:
        doc=NsbmdDocument.from_bytes(world.get_chunk(lid).nsbmd_raw)
        qs=[q for s in doc.shapes if s.material_name==CORE for q in decode_quads(doc,s.index)]
        for y in {q.y for q in qs}:
            mask=set().union(*(q.cells(2) for q in qs if q.y==y))
            for s in doc.shapes:
                if s.material_name not in CONTOURS:continue
                for q in decode_quads(doc,s.index):
                    if q.y!=y:continue
                    for x,z in q.cells(2):
                        if not(1<=x<63 and 1<=z<63):continue
                        exp=motif(mask,x,z)
                        assert exp and exp[0]==s.material_name
                        matches+=1
                        p=q.clipped({(x,z)},2)[0]
                        uv=(round(min(v[3] for v in p.vertices)%16),round(min(v[4] for v in p.vertices)%16))
                        uvmatches+=int(uv==exp[1:])
    # Three native strips are rotated 180 degrees; retain those original
    # orientations when clipping. All class labels and >99% canonical UVs match.
    assert matches>=771
    assert uvmatches/matches>0.99

@real
def test_cherrygrove_smart_rectangle_remove_rejoin_undo(world,tmp_path):
    jw=Java3dWorker(); e=EditEngine(world,java_worker=jw)
    find=world.find_placements(MapRef(header_id=67,matrix_id=0),intent="place_grass",footprint=(3,2),smart_drawing=True)
    assert find["candidates"] and find["candidates"][0]["smart_drawing"]
    assert all(c["region"]["z_max"]!=406 for c in find["candidates"])
    tx=e.begin_edit(base_revision=world.rom.sha256,title="Smart Cherrygrove")["tx_id"]
    # Previous P0.1 location has a tree against its southern border; fail closed.
    with pytest.raises(PdsmsError) as ei:
        e.stage_ops(tx_id=tx,expected_tx_revision=0,idempotency_key="unsafe",operations=[_op(546,405,548,406)])
    assert ei.value.code==ErrorCode.FOOTPRINT_OCCUPIED
    stage=e.stage_ops(tx_id=tx,expected_tx_revision=0,idempotency_key="rect",operations=[_op(546,404,548,405)])
    info=stage["diagnostics"][0]["chunks"][0]["mesh_edit"]
    assert info["contour_quads"]=={"egrass_u":2,"egrass_v":2,"egrass_ro":4,"egrass_ri":0}
    assert len(info["shape_indices"])==4
    with pytest.raises(PdsmsError) as mixed:
        legacy=_op(546,404,546,404,True)
        legacy["smart_drawing"]=False
        e.stage_ops(tx_id=tx,expected_tx_revision=1,idempotency_key="mixed",operations=[legacy])
    assert mixed.value.code==ErrorCode.INVALID_OPERATION
    first=_read(e,tx,5)
    first_hash=first.sha256()
    base=world.get_chunk(5)
    assert first.section_hashes()["bdhc"]==base.section_hashes()["bdhc"]
    old,new=base.parse_permissions(),first.parse_permissions()
    changed={(x,z) for x in range(32) for z in range(32) if old.get(x,z)!=new.get(x,z)}
    assert changed=={(x,z) for x in range(2,5) for z in range(20,22)}
    assert all(new.get(*p)==0x0002 for p in changed)
    mask,border=_mask_and_border(first)
    assert mask==_half(changed)
    assert border=={c:m for c in _halo(mask) if (m:=motif(mask,*c)) is not None}
    v=e.validate_tx(tx_id=tx,expected_tx_revision=1)
    assert v.status=="valid" and v.geometry_valid and not v.playable_ready
    if jw.available:
        proof=v.checks["java_nds4j_oracle"]["5"]
        assert proof["ok"] and proof["untouched_other_meshes"]==20
        assert (proof["orig_verts"],proof["edit_verts"])==(1876,1912)
    bundle=export_patch_bundle(e,tx_id=tx,validation_digest=v.validation_digest)
    import json
    deps=json.loads((Path(bundle["bundle_dir"])/"dependencies.json").read_text())["map_texture_members"]["5"]
    assert deps["map_tileset"]==2 and len(deps["map_tileset_sha256"])==64
    assert {"egrass","egrass_u","egrass_v","egrass_ro"}<=set(deps["required_textures"])
    baseline=tmp_path/"baseline.narc";candidate=tmp_path/"candidate.narc"
    blob=world.rom.read_file("a/0/6/5");baseline.write_bytes(blob);candidate.write_bytes(blob)
    assert apply_bundle_to_narc(bundle["bundle_dir"],candidate)["untouched_members_verified"]==675
    assert apply_bundle_to_narc(bundle["bundle_dir"],candidate)["idempotent_noop"]
    assert verify_narc_against_bundle(bundle["bundle_dir"],candidate,baseline_narc_path=baseline)["ok"]
    # Cut one outer corner into a genuine L, which requires the ri atlas.
    removed=e.stage_ops(tx_id=tx,expected_tx_revision=1,idempotency_key="cut",operations=[_op(548,404,548,404,True)])
    assert removed["diagnostics"][0]["chunks"][0]["contour_quads"]["egrass_ri"]==1
    mask_l,border_l=_mask_and_border(_read(e,tx,5))
    assert mask_l==mask-_half({(4,20)})
    assert border_l=={c:m for c in _halo(mask_l) if (m:=motif(mask_l,*c)) is not None}
    assert e.validate_tx(tx_id=tx,expected_tx_revision=2).status=="valid"
    e.stage_ops(tx_id=tx,expected_tx_revision=2,idempotency_key="rejoin",operations=[_op(548,404,548,404)])
    assert _mask_and_border(_read(e,tx,5))==(mask,border)
    assert e.validate_tx(tx_id=tx,expected_tx_revision=3).status=="valid"
    e.undo(tx_id=tx,expected_tx_revision=3)
    e.undo(tx_id=tx,expected_tx_revision=4)
    assert _read(e,tx,5).sha256()==first_hash
    # Drawing over existing grass is a geometry-idempotent brush stroke.
    repeated=e.stage_ops(tx_id=tx,expected_tx_revision=5,idempotency_key="paintagain",operations=[_op(546,404,548,405)])
    assert repeated["diagnostics"][0]["chunks"][0]["mesh_edit"]["noop"]
    assert _read(e,tx,5).sha256()==first_hash
    # Entire patch removal deletes all visual quads and grass permissions.
    e.stage_ops(tx_id=tx,expected_tx_revision=6,idempotency_key="removeall",operations=[_op(546,404,548,405,True)])
    assert _mask_and_border(_read(e,tx,5))==(set(),{})
    assert _read(e,tx,5).permissions_raw==base.permissions_raw
    final=e.validate_tx(tx_id=tx,expected_tx_revision=7)
    assert final.status=="valid" and final.playable_ready and not final.playability_blockers

@real
def test_route29_smart_native_join_preserves_unrelated_geometry(world):
    e=EditEngine(world,java_worker=Java3dWorker())
    tx=e.begin_edit(base_revision=world.rom.sha256,title="Route 29 native seam")["tx_id"]
    base=world.get_chunk(2);old,border=_mask_and_border(base)
    tile=(2,8);dirty=_halo(_half({tile}))
    stage=e.stage_ops(tx_id=tx,expected_tx_revision=0,idempotency_key="join",operations=[_op(610,392,610,392,header=33)])
    assert stage["diagnostics"][0]["chunks"][0]["mesh_edit"]["shape_indices"]
    new,nb=_mask_and_border(_read(e,tx,2))
    assert new==old|_half({tile})
    assert {c:m for c,m in border.items() if c not in dirty}=={c:m for c,m in nb.items() if c not in dirty}
    assert {c:m for c,m in nb.items() if c in dirty}=={c:m for c in dirty if (m:=motif(new,*c)) is not None}
    v=e.validate_tx(tx_id=tx,expected_tx_revision=1)
    assert v.status=="valid" and v.playable_ready
    if e.java_worker.available:
        assert v.checks["java_nds4j_oracle"]["2"]["unexpected_changed_meshes"]==0
    e.stage_ops(tx_id=tx,expected_tx_revision=1,idempotency_key="unjoin",operations=[_op(610,392,610,392,True,header=33)])
    restored,rb=_mask_and_border(_read(e,tx,2))
    assert restored==old
    assert {c:m for c,m in rb.items() if c not in dirty}=={c:m for c,m in border.items() if c not in dirty}
    assert {c:m for c,m in rb.items() if c in dirty}=={c:m for c in dirty if (m:=motif(old,*c)) is not None}
    # Stock Route 29 lacks this one outer corner; Smart Drawing fills it.
    assert {c for c in set(rb)|set(border) if rb.get(c)!=border.get(c)}=={(6,17)}
    assert e.validate_tx(tx_id=tx,expected_tx_revision=2).status=="valid"
