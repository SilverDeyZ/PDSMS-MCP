"""Native HGSS Smart Drawing on an 8-unit half-tile grid.

The four contour atlases and UV orientations were measured against Routes
29/31 on a real HeartGold US ROM. Do not change collision for decorative
half-tiles. Edits affect only the changed tiles and their half-tile halo.
"""
from __future__ import annotations

from dataclasses import dataclass
import struct

from .nsbmd import (
    CANONICAL_HGSS_EGRASS_MAT_DATA, GX_CMD_PARAMS, NsbmdDocument,
    _merge_cells_to_rectangles, _pack_texcoord, _pack_vtx16,
    inject_egrass_material_and_shape, pack_gx_commands,
)
from pdsms_mcp.models import ErrorCode, PdsmsError

CORE = "egrass"
CONTOURS = ("egrass_u", "egrass_v", "egrass_ro", "egrass_ri")
FAMILY = (CORE, *CONTOURS)
UP = 0x0007FC00
# ResMatData texture repeat flags measured on native donor meshes:
# U repeats along X, V along Z, both corners clamp in both axes.
REPEAT = {CORE: 3, "egrass_u": 1, "egrass_v": 2, "egrass_ro": 0, "egrass_ri": 0}

def blocked(msg: str) -> PdsmsError:
    return PdsmsError(ErrorCode.MODEL_BACKEND_UNVERIFIED, msg)

@dataclass(frozen=True)
class Quad:
    # four vertices in their original winding, x/y/z and UV in model units/texels
    vertices: tuple[tuple[float,float,float,float,float], ...]
    normal: int = UP

    @property
    def y(self) -> float:
        ys = {v[1] for v in self.vertices}
        if len(ys) != 1:
            raise blocked("Smart Drawing requires planar grass quads")
        return next(iter(ys))

    def rect(self, offset: int) -> tuple[int,int,int,int]:
        xs = {v[0] for v in self.vertices}
        zs = {v[2] for v in self.vertices}
        if len(xs) != 2 or len(zs) != 2 or len({(v[0],v[2]) for v in self.vertices}) != 4:
            raise blocked("Smart Drawing encountered a non-rectangular grass primitive")
        raw = ((min(xs)+256)/8,(min(zs)+256-offset)/8,
               (max(xs)+256)/8,(max(zs)+256-offset)/8)
        if any(abs(v-round(v)) > 1e-6 for v in raw):
            raise blocked("Smart Drawing encountered off-grid grass geometry")
        x,z,X,Z = map(round,raw)
        return x,z,X-1,Z-1

    def cells(self, offset: int) -> set[tuple[int,int]]:
        x,z,X,Z = self.rect(offset)
        return {(i,j) for i in range(x,X+1) for j in range(z,Z+1)}

    def clipped(self, cells: set[tuple[int,int]], offset: int) -> list[Quad]:
        """Keep full original quad when possible; affine UV interpolation on splits."""
        own=self.cells(offset)
        if own <= cells:
            return [self]
        keep=own & cells
        if not keep:
            return []
        ox,oy,oz,ou,ov=self.vertices[0]
        hx=next(v for v in self.vertices[1:] if v[2]==oz and v[0]!=ox)
        hz=next(v for v in self.vertices[1:] if v[0]==ox and v[2]!=oz)
        du,dv=(hx[3]-ou)/(hx[0]-ox),(hx[4]-ov)/(hx[0]-ox)
        eu,ev=(hz[3]-ou)/(hz[2]-oz),(hz[4]-ov)/(hz[2]-oz)
        result=[]
        for x,z,X,Z in _merge_cells_to_rectangles(sorted(keep)):
            loX,hiX=x*8-256,(X+1)*8-256
            loZ,hiZ=z*8-256+offset,(Z+1)*8-256+offset
            vertices=[]
            # Preserve prior winding, including rotated/reflected UVs.
            for px,py,pz,_,_ in self.vertices:
                xx=loX if px==min(v[0] for v in self.vertices) else hiX
                zz=loZ if pz==min(v[2] for v in self.vertices) else hiZ
                vertices.append((xx,self.y,zz,ou+(xx-ox)*du+(zz-oz)*eu,ov+(xx-ox)*dv+(zz-oz)*ev))
            result.append(Quad(tuple(vertices),self.normal))
        return result

