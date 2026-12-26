"""Pos-processamento de um GLB gerado, no Blender headless: uma malha so, vertices duplicados fundidos, decimada ate
max_tris, escalada para o tamanho real (a maior dimensao = tamanho_m), origem no centro da base, GLB para o Godot.
Uso: blender -b --factory-startup -P blender_post.py -- entrada.glb saida.glb TAMANHO_M MAX_TRIS stats.json"""
import json
import sys

import bmesh
import bpy
from mathutils import Vector

src, dst, size_m, max_tris, stats_path = sys.argv[sys.argv.index("--") + 1:][:5]
size_m, max_tris = float(size_m), int(max_tris)
bpy.ops.wm.read_factory_settings(use_empty=True)
bpy.ops.import_scene.gltf(filepath=src)
meshes = [o for o in bpy.context.scene.objects if o.type == "MESH"]
for o in bpy.context.scene.objects:
    o.select_set(o.type == "MESH")
bpy.context.view_layer.objects.active = meshes[0]
if len(meshes) > 1:
    bpy.ops.object.join()
obj = bpy.context.view_layer.objects.active
# (pais vazios do glTF: a malha fica na raiz com a transformacao aplicada)
mw = obj.matrix_world.copy()
obj.parent = None
obj.matrix_world = mw
bpy.ops.object.transform_apply(location=True, rotation=True, scale=True)
for o in list(bpy.context.scene.objects):
    if o is not obj:
        bpy.data.objects.remove(o, do_unlink=True)


def tris_of(o):
    return sum(len(p.vertices) - 2 for p in o.data.polygons)


st = {"tris_in": tris_of(obj)}
bm = bmesh.new()
bm.from_mesh(obj.data)
dims0 = max((Vector(v.co) for v in bm.verts), key=lambda v: v.length).length or 1.0
bmesh.ops.remove_doubles(bm, verts=bm.verts, dist=dims0 * 1e-5)
bm.to_mesh(obj.data)
bm.free()
if tris_of(obj) > max_tris:
    mod = obj.modifiers.new("dec", "DECIMATE")
    mod.decimate_type = "COLLAPSE"
    mod.ratio = max_tris / tris_of(obj)
    mod.use_collapse_triangulate = True
    bpy.ops.object.modifier_apply(modifier=mod.name)
    if tris_of(obj) > max_tris:   # (o colapso as vezes para um pouco acima)
        mod = obj.modifiers.new("dec2", "DECIMATE")
        mod.ratio = max_tris / tris_of(obj) * 0.98
        bpy.ops.object.modifier_apply(modifier=mod.name)
# escala real e origem no centro da base (Blender: Z para cima; o GLB sai com Y para cima)
pts = [obj.matrix_world @ v.co for v in obj.data.vertices]
lo = Vector((min(p.x for p in pts), min(p.y for p in pts), min(p.z for p in pts)))
hi = Vector((max(p.x for p in pts), max(p.y for p in pts), max(p.z for p in pts)))
k = size_m / max(hi - lo)
base = Vector(((lo.x + hi.x) / 2, (lo.y + hi.y) / 2, lo.z))
for v in obj.data.vertices:
    v.co = (v.co - base) * k
obj.data.update()
bpy.ops.object.shade_auto_smooth(angle=1.0472)
# partes soltas (ilhas de malha): muitas pequenas = sujeira do gerador
bm = bmesh.new()
bm.from_mesh(obj.data)
bm.verts.ensure_lookup_table()
seen, parts = set(), []
for v in bm.verts:
    if v.index in seen:
        continue
    stack, n = [v], 0
    seen.add(v.index)
    while stack:
        cur = stack.pop()
        n += 1
        for e in cur.link_edges:
            o2 = e.other_vert(cur)
            if o2.index not in seen:
                seen.add(o2.index)
                stack.append(o2)
    parts.append(n)
bm.free()
obj.name = obj.data.name = "asset"
bpy.ops.export_scene.gltf(filepath=dst, export_format="GLB", use_selection=False, export_yup=True,
                          export_apply=True)
dims = (hi - lo) * k
st.update({"tris": tris_of(obj), "verts": len(obj.data.vertices), "size_m": [round(d, 3) for d in dims],
           "parts": len(parts), "small_parts": sum(1 for n in parts if n < 0.002 * len(obj.data.vertices)),
           "materials": len(obj.data.materials),
           "images": sorted({f"{i.name} {i.size[0]}x{i.size[1]}" for i in bpy.data.images if i.size[0]})})
json.dump(st, open(stats_path, "w"))
