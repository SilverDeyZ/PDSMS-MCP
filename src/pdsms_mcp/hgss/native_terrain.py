"""Conservative native tree01 motif editing, no arbitrary mesh surgery.

A verified isolated tree is a native 2x2 forest-floor footprint and one full
64-texel front face anchored at its base; a rear face is not required by
HGSS's original isolated-tree geometry. Non-isolated/merged faces, mixed
floors, overlapping geometry or unknown GX commands fail closed.
"""
from __future__ import annotations

import hashlib
import json
import struct
from dataclasses import dataclass
from typing import Literal

from pdsms_mcp.hgss.nsbmd import NsbmdDocument, GX_CMD_PARAMS, _walk_sbc_commands
from pdsms_mcp.hgss.nsbtx import read_nns_dict
from pdsms_mcp.hgss.smart_grass import Quad, decode_quads, _replace_dl
from pdsms_mcp.models import ErrorCode, PdsmsError

TREE_FACE = {"tree01", "tree01_re"}
TREE_FLOOR = "tree01_un"
LAWNS = {"grass01", "aa_grass01"}
FOREST_WORD = 0x8006
LAWN_WORDS = {0x0400, 0x0000}
Rect = tuple[int, int, int, int]


def fail(msg: str, code: ErrorCode = ErrorCode.MODEL_BACKEND_UNVERIFIED):
    raise PdsmsError(code, msg)


def bounds(q: Quad):
    return tuple((min(v[i] for v in q.vertices), max(v[i] for v in q.vertices)) for i in range(3))


def model_rect(rect: Rect):
    x,z,X,Z=rect
    return (16*x-256,16*z-256,16*(X+1)-256,16*(Z+1)-256)


def half_cells(rect: Rect):
    x,z,X,Z=rect
    return {(i,j) for i in range(2*x,2*(X+1)) for j in range(2*z,2*(Z+1))}


def overlaps_box(a, b):
    """Positive overlap; a zero-width face touching the boundary is conservative."""
    return all((lo < hi2 and hi > lo2) if lo != hi else lo2 <= lo <= hi2
               for (lo,hi),(lo2,hi2) in zip(a,b))


def polygon_intersects(vertices,box):
    """Positive-area intersection in X/Z, including non-axis-aligned triangles."""
    ps=[(v[0],v[2]) for v in vertices]
    def area(points):
        return abs(sum(a[0]*b[1]-b[0]*a[1] for a,b in zip(points,points[1:]+points[:1])))/2 if points else 0
    if area(ps)<1e-8:
        b=tuple((min(p[k] for p in ps),max(p[k] for p in ps)) for k in range(2))
        return overlaps_box(b,box)
    for axis,(lo,hi) in enumerate(box):
        for lim,side in ((lo,1),(hi,-1)):
            if not ps:return False
            new=[]
            for a,b in zip(ps,ps[1:]+ps[:1]):
                ina=(a[axis]-lim)*side>=0;inb=(b[axis]-lim)*side>=0
                if ina:new.append(a)
                if ina!=inb:
                    t=(lim-a[axis])/(b[axis]-a[axis])
                    new.append(tuple(a[k]+t*(b[k]-a[k]) for k in range(2)))
            ps=new
    return area(ps)>1e-8


def xz(q: Quad):
    a,_,c=bounds(q)
    return a,c


def flat(q: Quad):
    y0,y1=bounds(q)[1]
    return y0==y1


def translated(q: Quad, dx: float, dz: float):
    return Quad(tuple((x+dx,y,z+dz,u,v) for x,y,z,u,v in q.vertices),q.normal)


@dataclass
class Selection:
    rect: Rect
    mode: Literal["tree","lawn"]
    floor: dict[int, dict[int, list[Quad]]]
    floor_fragments: dict[int,list[Quad]]
    faces: dict[int, list[int]]
    ground_y: float
    bounds_model: tuple
    digest: str

    def report(self):
        return {"local_rect":self.rect,"mode":self.mode,"ground_y":self.ground_y,
                "bounds_model":self.bounds_model,"selection_digest":self.digest,
                "floor_quads":{str(i):sorted(d) for i,d in self.floor.items()},
                "face_quads":{str(i):v for i,v in self.faces.items()}}