def decode_quads(doc: NsbmdDocument, shape_index: int) -> list[Quad]:
    """Decode native GL_QUADS, preserving every vertex UV and normal.
    Refuse unknown GX commands rather than rewrite unverified data.
    """
    shape=doc.shapes[shape_index]
    raw=doc.raw[shape.dl_offset_abs:shape.dl_offset_abs+shape.dl_size]
    pos=0; attrs=[]; u=v=0.0; normal=UP; active=False
    def s16(n: int) -> int:
        return n-65536 if n>=32768 else n
    while pos < len(raw):
        if pos+4>len(raw):
            raise blocked("Truncated GX command")
        codes=raw[pos:pos+4];pos+=4
        for code in codes:
            count=GX_CMD_PARAMS.get(code)
            if count is None or pos+4*count>len(raw):
                raise blocked("Unsupported GX display-list command")
            args=struct.unpack_from("<"+"I"*count,raw,pos)
            pos+=4*count
            if code==0x40:
                if (args[0]&3)!=1: raise blocked("Non-quad grass display list")
                active=True
            elif code==0x41: active=False
            elif code==0x21: normal=args[0]
            elif code==0x22: u,v=s16(args[0]&0xffff)/16,s16(args[0]>>16)/16
            elif code in (0x23,0x24,0x25,0x26,0x27,0x28):
                if not active: raise blocked("GX vertex outside quad primitive")
                attrs.append((u,v,normal))
            elif code!=0:
                raise blocked(f"Unsupported grass GX state command {code:#x}")
    coords=doc.decode_shape_quads(shape_index)
    if any(len(q)!=4 for q in coords) or len(attrs)!=4*len(coords):
        raise blocked("GX quad vertex/UV count mismatch")
    result=[]
    for i,q in enumerate(coords):
        a=attrs[4*i:4*i+4]
        normals={n for _,_,n in a}
        if len(normals)!=1: raise blocked("Per-vertex grass normals vary")
        result.append(Quad(tuple((*xyz,u,v) for xyz,(u,v,_) in zip(q,a)),next(iter(normals))))
    return result

def make_quad(x:int,z:int,X:int,Z:int,y:float,offset:int,u:float,v:float,normal:int=UP) -> Quad:
    x0,x1=x*8-256,(X+1)*8-256
    z0,z1=z*8-256+offset,(Z+1)*8-256+offset
    du,dv=x1-x0,z1-z0
    return Quad(((x0,y,z1,u,v+dv),(x1,y,z1,u+du,v+dv),
                 (x1,y,z0,u+du,v),(x0,y,z0,u,v)),normal)

def motif(mask:set[tuple[int,int]], x:int,z:int) -> tuple[str,int,int] | None:
    """Select native texture atlas quadrant for an empty half-tile.
    The atlas uses opposite quadrants for concave corners (ri), and
    outside quadrants for convex corners (ro). U and V repeat only along
    their longitudinal axis. Coordinates are always aligned to 8 texels.
    """
    if (x,z) in mask: return None
    n,s,w,e=((x,z-1) in mask,(x,z+1) in mask,(x-1,z) in mask,(x+1,z) in mask)
    if sum((n,s,w,e))>=2:
        if n and e and not s and not w:return ("egrass_ri",8,0)
        if n and w and not s and not e:return ("egrass_ri",0,0)
        if s and e and not n and not w:return ("egrass_ri",8,8)
        if s and w and not n and not e:return ("egrass_ri",0,8)
        raise blocked("Unsupported overlapping grass half-tile contours")
    if n or s:return ("egrass_u",(x&1)*8,8 if n else 0)
    if w or e:return ("egrass_v",8 if w else 0,(z&1)*8)
    diagonals=[(dx,dz) for dx,dz in ((-1,-1),(1,-1),(-1,1),(1,1)) if (x+dx,z+dz) in mask]
    if not diagonals:return None
    if len(diagonals)!=1:raise blocked("Ambiguous diagonal grass contour")
    dx,dz=diagonals[0]
    return "egrass_ro",8 if dx==-1 else 0,8 if dz==-1 else 0

def _half(cells:set[tuple[int,int]]) -> set[tuple[int,int]]:
    return {(2*x+dx,2*z+dz) for x,z in cells for dx in (0,1) for dz in (0,1)}

def _halo(cells:set[tuple[int,int]]) -> set[tuple[int,int]]:
    return {(x+dx,z+dz) for x,z in cells for dx in (-1,0,1) for dz in (-1,0,1)}

