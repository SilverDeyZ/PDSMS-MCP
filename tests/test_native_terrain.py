"""Source-only synthetic native motif geometry, transaction and safety tests."""
from pathlib import Path
import pytest
from pydantic import ValidationError

from pdsms_mcp.edit.engine import EditEngine
from pdsms_mcp.edit.native_terrain import inspect_world
from pdsms_mcp.edit.operations import RectRegion
from pdsms_mcp.hgss.land import LandChunk
from pdsms_mcp.hgss.nsbmd import NsbmdDocument
from pdsms_mcp.hgss.smart_grass import decode_quads
from pdsms_mcp.models import MapRef,PdsmsError,ErrorCode
from pdsms_mcp.world.index import WorldIndex
from tests.synthetic_rom import build_synthetic_hgss_rom

M=MapRef(header_id=33,matrix_id=0)
def rect(x,z,w=2):
    return RectRegion(x_min=x,z_min=z,x_max=x+w-1,z_max=z+1)
S=rect(37,20); D=rect(37,7); T=rect(52,7); L=rect(58,7); P=rect(50,20,4); LP=rect(54,14,4)

@pytest.fixture
def env(tmp_path):
    p=build_synthetic_hgss_rom(tmp_path/"native.nds",native_terrain=True)
    w=WorldIndex.open_rom(str(p),project_alias="native",workspace_root=str(tmp_path/"ws"))
    return p,w,EditEngine(w)

def ref(w,r,mode,ov=None):
    info=inspect_world(w,M,r,mode,overrides=ov)
    return {"region":r.model_dump(),"selection_digest":info["selection_digest"]}

def words(r,old,new):
    return [{"world_x":x,"world_z":z,"expected_old_word":old,"new_word":new}
            for x in range(r.x_min,r.x_max+1) for z in range(r.z_min,r.z_max+1)]

def op(w,kind,target=S,donor=D,*,ov=None):
    result={"op":kind+"_terrain_motif","map_ref":M.model_dump(),
            "target":ref(w,target,"tree",ov),"donor":ref(w,donor,"tree" if kind=="replace" else "lawn",ov)}
    result["permissions"]=words(target,0x8006,0x8006 if kind=="replace" else 0x0400)
    if kind=="move":result["permissions"]+=words(donor,0x0400,0x8006)
    return result

def start(w,e):
    return e.begin_edit(base_revision=w.rom.sha256,title="native terrain")["tx_id"]

@pytest.mark.parametrize("kind,target,donor",[
    ("remove",S,D),("move",S,D),("replace",S,T),("remove",P,LP)])
def test_native_motif_transactions(env,kind,target,donor):
    p,w,e=env; original=p.read_bytes(); tx=start(w,e)
    response=e.stage_ops(tx_id=tx,expected_tx_revision=0,idempotency_key="edit",operations=[op(w,kind,target,donor)])
    assert response["modified_chunks"]==[1]
    ov=e.get_staged_overrides(tx); old=w.get_chunk(1); new=LandChunk.from_bytes(1,ov[1])
    assert old.bdhc_raw==new.bdhc_raw and old.buildings_raw==new.buildings_raw
    b=NsbmdDocument.from_bytes(old.nsbmd_raw); a=NsbmdDocument.from_bytes(new.nsbmd_raw)
    assert b.shapes[-1].material_name=="ground"
    assert old.nsbmd_raw[b.shapes[-1].dl_offset_abs:b.shapes[-1].dl_offset_abs+b.shapes[-1].dl_size]==new.nsbmd_raw[a.shapes[-1].dl_offset_abs:a.shapes[-1].dl_offset_abs+a.shapes[-1].dl_size]
    assert inspect_world(w,M,target,"tree" if kind=="replace" else "lawn",overrides=ov)["complete"]
    if kind=="move":assert inspect_world(w,M,donor,"tree",overrides=ov)["complete"]
    assert e.validate_tx(tx_id=tx,expected_tx_revision=1).geometry_valid
    e.undo(tx_id=tx,expected_tx_revision=1)
    assert e.get_staged_overrides(tx)=={} and p.read_bytes()==original

