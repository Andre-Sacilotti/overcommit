"""Render de 3 vistas de um GLB no Blender headless (Cycles na CPU), lado a lado num PNG so, mais estatisticas.
Uso: blender -b --factory-startup -P render_views.py -- entrada.glb prefixo_saida
Saida: <prefixo>.png (1536x512: frente 3/4 esquerda, frente 3/4 direita e tras; a frente e +Z do glTF/Godot) e <prefixo>.json (tris, dimensoes, texturas)."""
import json, math, sys
import bpy
from mathutils import Vector

src, prefix = sys.argv[sys.argv.index("--") + 1:][:2]
bpy.ops.wm.read_factory_settings(use_empty=True)
bpy.ops.import_scene.gltf(filepath=src)
objs = [o for o in bpy.context.scene.objects if o.type == "MESH"]
pts = [o.matrix_world @ Vector(c) for o in objs for c in o.bound_box]
lo = Vector((min(p.x for p in pts), min(p.y for p in pts), min(p.z for p in pts)))
hi = Vector((max(p.x for p in pts), max(p.y for p in pts), max(p.z for p in pts)))
center, size = (lo + hi) / 2, hi - lo
radius = max(size) * 0.5 or 1.0
tris = sum(sum(len(p.vertices) - 2 for p in o.data.polygons) for o in objs)
images = sorted({f"{i.name} {i.size[0]}x{i.size[1]}" for i in bpy.data.images if i.size[0]})

scene = bpy.context.scene
scene.render.engine = "CYCLES"
scene.cycles.device = "CPU"
scene.cycles.samples = 48
scene.cycles.use_denoising = True
scene.render.resolution_x = scene.render.resolution_y = 512
scene.render.film_transparent = False
world = bpy.data.worlds.new("w"); scene.world = world
world.use_nodes = True
world.node_tree.nodes["Background"].inputs[0].default_value = (0.82, 0.84, 0.87, 1)
world.node_tree.nodes["Background"].inputs[1].default_value = 0.9 if images else 0.45
for rot, energy in (((50, 0, 30), 3.0), ((60, 0, 210), 1.2)):
    l = bpy.data.objects.new("sun", bpy.data.lights.new("sun", "SUN"))
    l.data.energy = energy
    l.rotation_euler = [math.radians(a) for a in rot]
    scene.collection.objects.link(l)
cam = bpy.data.objects.new("cam", bpy.data.cameras.new("cam"))
scene.collection.objects.link(cam); scene.camera = cam
cam.data.lens = 50
dist = radius / math.tan(cam.data.angle / 2) * 1.25
for i, az in enumerate((235, 305, 125)):       # (a frente e -Y no Blender = azimute 270)
    a, el = math.radians(az), math.radians(22)
    cam.location = center + Vector((math.cos(a) * math.cos(el), math.sin(a) * math.cos(el), math.sin(el))) * dist
    cam.rotation_euler = (center - cam.location).to_track_quat("-Z", "Y").to_euler()
    scene.render.filepath = f"{prefix}-v{i}.png"
    bpy.ops.render.render(write_still=True)
# (as 3 vistas num PNG so, com as imagens do proprio Blender)
row = bpy.data.images.new("row", 1536, 512)
px = [0.0] * (1536 * 512 * 4)
for i in range(3):
    im = bpy.data.images.load(f"{prefix}-v{i}.png")
    src_px = list(im.pixels)
    for y in range(512):
        a = (y * 1536 + 512 * i) * 4
        px[a:a + 512 * 4] = src_px[y * 512 * 4:(y + 1) * 512 * 4]
row.pixels = px
row.filepath_raw = f"{prefix}.png"
row.file_format = "PNG"
row.save()
import os
for i in range(3):
    os.remove(f"{prefix}-v{i}.png")
json.dump({"tris": tris, "objects": len(objs), "size": [round(v, 3) for v in size], "images": images},
          open(f"{prefix}.json", "w"))