def _contour_quads(motifs:dict[tuple[int,int],tuple[str,int,int]],y:float,offset:int,normal:int) -> dict[str,list[Quad]]:
    # Coalesce straight runs into native 8-unit strips. Clamp corner UVs.
    remaining=dict(motifs); out={k:[] for k in CONTOURS}
    while remaining:
        x,z=min(remaining,key=lambda p:(p[1],p[0]))
        name,u,v=remaining.pop((x,z))
        X,Z=x,z
        if name=="egrass_u":
            while remaining.get((X+1,z))==(name,(u+8*(X+1-x))%16,v):
                X+=1;remaining.pop((X,z))
        if name=="egrass_v":
            while remaining.get((x,Z+1))==(name,u,(v+8*(Z+1-z))%16):
                Z+=1;remaining.pop((x,Z))
        out[name].append(make_quad(x,z,X,Z,y,offset,u,v,normal))
    return out

def _display(quads:list[Quad],scale:float)->bytes:
    cmds=[(0x40,[1])]
    normal=None
    for q in quads:
        if normal!=q.normal:
            normal=q.normal;cmds.append((0x21,[normal]))
        for x,y,z,u,v in q.vertices:
            cmds.append(_pack_texcoord(u,v));cmds.append(_pack_vtx16(x,y,z,scale))
    cmds.append((0x41,[]))
    return pack_gx_commands(cmds)

def _replace_dl(data:bytes,index:int,old_count:int,quads:list[Quad])->bytes:
    d=NsbmdDocument.from_bytes(data);s=d.shapes[index]
    payload=_display(quads,d.pos_scale)
    start=s.dl_offset_abs;end=start+s.dl_size;delta=len(payload)-s.dl_size
    dq=len(quads)-old_count;buf=bytearray(data)
    for sh in d.shapes:
        off=sh.header_offset
        _,_,_,relative,_=struct.unpack_from("<HHIII",buf,off)
        if sh.index==index:struct.pack_into("<I",buf,off+12,len(payload))
        elif off+relative>=end:struct.pack_into("<I",buf,off+8,relative+delta)
    struct.pack_into("<I",buf,d.model_offset,d.model_size+delta)
    if d.model_offset+d.ofs_evp>=end:struct.pack_into("<I",buf,d.model_offset+16,d.ofs_evp+delta)
    counts=(d.num_vertices+4*dq,d.num_polygons+dq,d.num_triangles,d.num_quads+dq)
    if any(not 0<=v<=65535 for v in counts):raise PdsmsError(ErrorCode.BUDGET_EXCEEDED,"Grass count overflow")
    struct.pack_into("<4H",buf,d.model_offset+36,*counts)
    struct.pack_into("<I",buf,d.mdl0_offset+4,d.mdl0_size+delta)
    struct.pack_into("<I",buf,8,d.file_size+delta)
    for b in range(d.n_blocks):
        off=struct.unpack_from("<I",buf,16+4*b)[0]
        if off>=end:struct.pack_into("<I",buf,16+4*b,off+delta)
    result=bytes(buf[:start])+payload+bytes(buf[end:])
    nd=NsbmdDocument.from_bytes(result)
    if nd.num_vertices!=counts[0] or decode_quads(nd,index)!=quads:
        raise blocked("Smart Drawing display-list post-write mismatch")
    return result

def _mat_data(name:str)->bytes:
    data=bytearray(CANONICAL_HGSS_EGRASS_MAT_DATA)
    struct.pack_into("<I",data,20,REPEAT[name]<<16)
    return bytes(data)