def test_pair_narrowing(env):
    _,w,e=env; tx=start(w,e)
    p={"op":"replace_terrain_motif","map_ref":M.model_dump(),"target":ref(w,P,"tree"),
       "donor":ref(w,T,"tree"),"lawn_donor":ref(w,L,"lawn"),"retained_side":"right",
       "permissions":words(rect(50,20),0x8006,0x0400)+words(rect(52,20),0x8006,0x8006)}
    e.stage_ops(tx_id=tx,expected_tx_revision=0,idempotency_key="narrow",operations=[p])
    ov=e.get_staged_overrides(tx)
    assert inspect_world(w,M,rect(52,20),"tree",overrides=ov)["complete"]
    after=LandChunk.from_bytes(1,ov[1]); doc=NsbmdDocument.from_bytes(after.nsbmd_raw)
    assert len(decode_quads(doc,1))==0 # entire rear filler removed, never clipped
    assert after.parse_permissions().get(18,20)==0x0400
    assert after.parse_permissions().get(20,20)==0x8006

def test_refusals_are_atomic(env):
    _,w,e=env; tx=start(w,e)
    for region in (rect(38,20),rect(37,20,3),rect(31,20)):
        with pytest.raises(PdsmsError):inspect_world(w,M,region,"tree")
    for variant in ("stale","wrongword","missing"):
        p=op(w,"remove")
        if variant=="stale":p["target"]["selection_digest"]="0"*64
        elif variant=="wrongword":p["permissions"][0]["new_word"]=0x0002
        else:p["permissions"].pop()
        with pytest.raises((PdsmsError,ValidationError)):
            e.stage_ops(tx_id=tx,expected_tx_revision=0,idempotency_key=variant,operations=[p])
        assert e.get_staged_overrides(tx)=={}
    e.stage_ops(tx_id=tx,expected_tx_revision=0,idempotency_key="good",operations=[op(w,"remove")])
    # Same chunk changed, remaining motif is geometrically valid but digest stale.
    with pytest.raises(PdsmsError) as err:
        e.stage_ops(tx_id=tx,expected_tx_revision=1,idempotency_key="stale2",operations=[op(w,"remove",T,L)])
    assert err.value.code==ErrorCode.VALIDATION_STALE


import os
R9=os.environ.get("PDSMS_TERRAIN_ROM_PATH")
real=pytest.mark.skipif(not R9 or not Path(R9).is_file(),reason="Requires read-only pkHG-Re R9 ROM")

@real
@pytest.mark.parametrize("kind,target,donor",[
    ("remove",rect(620,404),rect(631,402)),
    ("move",rect(620,404),rect(631,403)),
    ("replace",rect(620,404),rect(614,390))])
def test_real_route29_native_motif(kind,target,donor,tmp_path):
    w=WorldIndex.open_rom(R9,project_alias="native-real",workspace_root=str(tmp_path/"ws"))
    e=EditEngine(w);tx=start(w,e)
    old=w.get_chunk(2)
    response=e.stage_ops(tx_id=tx,expected_tx_revision=0,idempotency_key=kind,operations=[op(w,kind,target,donor)])
    assert response["modified_chunks"]==[2]
    new=LandChunk.from_bytes(2,e.get_staged_overrides(tx)[2])
    assert new.bdhc_raw==old.bdhc_raw and new.buildings_raw==old.buildings_raw
    b=NsbmdDocument.from_bytes(old.nsbmd_raw);a=NsbmdDocument.from_bytes(new.nsbmd_raw)
    touched=response["diagnostics"][0]["mesh_edit"]["shape_indices"]
    assert set(touched)==({0,1,4} if kind!="replace" else {0,1})
    for x,y in zip(b.shapes,a.shapes):
        if x.index not in touched:
            assert old.nsbmd_raw[x.dl_offset_abs:x.dl_offset_abs+x.dl_size]==new.nsbmd_raw[y.dl_offset_abs:y.dl_offset_abs+y.dl_size]
    val=e.validate_tx(tx_id=tx,expected_tx_revision=1)
    assert val.geometry_valid and val.playable_ready
    if e.java_worker.available:assert val.checks["java_nds4j_oracle"]["2"]["ok"]
    e.undo(tx_id=tx,expected_tx_revision=1)
    assert not e.get_staged_overrides(tx)

@real
def test_violet_native_pair_inspection(tmp_path):
    w=WorldIndex.open_rom(R9,project_alias="native-real",workspace_root=str(tmp_path/"ws"))
    m=MapRef(header_id=73,matrix_id=0)
    # Chunk 22 is the northern portion of the actual Violet City reference.
    _,mx,mz,_=w.land_references[22][0]
    r=rect(mx*32+21,mz*32+30,4)
    info=inspect_world(w,m,r,"tree")
    assert info["face_quads"]=={"15":[21,22],"16":[62]}
    assert info["floor_quads"]=={"1":[13]}
    # Selecting one half of this native pair must never clip a canopy.
    with pytest.raises(PdsmsError):inspect_world(w,m,rect(r.x_min,r.z_min),"tree")