def check_native_model(d: NsbmdDocument) -> None:
    """Prove single identity node, one draw per shape and no GX transforms."""
    raw=d.raw
    if d.n_nodes!=1 or len(read_nns_dict(raw,d.mdl0_offset+8))!=1:
        fail("Native terrain requires a single model and identity node")
    node_off=d.model_offset+64
    nodes=read_nns_dict(raw,node_off)
    if len(nodes)!=1:
        fail("Native terrain node dictionary not verified")
    offset=struct.unpack("<I",nodes[0][1])[0]
    if node_off+offset+4>d.model_offset+d.ofs_sbc or struct.unpack_from("<H",raw,node_off+offset)[0]&7!=7:
        fail("Native terrain node contains nonidentity translation/rotation/scale")
    commands=_walk_sbc_commands(raw[d.model_offset+d.ofs_sbc:d.model_offset+d.ofs_mat])
    if not commands or commands[-1][1]!=1:
        fail("Native terrain SBC has no verified terminator")
    draws=[]
    for _,op,opt,cmd in commands:
        if op==5:draws.append(cmd[1])
        if (op,opt) not in {(0,0),(1,0),(2,0),(4,0),(5,0),(6,1),(11,0),(11,1)}:
            fail("SBC uses an unsupported node/matrix/display-list command")
        if op==2 and cmd[1]!=0 or op==6 and cmd[1:4]!=bytes(3):
            fail("Unexpected native terrain node indices")
    if sorted(draws)!=list(range(d.n_shapes)):
        fail("Native terrain shapes must each be drawn exactly once")
    expected={"tree01":("tree01gs","tree01"),
              "tree01_re":("tree01_re","tree01_re"),
              "tree01_un":("tree01_un","tree01_un"),
              "grass01":("grass01gs","grass01"),"aa_grass01":("grass01gs","grass01")}
    for mat in d.materials:
        if mat.name in expected and (mat.texture_name,mat.palette_name)!=expected[mat.name]:
            fail("Native terrain material has unsupported texture/palette mapping")
    # The generic inspector supports strips/triangles, but ignores matrix
    # commands and can truncate invalid bytecode; check every shape first.
    for sh in d.shapes:
        dl=raw[sh.dl_offset_abs:sh.dl_offset_abs+sh.dl_size];pos=0
        while pos<len(dl):
            if pos+4>len(dl):fail("Truncated native GX command group")
            codes=dl[pos:pos+4];pos+=4
            for code in codes:
                if code not in {0,0x21,0x22,0x23,0x24,0x25,0x26,0x27,0x28,0x40,0x41}:
                    fail("Unsupported native terrain GX state command")
                pos+=4*GX_CMD_PARAMS[code]
                if pos>len(dl):fail("Truncated native GX parameters")

def identical_canopy(data,old:Selection,new:Selection,dx:int,dz:int) -> bool:
    """Only exact identical vertex/UV/normal/material lists may reuse prior overlaps."""
    d=NsbmdDocument.from_bytes(data)
    def geometry(s,dx,dz):
        return sorted((i,translated(decode_quads(d,i)[j],dx,dz).vertices,
                       decode_quads(d,i)[j].normal) for i,js in s.faces.items() for j in js)
    return geometry(old,0,0)==geometry(new,dx,dz)


