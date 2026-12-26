"""OBJ texturizado (MTL com mapas PBR: map_Kd, map_Pm, map_Pr, map_Bump) -> GLB, no Blender headless.
Uso: blender -b --factory-startup -P obj2glb.py -- entrada.obj saida.glb"""
import sys
import bpy
src, dst = sys.argv[sys.argv.index("--") + 1:][:2]
bpy.ops.wm.read_factory_settings(use_empty=True)
bpy.ops.wm.obj_import(filepath=src)
meshes = [o for o in bpy.context.scene.objects if o.type == "MESH"]
for o in meshes:
    o.select_set(True)
    bpy.context.view_layer.objects.active = o
bpy.ops.object.shade_auto_smooth(angle=1.0472)
bpy.ops.export_scene.gltf(filepath=dst, export_format="GLB", use_selection=True, export_yup=True)