def edit_smart_grass(
    bmd:bytes,*,local_cells:list[tuple[int,int]],ground_height_model:float,
    remove:bool=False, existing_cells:set[tuple[int,int]] | None = None,
) -> tuple[bytes,dict]:
    """Edit the selected cells and their geometric half-tile halo only.
    Core and border quads of every unrelated region retain vertex/UV/normal
    semantics. Reject chunk boundaries and mixed elevations until a
    multi-chunk surface convention is verified.
    """
    tiles=set(local_cells)
    if not tiles:return bmd,{"mode":"smart_drawing","shape_indices":[],"contour_tiles":[]}
    if any(not(1<=x<=30 and 1<=z<=30) for x,z in tiles):
        raise blocked("Smart Drawing halo reaches a chunk boundary; use an interior patch")
    d=NsbmdDocument.from_bytes(bmd)
    family={}
    for name in FAMILY:
        matches=[s for s in d.shapes if s.material_name==name]
        if len(matches)>1:raise blocked(f"Multiple {name} shapes in one chunk")
        if matches:family[name]=(matches[0].index,decode_quads(d,matches[0].index))
    y=ground_height_model+2.0
    prev=family.get(CORE,(-1,[]))[1]
    offsets={(min(v[2] for v in q.vertices)+256)%16 for q in prev}
    if len(offsets)>1 or any(v not in (0,2) for v in offsets):
        raise blocked("Mixed native grass Z conventions")
    offset=int(next(iter(offsets),2))
    changed=_half(tiles);dirty=_halo(changed)
    mask=set();normal=UP
    for q in prev:
        own=q.cells(offset)
        if q.y==y:
            mask|=own
            if own&dirty:normal=q.normal
        elif own&dirty:
            raise blocked("Grass halo intersects another elevation")
    occupied=set()
    for tile in tiles:
        four=_half({tile})
        hit=four&mask
        if hit and hit!=four:raise blocked("Selected tile has a partial native grass core")
        if hit:occupied.add(tile)
    if existing_cells is not None and occupied!=existing_cells:
        raise blocked("Selected grass permissions do not match native core mesh")
    tiles=occupied if remove else tiles-occupied
    changed=_half(tiles);dirty=_halo(changed)
    if not tiles:
        return bmd,{"mode":"smart_drawing","shape_index":family.get(CORE,(-1,[]))[0],
                    "shape_indices":[],"core_tiles":0,"contour_half_tiles":0,
                    "contour_quads":dict.fromkeys(CONTOURS,0),"contour_tiles":[],"noop":True}
    final=mask-changed if remove else mask|changed
    core=[]
    if remove:
        for q in prev:
            own=q.cells(offset)
            core.extend(q.clipped(own-changed,offset) if q.y==y and own&changed else [q])
    else:
        core.extend(prev)
        for x,z,X,Z in _merge_cells_to_rectangles(sorted(tiles)):
            core.append(make_quad(2*x,2*z,2*X+1,2*Z+1,y,offset,0,0,normal))
    patterns={p:m for p in sorted(dirty) if (m:=motif(final,*p)) is not None}
    fresh=_contour_quads(patterns,y,offset,normal)
    all_quads={CORE:core}
    for name in CONTOURS:
        existing=family.get(name,(-1,[]))[1]
        kept=[]
        for q in existing:
            own=q.cells(offset)
            if q.y!=y and own&dirty:raise blocked("Border halo intersects another elevation")
            kept.extend(q.clipped(own-dirty,offset) if q.y==y and own&dirty else [q])
        all_quads[name]=kept+fresh[name]
    out=bmd;changed_indices=[]
    for name in FAMILY:
        quads=all_quads[name]
        if name in family:
            index,before=family[name]
            if quads==before:continue
            out=_replace_dl(out,index,len(before),quads);changed_indices.append(index)
        elif quads:
            nd=NsbmdDocument.from_bytes(out)
            out,info=inject_egrass_material_and_shape(out,local_cells=[],ground_height_model=ground_height_model,
                donor_mat_data=_mat_data(name),material_name=name,texture_name=name,palette_name=name+"_pl",
                display_list=_display(quads,nd.pos_scale),display_quad_count=len(quads))
            changed_indices.append(int(info["shape_index"]))
    after=NsbmdDocument.from_bytes(out)
    # Verify every original shape outside the explicit allowlist is byte-exact.
    for a,b in zip(d.shapes,after.shapes):
        if a.index not in changed_indices:
            if d.raw[a.dl_offset_abs:a.dl_offset_abs+a.dl_size]!=out[b.dl_offset_abs:b.dl_offset_abs+b.dl_size]:
                raise blocked(f"Unexpected mutation of untouched shape {a.index}")
    return out,{"mode":"smart_drawing","shape_index":next(s.index for s in after.shapes if s.material_name==CORE),
        "shape_indices":changed_indices,"z_offset":offset,
        "core_tiles":len(tiles),"contour_half_tiles":len(patterns),
        "contour_quads":{name:len(fresh[name]) for name in CONTOURS},
        "contour_tiles":sorted({(x//2,z//2) for x,z in patterns}),
        "removed":remove,"new_total_verts":after.num_vertices,"new_total_polys":after.num_polygons,
        "delta_bytes":len(out)-len(bmd)}