def inspect_geometry(data: bytes, rect: Rect, mode: Literal["tree","lawn"], ground_y: float,
                     *, chunk_digest: str, allow_lawn_canopy: bool=False) -> Selection:
    x,z,X,Z=rect
    # Proven single-tree (2x2) and adjoining paired native motif (4x2).
    # Floor never spans a chunk; native existing canopies can overhang it.
    if X-x not in (1,3) or Z-z!=1 or not (0<=x<=X<=31 and 0<=z<=Z<=31):
        fail("v0.3 supports native 2x2 single or 4x2 paired motifs in one chunk",ErrorCode.OUT_OF_BOUNDS)
    d=NsbmdDocument.from_bytes(data)
    check_native_model(d)
    loX,loZ,hiX,hiZ=model_rect(rect)
    box=((loX,hiX),(loZ,hiZ))
    cells=half_cells(rect)
    floor_materials={TREE_FLOOR} if mode=="tree" else LAWNS
    selected_floor={}; fragments={}; all_coverage=set(); face_candidates=[]
    other_faces=[]
    for s in d.shapes:
        # First inspect coordinates independently, to avoid rewriting unrelated
        # triangles/unknown GX state. Refuse if its geometry intersects target.
        coords=d.decode_shape_quads(s.index)
        relevant=[]
        for j,p in enumerate(coords):
            if not p:continue
            if polygon_intersects(p,box):relevant.append(j)
        if s.material_name in TREE_FACE:
            qs=decode_quads(d,s.index)
            for j,q in enumerate(qs):
                ys=[v[1] for v in q.vertices];min_y=min(ys)
                low=[v for v in q.vertices if v[1]==min_y]
                if len(low)!=2 or low[0][2]!=low[1][2]:
                    if j in relevant:fail("Ambiguous native tree face base")
                    continue
                a,b=sorted(v[0] for v in low); bz=low[0][2]
                center=(a+b)/2
                # Select full-period face by ground anchor; native billboard
                # overhangs its 32-wide footprint by 16 on either side.
                if loX<=center<hiX and loZ<=bz<hiZ:
                    face_candidates.append((s.index,j,q,a,b,bz,min_y,s.material_name))
                else:other_faces.append(q)
            continue
        if not relevant:continue
        if s.material_name not in floor_materials:
            fail(f"Unrelated material {s.material_name!r} overlaps terrain footprint")
        qs=decode_quads(d,s.index)
        for j in relevant:
            q=qs[j]
            if not flat(q) or abs(q.y-ground_y)>0.01 or q.normal!=0x0007fc00:
                fail("Floor is not at the verified flat BDHC height/up-normal",ErrorCode.SURFACE_AMBIGUOUS)
            own=q.cells(0)
            # Quad.clipped interpolates UVs affinely; prove the fourth corner
            # follows that same native mapping before authorizing any split.
            ox,_,oz,ou,ov=q.vertices[0]
            hx=next(v for v in q.vertices if v[0]!=ox and v[2]==oz)
            hz=next(v for v in q.vertices if v[0]==ox and v[2]!=oz)
            for px,_,pz,pu,pv in q.vertices:
                tx=(px-ox)/(hx[0]-ox);tz=(pz-oz)/(hz[2]-oz)
                if abs(pu-(ou+tx*(hx[3]-ou)+tz*(hz[3]-ou)))>1e-8 or abs(pv-(ov+tx*(hx[4]-ov)+tz*(hz[4]-ov)))>1e-8:
                    fail("Native floor UV is not affine; cannot safely repair")
            common=own & cells
            if not common:continue
            if all_coverage & common:
                fail("Overlapping native floor geometry")
            all_coverage|=common
            selected_floor.setdefault(s.index,{})[j]=q.clipped(own-common,0)
            fragments.setdefault(s.index,[]).extend(q.clipped(common,0))
    if all_coverage!=cells:
        fail("Native floor does not cover the entire footprint exactly once")
    faces={}
    if mode=="tree":
        def valid_face(info,mat,start,end,umin,umax,basez):
            _,_,q,a,b,bz,y,name=info
            us={v[3] for v in q.vertices};vs={v[4] for v in q.vertices}
            return (name==mat and a==start and b==end and bz==basez and y==ground_y
                    and us=={float(umin),float(umax)} and vs=={0.0,64.0}
                    and bounds(q)[1][1]-y==49.34375 and q.normal==0x18b51800
                    and all((v[0] in (a,b) and (v[1]==y and v[2]==bz and v[4]==64 or
                             v[1]!=y and abs(v[2]-(bz-40.765625))<=0.016 and v[4]==0))
                            for v in q.vertices))
        if X-x==1:
            if len(face_candidates)!=1 or not valid_face(face_candidates[0],
                    "tree01",loX-16,hiX+16,0,64,hiZ-6):
                fail("Native single tree is partial, rotated, merged or otherwise unverified")
        else:
            expected=[("tree01",loX-16,loX+24,0,40,hiZ-6),
                      ("tree01",loX+40,hiX+16,24,64,hiZ-6),
                      ("tree01_re",loX+24,loX+40,24,40,hiZ-6)]
            if len(face_candidates)!=3 or any(sum(valid_face(q,*e) for q in face_candidates)!=1 for e in expected):
                fail("Native paired tree requires complete left/right caps and rear filler at exact UV periods")
        for i,j,q,*_ in face_candidates:faces.setdefault(i,[]).append(j)
        footprint_bounds=tuple((min(bounds(q)[k][0] for _,_,q,*_ in face_candidates),
                                max(bounds(q)[k][1] for _,_,q,*_ in face_candidates)) for k in range(3))
    else:
        if face_candidates or (not allow_lawn_canopy and any(overlaps_box(xz(o),box) for o in other_faces)):
            fail("Native lawn donor/destination intersects tree canopy")
        footprint_bounds=((loX,hiX),(ground_y,ground_y),(loZ,hiZ))
    payload={"chunk":chunk_digest,"rect":rect,"mode":mode,"floor":{str(i):sorted(v) for i,v in selected_floor.items()},
             "faces":faces,"ground_y":ground_y}
    digest=hashlib.sha256(json.dumps(payload,sort_keys=True,separators=(",",":")).encode()).hexdigest()
    return Selection(rect,mode,selected_floor,fragments,faces,ground_y,footprint_bounds,digest)


