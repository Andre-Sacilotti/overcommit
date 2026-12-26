"""Preview de um material PBR tileable no Blender headless (Cycles na CPU): uma esfera e um plano com 3x3 repeticoes.
Uso: blender -b --factory-startup -P blender_material.py -- PASTA saida.png [tamanho_m]
PASTA tem albedo.png, normal.png (OpenGL), roughness.png, ao.png e height.png (altura so no bump, sem deslocar)."""
import math
import sys
from pathlib import Path

import bpy

args = sys.argv[sys.argv.index("--") + 1:]
src, dst = Path(args[0]), args[1]
bpy.ops.wm.read_factory_settings(use_empty=True)
scene = bpy.context.scene


def img(name, color):
    i = bpy.data.images.load(str(src / name))
    if not color:
        i.colorspace_settings.name = "Non-Color"
    return i


def material(repeat):
    m = bpy.data.materials.new(f"pbr{repeat}")
    m.use_nodes = True
    nt = m.node_tree
    bsdf = nt.nodes["Principled BSDF"]
    tc = nt.nodes.new("ShaderNodeTexCoord")
    mp = nt.nodes.new("ShaderNodeMapping")
    mp.inputs["Scale"].default_value = (repeat, repeat, repeat)
    nt.links.new(tc.outputs["UV"], mp.inputs["Vector"])

    def tex(name, color):
        t = nt.nodes.new("ShaderNodeTexImage")
        t.image = img(name, color)
        nt.links.new(mp.outputs["Vector"], t.inputs["Vector"])
        return t
    alb, ao = tex("albedo.png", True), tex("ao.png", False)
    mix = nt.nodes.new("ShaderNodeMix")
    mix.data_type, mix.blend_type = "RGBA", "MULTIPLY"
    mix.inputs["Factor"].default_value = 0.8
    nt.links.new(alb.outputs["Color"], mix.inputs["A"])
    nt.links.new(ao.outputs["Color"], mix.inputs["B"])
    nt.links.new(mix.outputs["Result"], bsdf.inputs["Base Color"])
    nt.links.new(tex("roughness.png", False).outputs["Color"], bsdf.inputs["Roughness"])
    nm = nt.nodes.new("ShaderNodeNormalMap")
    nt.links.new(tex("normal.png", False).outputs["Color"], nm.inputs["Color"])
    nt.links.new(nm.outputs["Normal"], bsdf.inputs["Normal"])
    return m


bpy.ops.mesh.primitive_uv_sphere_add(segments=96, ring_count=48, radius=1.0, location=(-1.15, 0, 1.0))
sph = bpy.context.object
bpy.ops.object.shade_smooth()
sph.data.materials.append(material(2))
bpy.ops.mesh.primitive_plane_add(size=2.0, location=(1.15, 0, 0.02))
pl = bpy.context.object
pl.data.materials.append(material(3))
pl.rotation_euler = (math.radians(0), 0, 0)
bpy.ops.mesh.primitive_plane_add(size=30, location=(0, 0, 0))
floor = bpy.context.object
fm = bpy.data.materials.new("floor")
fm.use_nodes = True
fm.node_tree.nodes["Principled BSDF"].inputs["Base Color"].default_value = (0.5, 0.5, 0.52, 1)
floor.data.materials.append(fm)

scene.render.engine = "CYCLES"
scene.cycles.device = "CPU"
scene.cycles.samples = 32
scene.cycles.use_denoising = True
scene.render.resolution_x, scene.render.resolution_y = 1024, 512
w = bpy.data.worlds.new("w")
scene.world = w
w.use_nodes = True
w.node_tree.nodes["Background"].inputs[0].default_value = (0.75, 0.78, 0.82, 1)
w.node_tree.nodes["Background"].inputs[1].default_value = 0.6
sun = bpy.data.objects.new("sun", bpy.data.lights.new("sun", "SUN"))
sun.data.energy = 3.5
sun.rotation_euler = (math.radians(55), 0, math.radians(35))
scene.collection.objects.link(sun)
cam = bpy.data.objects.new("cam", bpy.data.cameras.new("cam"))
scene.collection.objects.link(cam)
scene.camera = cam
cam.location = (0, -6.4, 3.1)
cam.rotation_euler = (math.radians(68), 0, 0)
cam.data.lens = 36
scene.render.filepath = dst
bpy.ops.render.render(write_still=True)