def apply_geometry(data: bytes, target: Selection, donor: Selection,
                   *, operation: Literal["remove","move","replace"],
                   lawn_donor: Selection | None=None, retained_side: Literal["left","right"] | None=None) -> tuple[bytes,list[int]]:
    """Native material preserving remove, move or same-family replacement.

    The donor remains untouched except when it is a move destination, in
    which case source and destination floor patches are exchanged.
    """
    if target.mode!="tree" or donor.mode != ("tree" if operation=="replace" else "lawn"):
        fail("Invalid terrain motif/source-donor pairing",ErrorCode.INVALID_OPERATION)
    narrowing=lawn_donor is not None or retained_side is not None
    if narrowing:
        if (operation!="replace" or lawn_donor is None or retained_side not in ("left","right")
            or target.rect[2]-target.rect[0]!=3 or donor.rect[2]-donor.rect[0]!=1
            or lawn_donor.mode!="lawn" or lawn_donor.rect[2]-lawn_donor.rect[0]!=1
            or lawn_donor.ground_y!=target.ground_y
            or half_cells(lawn_donor.rect)&(half_cells(target.rect)|half_cells(donor.rect))):
            fail("Narrowing requires one complete pair, separate single-tree and lawn donors",ErrorCode.INVALID_OPERATION)
    elif ((target.rect[2]-target.rect[0],target.rect[3]-target.rect[1]) !=
            (donor.rect[2]-donor.rect[0],donor.rect[3]-donor.rect[1])):
        fail("Terrain motif and donor footprint dimensions must match",ErrorCode.INVALID_OPERATION)
    if target.ground_y!=donor.ground_y or half_cells(target.rect)&half_cells(donor.rect):
        fail("Motif and donor must be disjoint and share a flat elevation",ErrorCode.SURFACE_AMBIGUOUS)
    d=NsbmdDocument.from_bytes(data)
    dx=(target.rect[0]-donor.rect[0])*16;dz=(target.rect[1]-donor.rect[1])*16
    # Preserve material/shape IDs and exact per-vertex UV when translating.
    removals={}; additions={}
    def cut(s:Selection):
        for i,qs in s.floor.items():
            removals.setdefault(i,{}).update(qs)
        for i,qs in s.faces.items():
            removals.setdefault(i,{}).update({j:[] for j in qs})
    def paste(s:Selection,dx:int,dz:int):
        for i,qs in s.floor_fragments.items():
            additions.setdefault(i,[]).extend(translated(q,dx,dz) for q in qs)
        for i,ids in s.faces.items():
            qs=decode_quads(d,i)
            additions.setdefault(i,[]).extend(translated(qs[j],dx,dz) for j in ids)
    def check_new_canopy(source, dx, dz, removed):
        new_bounds=tuple((p+shift,q+shift) for (p,q),shift in zip(source.bounds_model,(dx,0,dz)))
        if any(lo < -256 or hi > 256 for lo,hi in (new_bounds[0],new_bounds[2])):
            fail("Translated canopy crosses chunk seam",ErrorCode.OUT_OF_BOUNDS)
        box=(new_bounds[0],new_bounds[2])
        for shape in d.shapes:
            if shape.material_name in TREE_FACE:
                for j,q in enumerate(decode_quads(d,shape.index)):
                    if j not in removed.faces.get(shape.index,[]) and overlaps_box(xz(q),box):
                        fail("Translated canopy would overlap another tree")
            else:
                for p in d.decode_shape_quads(shape.index):
                    if p and max(v[1] for v in p)>source.ground_y+0.01 and polygon_intersects(p,box):
                        fail("Translated canopy would overlap unrelated raised mesh")
    cut(target)
    if narrowing:
        dx+=(2*16 if retained_side=="right" else 0)
        paste(donor,dx,dz)
        lx=target.rect[0]+(0 if retained_side=="right" else 2)
        paste(lawn_donor,(lx-lawn_donor.rect[0])*16,(target.rect[1]-lawn_donor.rect[1])*16)
        check_new_canopy(donor,dx,dz,target)
    else:
        paste(donor,dx,dz)
        if operation=="move":
            cut(donor);paste(target,-dx,-dz)
            check_new_canopy(target,-dx,-dz,target)
        elif operation=="replace" and not identical_canopy(data,target,donor,dx,dz):
            check_new_canopy(donor,dx,dz,target)
    changed=sorted(set(removals)|set(additions))
    out=data
    for i in changed:
        old=decode_quads(NsbmdDocument.from_bytes(out),i)
        new=[]
        for j,q in enumerate(old):new.extend(removals.get(i,{}).get(j,[q]))
        new.extend(additions.get(i,[]))
        out=_replace_dl(out,i,len(old),new)
    nd=NsbmdDocument.from_bytes(out)
    for a,b in zip(d.shapes,nd.shapes):
        if a.index not in changed and data[a.dl_offset_abs:a.dl_offset_abs+a.dl_size]!=out[b.dl_offset_abs:b.dl_offset_abs+b.dl_size]:
            fail("Unrelated display-list bytes changed")
    return out,changed
