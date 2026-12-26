"""Corta um GLB gerado em partes animaveis, no Blender headless, a partir dos rotulos por face de parts_find.py.

- Rotulos: o centroide de cada face casa (KD-tree) com o de labels.npz (frame do glTF).
- Uma malha so, vertices fundidos, decimada ate o orcamento, escala real (maior dimensao = tamanho_m), origem no
  centro da base - como blender_post.py.
- Cada parte vira um objeto. O furo que ela deixa no corpo e fechado com material "interior" escuro; atras de porta,
  tampa e gaveta vira uma cavidade. Pecas finas (porta, tampa, gaveta) ganham espessura.
- Pivo e eixo por movimento: dobradica (aresta do `lado`, abrindo para fora), gira (menor eixo do PCA, pelo centro),
  desliza (normal, para fora). Eixos a menos de 12 graus de um eixo do mundo sao alinhados a ele. A origem de cada
  objeto fica no pivo, sem rotacao: no Godot, `quaternion = Quaternion(eixo, angulo)` ou `position = pivo + eixo * d`.
- Efeitos (fogo, fumaca, luz): um no vazio fx_<nome> no centro da regiao (Y local do Godot = normal da superficie),
  filho da parte onde a regiao esta, e a regiao ganha emissao (a cor da textura brilha). Se a regiao fica numa porta
  ou gaveta com cavidade atras (a janelinha da fornalha), o no vai para dentro da cavidade, no corpo, com Y para cima.
- Animacoes (viram o AnimationPlayer no Godot): abrir_<nome> (1 s), girar_<nome> (2 s, uma volta), abrir_<nome> no
  deslize.

Uso: blender -b --factory-startup -P blender_parts.py -- raw.glb labels.npz parts.json parts_find.json saida.glb
     TAMANHO_M MAX_TRIS partes.json [posed.glb colored.glb]
Coordenadas em partes.json: as do Godot/glTF (Y para cima)."""
import json
import math
import os
import sys

import bmesh
import bpy
import numpy as np
from mathutils import Matrix, Quaternion, Vector
from mathutils.kdtree import KDTree

args = sys.argv[sys.argv.index("--") + 1:]
src, labels_path, parts_path, find_path, dst, size_m, max_tris, out_json = args[:8]
posed_path = args[8] if len(args) > 8 else None
colored_path = args[9] if len(args) > 9 else None
size_m, max_tris = float(size_m), int(max_tris)
PARTS = json.load(open(parts_path))
FIND = json.load(open(find_path))
# PARTS_SOLID=1: as partes ja vem inteiras e fechadas (X-Part, spike B): nada de cavidade, espessura ou ilhas
SOLID = os.environ.get("PARTS_SOLID") == "1"
L = np.load(labels_path)
FPS = 24
SNAP_DEG = 12.0
COLORS = [(0.75, 0.75, 0.75), (0.9, 0.27, 0.2), (0.24, 0.55, 0.9), (0.98, 0.75, 0.16), (0.35, 0.78, 0.43),
          (0.7, 0.35, 0.86), (0.94, 0.5, 0.75), (0.24, 0.78, 0.78), (0.6, 0.43, 0.24)]


def g2b(v):          # glTF/Godot (Y para cima) -> Blender (Z para cima)
    return Vector((v[0], -v[2], v[1]))


def b2g(v):
    return [round(v[0], 4), round(v[2], 4), round(-v[1], 4)]


def tris_of(o):
    return sum(len(p.vertices) - 2 for p in o.data.polygons)


# ---------------------------------------------------------------- importar e rotular
bpy.ops.wm.read_factory_settings(use_empty=True)
bpy.context.preferences.edit.keyframe_new_interpolation_type = "LINEAR"
bpy.ops.import_scene.gltf(filepath=src)
meshes = [o for o in bpy.context.scene.objects if o.type == "MESH"]
for o in bpy.context.scene.objects:
    o.select_set(o.type == "MESH")
bpy.context.view_layer.objects.active = meshes[0]
if len(meshes) > 1:
    bpy.ops.object.join()
body = bpy.context.view_layer.objects.active
mw = body.matrix_world.copy()
body.parent = None
body.matrix_world = mw
bpy.ops.object.transform_apply(location=True, rotation=True, scale=True)
for o in list(bpy.context.scene.objects):
    if o is not body:
        bpy.data.objects.remove(o, do_unlink=True)
st = {"tris_in": tris_of(body)}

me = body.data

# ---------------------------------------------------------------- fundir, decimar, rotular, escala real
bm = bmesh.new()
bm.from_mesh(me)
ext = max((Vector(v.co) for v in bm.verts), key=lambda v: v.length).length or 1.0
bmesh.ops.remove_doubles(bm, verts=bm.verts, dist=ext * 1e-5)
bm.to_mesh(me)
bm.free()
thin_ids = [i + 1 for i, q in enumerate(PARTS) if q.get("movimento") in ("dobradica", "desliza")]
thin_frac = float(np.isin(L["labels"], thin_ids).mean()) if thin_ids and not SOLID else 0.0
budget = int(max_tris * 0.95 / (1.0 + thin_frac))
if tris_of(body) > budget:
    mod = body.modifiers.new("dec", "DECIMATE")
    mod.decimate_type = "COLLAPSE"
    mod.ratio = budget / tris_of(body)
    mod.use_collapse_triangulate = True
    bpy.ops.object.modifier_apply(modifier=mod.name)
cent = L["centroids"]
kd = KDTree(len(cent))
for i, c in enumerate(cent):
    kd.insert(g2b(c), i)
kd.balance()
lab_attr = me.attributes.new("part", "INT", "FACE")
fx_attr = me.attributes.new("fx", "INT", "FACE")
labs, fxs, dmax = [], [], 0.0
for poly in me.polygons:
    co, i, d = kd.find(poly.center)
    labs.append(int(L["labels"][i]))
    fxs.append(int(L["fx"][i]))
    dmax = max(dmax, d)
lab_attr.data.foreach_set("value", labs)
fx_attr.data.foreach_set("value", fxs)
st["label_match_max_dist"] = round(dmax, 6)
pts = [v.co for v in me.vertices]
lo = Vector((min(p.x for p in pts), min(p.y for p in pts), min(p.z for p in pts)))
hi = Vector((max(p.x for p in pts), max(p.y for p in pts), max(p.z for p in pts)))
scale = size_m / max(hi - lo)
base = Vector(((lo.x + hi.x) / 2, (lo.y + hi.y) / 2, lo.z))
for v in me.vertices:
    v.co = (v.co - base) * scale
me.update()
dims = (hi - lo) * scale
center = Vector((0, 0, dims.z / 2))
front = g2b(FIND.get("front", {}).get("dir", [0, 0, 1]))
front.z = 0
front = front.normalized() if front.length > 1e-6 else Vector((0, -1, 0))

interior = bpy.data.materials.new("interior")
interior.use_nodes = True
bsdf = interior.node_tree.nodes.get("Principled BSDF")
bsdf.inputs["Base Color"].default_value = (0.03, 0.028, 0.025, 1)
bsdf.inputs["Roughness"].default_value = 0.9
me.materials.append(interior)
INTERIOR = len(me.materials) - 1


def face_stats(obj, faces=None):
    """Centro (por area), normal media e vertices das faces (todas, ou as de `faces`)."""
    m = obj.data
    polys = [m.polygons[int(i)] for i in faces] if faces is not None else list(m.polygons)
    a = sum(p.area for p in polys) or 1e-9
    c = sum((p.center * p.area for p in polys), Vector()) / a
    n = sum((p.normal * p.area for p in polys), Vector())
    vids = {v for p in polys for v in p.vertices}
    return c, n, [m.vertices[i].co.copy() for i in vids], a


def split_part(src_obj, k, name):
    """Tira as faces de rotulo k de src_obj para um objeto novo; fecha o furo no corpo. Devolve o objeto e as faces
    novas do furo (indices no corpo)."""
    new = src_obj.copy()
    new.data = src_obj.data.copy()
    new.name = new.data.name = name
    bpy.context.scene.collection.objects.link(new)
    bmn = bmesh.new()
    bmn.from_mesh(new.data)
    lay = bmn.faces.layers.int.get("part")
    bmesh.ops.delete(bmn, geom=[f for f in bmn.faces if f[lay] != k], context="FACES")
    bmn.to_mesh(new.data)
    bmn.free()
    return new


def outward_normal(obj, d):
    """Peca fechada (a soma das normais da ~0): a normal media so das faces viradas para fora do corpo."""
    s = Vector()
    for pg in obj.data.polygons:
        if pg.normal.dot(d) > 0:
            s += pg.normal * pg.area
    return s


def split_instances(obj, n, name):
    """quantidade > 1 (par de portas, duas gavetas): separa as faces da parte em n grupos (k-means nos centros das
    faces, comecando dos quantis do eixo de maior espalhamento) e devolve [(objeto, nome)] em ordem nesse eixo."""
    if n <= 1:
        return [(obj, name)]
    m = obj.data
    P = np.array([list(pg.center) for pg in m.polygons])
    A = np.array([pg.area for pg in m.polygons])
    if len(P) < n * 4:
        return [(obj, name)]
    ax = int(np.argmax(P.max(0) - P.min(0)))
    # pecas soltas (cada porta fechada em si, como as do X-Part): se ha n grandes, cada uma e um grupo
    bmc = bmesh.new()
    bmc.from_mesh(m)
    bmc.faces.ensure_lookup_table()
    comp = -np.ones(len(bmc.faces), int)
    nc = 0
    for f0 in bmc.faces:
        if comp[f0.index] >= 0:
            continue
        stack = [f0]
        comp[f0.index] = nc
        while stack:
            g_ = stack.pop()
            for e in g_.edges:
                for h in e.link_faces:
                    if comp[h.index] < 0:
                        comp[h.index] = nc
                        stack.append(h)
        nc += 1
    bmc.free()
    ca = np.bincount(comp, weights=A, minlength=nc)
    big = np.argsort(-ca)[:n]
    if nc >= n and ca[big[-1]] >= 0.15 * ca[big[0]]:
        cc = np.array([(P[comp == k] * A[comp == k, None]).sum(0) / ca[k] for k in range(nc)])
        near = big[np.argmin(((cc[:, None, :] - cc[big][None]) ** 2).sum(-1), 1)]
        g = np.searchsorted(np.sort(big), near)[comp]          # (grupo de cada face)
        C = np.array([cc[k] for k in np.sort(big)])
        return _emit_groups(obj, name, g, C, int(np.argmax(C.max(0) - C.min(0))), n)
    order = np.argsort(P[:, ax])
    cum = np.cumsum(A[order]) / A.sum()
    C = np.array([P[order[min(len(order) - 1, int(np.searchsorted(cum, (i + 0.5) / n)))]] for i in range(n)])
    for _ in range(30):
        g = np.argmin(((P[:, None, :] - C[None]) ** 2).sum(-1), 1)
        C2 = np.array([(P[g == i] * A[g == i, None]).sum(0) / max(A[g == i].sum(), 1e-12) if (g == i).any()
                       else C[i] for i in range(n)])
        if np.allclose(C2, C):
            break
        C = C2
    return _emit_groups(obj, name, g, C, ax, n)


def _emit_groups(obj, name, g, C, ax, n):
    """Um objeto por grupo de faces (g[i] = grupo da face i), nomeados em ordem no eixo ax."""
    ranks = np.argsort(np.argsort(C[:, ax]))
    out = []
    for i in np.argsort(C[:, ax]):
        new = obj.copy()
        new.data = obj.data.copy()
        new.name = new.data.name = f"{name}_{int(ranks[i]) + 1}"
        bpy.context.scene.collection.objects.link(new)
        bmn = bmesh.new()
        bmn.from_mesh(new.data)
        bmn.faces.ensure_lookup_table()
        bmesh.ops.delete(bmn, geom=[f for f in bmn.faces if g[f.index] != i], context="FACES")
        bmn.to_mesh(new.data)
        bmn.free()
        out.append((new, new.name))
    bpy.data.objects.remove(obj, do_unlink=True)
    return out


def facing(n):
    """Direcao para fora de uma peca fina (porta, gaveta, tampa): props de jogo tem frentes retas, entao fica
    vertical (tampa) ou horizontal e, perto de um eixo do mundo (25 graus), nele. A normal media sai torta quando o
    rotulo pega um pedaco do topo ou da lateral da peca."""
    if abs(n.z) > 0.8:
        return Vector((0, 0, 1 if n.z > 0 else -1))
    h = Vector((n.x, n.y, 0)).normalized()
    return snap(h, 25.0)[0]


def snap(axis, deg=SNAP_DEG):
    """Alinha a um eixo do mundo se estiver a menos de `deg` graus; devolve o eixo e o nome dele no Godot."""
    axis = axis.normalized()
    for w, gname in ((Vector((1, 0, 0)), "x"), (Vector((0, 1, 0)), "z"), (Vector((0, 0, 1)), "y")):
        d = axis.dot(w)
        if abs(d) >= math.cos(math.radians(deg)):
            return w * (1 if d > 0 else -1), gname
    return axis, None


_PIX = {}


def _pixels(img):
    if img.name not in _PIX:
        w, h = img.size
        px = np.empty(w * h * 4, np.float32)
        img.pixels.foreach_get(px)
        _PIX[img.name] = px.reshape(h, w, 4)
    return _PIX[img.name]


def fill_material(obj, bmb, faces, tag="preenchimento"):
    """Material liso com a cor mediana da textura das faces dadas: tampo do furo onde a peca encostava (registro,
    helice, chamine) e verso/borda das pecas finas (porta, gaveta), para nao virar uma mancha escura."""
    uv = bmb.loops.layers.uv.active
    cols = []
    faces = list(faces)
    if len(faces) > 4000:
        faces = faces[:: len(faces) // 4000 + 1]
    for f in faces:
        m = obj.data.materials[f.material_index] if f.material_index < len(obj.data.materials) else None
        bs = next((nd for nd in m.node_tree.nodes if nd.type == "BSDF_PRINCIPLED"), None) if m and m.node_tree else None
        lk = bs.inputs["Base Color"].links if bs else None
        img = getattr(lk[0].from_node, "image", None) if lk else None
        if img is None or uv is None or not img.size[0]:
            continue
        px = _pixels(img)
        h, w = px.shape[:2]
        for lp in f.loops:
            u, v = lp[uv].uv
            # (a linha 0 de pixels e a de baixo, mas a textura do glTF importada fica de ponta-cabeca em relacao
            # ao UV: conferido no armario, v daria o bege do puxador e 1-v o verde da porta)
            cols.append(px[min(h - 1, max(0, int((1.0 - v % 1.0) * h))), min(w - 1, max(0, int(u % 1.0 * w))), :3])
    if not cols:
        return INTERIOR_NAME
    c = np.median(np.array(cols), 0)
    c = np.where(c <= 0.04045, c / 12.92, ((c + 0.055) / 1.055) ** 2.4)        # (sRGB -> linear)
    m = bpy.data.materials.new(f"{tag}_{obj.name}")
    m.use_nodes = True
    b = m.node_tree.nodes.get("Principled BSDF")
    b.inputs["Base Color"].default_value = (*[float(x) for x in c], 1)
    b.inputs["Roughness"].default_value = 0.8
    obj.data.materials.append(m)
    return m.name


INTERIOR_NAME = "interior"


def fan_fill(bmb, edges):
    """Fecha o que o holes_fill nao fecha (borda em 8, vertice com 4 arestas de borda): anda pelas arestas em
    lacos e faz um leque a partir do centro de cada um."""
    adj = {}
    for e in edges:
        for v in e.verts:
            adj.setdefault(v, []).append(e)
    used, faces = set(), []
    for e0 in edges:
        if e0 in used:
            continue
        loop, e, v = [], e0, e0.verts[0]
        while e is not None:
            used.add(e)
            loop.append(v)
            v = e.other_vert(v)
            e = next((x for x in adj.get(v, ()) if x not in used), None)
        if len(loop) < 3:
            continue
        cv = bmb.verts.new(sum((x.co for x in loop), Vector()) / len(loop))
        for a, b in zip(loop, loop[1:] + loop[:1]):
            try:
                faces.append(bmb.faces.new((cv, b, a)))
            except ValueError:
                pass
    return faces


def cap_hole(obj, before_boundary, n_out, cavity_depth, fill="interior"):
    """Fecha os furos novos de obj (arestas de borda que nao existiam antes) com material interior; com
    cavity_depth > 0 o tampo afunda para dentro (cavidade atras de porta/gaveta)."""
    bmb = bmesh.new()
    bmb.from_mesh(obj.data)
    bmb.edges.ensure_lookup_table()
    edges = [e for e in bmb.edges if e.is_boundary and ekey(e) not in before_boundary]
    if not edges:
        bmb.free()
        return 0, None
    mat_name = (fill_material(obj, bmb, {f for e in edges for f in e.link_faces}) if fill == "media"
                else INTERIOR_NAME)
    mat_idx = next(i for i, m in enumerate(obj.data.materials) if m is not None and m.name == mat_name)
    r = bmesh.ops.holes_fill(bmb, edges=edges, sides=0)
    faces = list(r["faces"])
    left = [e for e in edges if e.is_valid and e.is_boundary]
    if left:
        faces += fan_fill(bmb, left)
    for f in faces:
        f.material_index = mat_idx
    if cavity_depth > 0 and faces:
        rim = [v.co.dot(n_out) for e in edges for v in e.verts]
        ex = bmesh.ops.extrude_face_region(bmb, geom=faces)
        verts = [g for g in ex["geom"] if isinstance(g, bmesh.types.BMVert)]
        # fundo plano a cavity_depth da borda mais a frente (a borda do furo nao e plana)
        target = max(rim) - cavity_depth
        for v in verts:
            v.co -= n_out * (v.co.dot(n_out) - target)
        # o tampo original fica na boca do furo (extrude_face_region guarda o original quando a regiao encosta
        # na borda): sai, senao tapa a peca rebaixada (painel da porta) e a cavidade
        bmesh.ops.delete(bmb, geom=[f for f in faces if f.is_valid], context="FACES_ONLY")
        faces = [g for g in ex["geom"] if isinstance(g, bmesh.types.BMFace)]
        for g in ex["geom"]:
            if isinstance(g, bmesh.types.BMFace):
                g.material_index = INTERIOR
        for f in bmb.faces:
            if any(v in verts for v in f.verts):
                f.material_index = INTERIOR
    bmesh.ops.recalc_face_normals(bmb, faces=bmb.faces)
    # normal do contato: a borda do furo (Newell), virada para fora do corpo (para a peca)
    nc = Vector()
    for e in (e for e in edges if e.is_valid):
        a, b = e.verts[0].co, e.verts[1].co
        nc += Vector(((a.y - b.y) * (a.z + b.z), (a.z - b.z) * (a.x + b.x), (a.x - b.x) * (a.y + b.y)))
    nf = sum((f.normal * f.calc_area() for f in faces if f.is_valid), Vector())
    contact = nf if nf.length > 1e-9 else nc
    bmb.to_mesh(obj.data)
    bmb.free()
    return len(faces), (contact.normalized() if contact.length > 1e-9 else None)


def ekey(e):
    return tuple(sorted(tuple(round(c, 6) for c in v.co) for v in e.verts))


def boundary_set(obj):
    bmb = bmesh.new()
    bmb.from_mesh(obj.data)
    s = {ekey(e) for e in bmb.edges if e.is_boundary}
    bmb.free()
    return s


def absorb_islands(me, kk, near):
    """Antes de cortar a parte kk: pedacos do corpo que so encostam nela (puxador, macaneta, o painel do meio
    que o rotulo nao pegou) ou soltos bem perto dela vao junto, senao ficam flutuando no corpo quando ela abre."""
    bmb = bmesh.new()
    bmb.from_mesh(me)
    lay = bmb.faces.layers.int.get("part")
    bmb.faces.ensure_lookup_table()
    lab = [f[lay] for f in bmb.faces]
    part_faces = [f for f in bmb.faces if lab[f.index] == kk]
    part_area = sum(f.calc_area() for f in part_faces)
    if not part_faces:
        bmb.free()
        return 0
    kd_p = KDTree(len(part_faces))
    for i, f in enumerate(part_faces):
        kd_p.insert(f.calc_center_median(), i)
    kd_p.balance()
    seen = bytearray(len(bmb.faces))
    comps = []
    for f in bmb.faces:
        if lab[f.index] != 0 or seen[f.index]:
            continue
        seen[f.index] = 1
        stack, comp, nb = [f], [], []
        while stack:
            g = stack.pop()
            comp.append(g)
            for e in g.edges:
                for h in e.link_faces:
                    if h is g:
                        continue
                    if lab[h.index] == 0:
                        if not seen[h.index]:
                            seen[h.index] = 1
                            stack.append(h)
                    else:
                        nb.append(lab[h.index])
        comps.append((comp, nb, sum(g.calc_area() for g in comp)))
    if len(comps) < 2:
        bmb.free()
        return 0
    big = max(range(len(comps)), key=lambda i: comps[i][2])
    moved = 0
    for i, (comp, nb, a) in enumerate(comps):
        if i == big or a >= 1.5 * part_area:
            continue
        if nb:
            ok = sum(1 for x in nb if x == kk) >= 0.8 * len(nb)
        else:                       # (pedaco solto: o centro tem de estar colado na parte)
            cc = sum((g.calc_center_median() for g in comp), Vector()) / len(comp)
            ok = a < 0.3 * part_area and kd_p.find(cc)[2] < near
        if ok:
            for g in comp:
                g[lay] = kk
            moved += len(comp)
    bmb.to_mesh(me)
    bmb.free()
    return moved


# ---------------------------------------------------------------- cortar
names = [str(x) for x in L["names"]]
out = {"asset": dst.rsplit("/", 1)[-1], "tamanho_m": [round(dims.x, 3), round(dims.z, 3), round(dims.y, 3)],
       "nos": {}, "faltaram": [], "fps": FPS}
objs = {}
cav = {}            # peca fina com cavidade atras: o efeito que cair nela (janelinha do fogo) vai para dentro
for ki, p in enumerate(PARTS):
    if p.get("movimento") == "efeito":
        continue
    kk = ki + 1
    lay_vals = np.zeros(len(me.polygons), np.int32)
    me.attributes["part"].data.foreach_get("value", lay_vals)
    if not (lay_vals == kk).any():
        out["faltaram"].append(p["nome"])
        continue
    if not SOLID:
        absorb_islands(me, kk, 0.03 * max(dims))
    before = boundary_set(body)
    part = split_part(body, kk, p["nome"])
    c, n, verts, area = face_stats(part)
    bmb = bmesh.new()
    bmb.from_mesh(me)
    lay = bmb.faces.layers.int.get("part")
    bmesh.ops.delete(bmb, geom=[f for f in bmb.faces if f[lay] == kk], context="FACES")
    bmb.to_mesh(me)
    bmb.free()
    mov = p.get("movimento", "fixo")
    if SOLID:
        n = outward_normal(part, c - center)
    n_out = n.normalized() if n.length > 1e-6 else (c - center).normalized()
    if n_out.dot(c - center) < 0 and mov in ("dobradica", "desliza"):
        n_out = -n_out
    thin = mov in ("dobradica", "desliza")
    if thin:
        n_out = facing(n_out)
    side = math.sqrt(area)
    depth = 0.0
    if thin and not SOLID:
        span = max((v.co - c).dot(-n_out) for v in me.vertices)       # (quanto corpo ha atras da peca)
        depth = min(0.3 * side, 0.45 * span) if mov == "dobradica" else min(0.8 * side, 0.6 * span)
    _, contact = cap_hole(body, before, n_out, depth, fill="interior" if thin else "media")
    for piece, pname in split_instances(part, int(p.get("quantidade") or 1), p["nome"]):
        if piece is not part:
            c, n, verts, area = face_stats(piece)
            if SOLID:
                n = outward_normal(piece, c - center)
            if n.length > 1e-6 and thin:
                n_out = facing(n.normalized() if n.normalized().dot(n_out) > 0 else -n.normalized())
            side = math.sqrt(area)
        # a peca: fina -> espessura para dentro; macica -> tampa os furos
        if thin and not SOLID:
            # verso e borda da peca com a cor mediana dela (a cavidade atras e que fica escura)
            bmp = bmesh.new()
            bmp.from_mesh(piece.data)
            vname = fill_material(piece, bmp, bmp.faces, tag="verso")
            bmp.free()
            mi = next(i for i, m in enumerate(piece.data.materials) if m is not None and m.name == vname)
            mod = piece.modifiers.new("solid", "SOLIDIFY")
            mod.thickness = max(0.004, min(0.05, 0.04 * side))
            mod.offset = -1
            mod.use_rim = True
            mod.use_even_offset = False         # (o "even" estoura em vertices quase dobrados: pontas de metros)
            mod.thickness_clamp = 1.0
            mod.material_offset = mi
            mod.material_offset_rim = mi
            bpy.context.view_layer.objects.active = piece
            bpy.ops.object.modifier_apply(modifier=mod.name)
        else:
            cap_hole(piece, set(), n_out, 0.0, fill="media")
        if depth > 0:
            zs = [v.co.z for v in piece.data.vertices]
            cav[piece.name_full] = {"c": c.copy(), "n": n_out.copy(), "depth": depth, "zmin": min(zs), "zmax": max(zs)}
        ct = contact
        if ct is not None and ct.dot(c - center) < 0:
            ct = -ct
        objs[pname] = (piece, p, c, n_out, verts, ct)

# ---------------------------------------------------------------- pivos, eixos e animacoes
body.name = body.data.name = "corpo"
out["nos"]["corpo"] = {"movimento": "corpo"}
Z = Vector((0, 0, 1))


def key_quat(obj, frame, q):
    obj.rotation_quaternion = q
    obj.keyframe_insert(data_path="rotation_quaternion", frame=frame)


for name, (obj, p, c, n_out, verts, contact) in objs.items():
    mov = p.get("movimento", "fixo")
    info = {"movimento": mov}
    pivot, axis, anim = c.copy(), None, None
    if mov == "dobradica":
        vertical = abs(n_out.dot(Z)) < 0.8
        if vertical:
            up = (Z - n_out * n_out.dot(Z)).normalized()
        else:                                   # tampa/alcapao: "cima" = para tras (longe da frente)
            up = (-front - n_out * n_out.dot(-front)).normalized()
        right = (-n_out).cross(up).normalized()
        lado = (p.get("lado") or "esquerda").lower()
        if lado == "fora":
            lado = "esquerda" if (c - center).dot(right) < 0 else "direita"
        if lado == "tras":
            lado = "cima"
        proj_r = np.array([(v - c).dot(right) for v in verts])
        proj_u = np.array([(v - c).dot(up) for v in verts])
        lo_r, hi_r = np.percentile(proj_r, [2, 98])       # (percentil: faces soltas nao puxam a dobradica)
        lo_u, hi_u = np.percentile(proj_u, [2, 98])
        if lado in ("esquerda", "direita"):
            pivot = c + right * float(lo_r if lado == "esquerda" else hi_r)
            axis = up
        else:
            pivot = c + up * float(hi_u if lado == "cima" else lo_u)
            axis = right
        axis, aname = snap(axis)
        sgn = 1.0 if axis.cross(c - pivot).dot(n_out) > 0 else -1.0
        ang = float(p.get("angulo_max") or (100 if lado in ("esquerda", "direita") else 80))
        info.update({"lado": lado, "abre_graus": round(sgn * ang, 1)})
        anim = f"abrir_{name}"
    elif mov == "gira":
        X = np.array([list(v) for v in verts])
        mu = X.mean(0)
        w, U = np.linalg.eigh(np.cov((X - mu).T))
        pca = Vector(U[:, 0].tolist())                        # menor variancia = normal do disco
        out_dir = (c - center).normalized() if (c - center).length > 1e-6 else Vector((0, 0, 1))
        # props de jogo saem alinhados aos eixos: o eixo de giro e o eixo do mundo que mais concorda com o contato
        # com o corpo (haste do registro, cubo da helice, eixo da roda), o PCA da peca e a direcao corpo -> peca.
        # O agente pode forcar com "eixo".
        evid = [(pca, 1.0), (out_dir, 0.5)] + ([(contact, 1.0)] if contact is not None else [])
        worlds = [Vector((1, 0, 0)), Vector((0, 1, 0)), Vector((0, 0, 1))]
        axis = max(worlds, key=lambda w_: sum(wt * abs(v.dot(w_)) for v, wt in evid)).copy()
        if p.get("eixo") in ("x", "y", "z"):
            axis = g2b({"x": (1, 0, 0), "y": (0, 1, 0), "z": (0, 0, 1)}[p["eixo"]])
        if axis.dot(c - center) < 0:
            axis = -axis
        Y = (X - mu) @ U
        mid = (Y.max(0) + Y.min(0)) / 2
        mid[0] = 0.0
        pivot = Vector((mu + U @ mid).tolist())
        # (pecas que giram em props de jogo quase sempre giram num eixo do mundo; o PCA de uma peca irregular
        # sai torto alguns graus: tolerancia maior aqui; o agente pode forcar com "eixo")
        axis, aname = snap(axis)
        anim = f"girar_{name}"
    elif mov == "desliza":
        axis = n_out.copy()                    # (gaveta: para fora; porta de correr: o agente passa "eixo")
        if p.get("eixo") in ("x", "y", "z"):
            axis = g2b({"x": (1, 0, 0), "y": (0, 1, 0), "z": (0, 0, 1)}[p["eixo"]])
            if axis.dot(n_out) < -1e-6:
                axis = -axis
        axis, aname = snap(axis)
        dist = float(p.get("distancia_m") or 0.5 * min(dims) * 0.8)
        info["distancia_m"] = round(dist, 3)
        anim = f"abrir_{name}"
    else:
        aname = None
    # origem no pivo, sem rotacao
    obj.data.transform(Matrix.Translation(-pivot))
    obj.location = pivot
    obj.rotation_mode = "QUATERNION"
    info["pivo"] = b2g(pivot)
    if axis is not None:
        info["eixo"] = b2g(axis)
        info["eixo_nome"] = aname
    if anim:
        if mov == "dobradica":
            key_quat(obj, 1, Quaternion())
            key_quat(obj, FPS + 1, Quaternion(axis, math.radians(info["abre_graus"])))
        elif mov == "gira":
            for i in range(5):
                key_quat(obj, 1 + i * FPS // 2, Quaternion(axis, math.radians(90 * i)))
        elif mov == "desliza":
            obj.location = pivot
            obj.keyframe_insert(data_path="location", frame=1)
            obj.location = pivot + axis * info["distancia_m"]
            obj.keyframe_insert(data_path="location", frame=FPS + 1)
            obj.location = pivot
        obj.animation_data.action.name = anim + ("-loop" if mov == "gira" else "")
        info["animacao"] = anim
        info["laco"] = mov == "gira"
    out["nos"][name] = info

# ---------------------------------------------------------------- efeitos
fx_parts = [(ki + 1, p) for ki, p in enumerate(PARTS) if p.get("movimento") == "efeito"]
all_objs = [body] + [o for o, *_ in objs.values()]
for k, p in fx_parts:
    hits = []
    for o in all_objs:
        vals = np.zeros(len(o.data.polygons), np.int32)
        o.data.attributes["fx"].data.foreach_get("value", vals)
        mats = np.zeros(len(o.data.polygons), np.int32)
        o.data.polygons.foreach_get("material_index", mats)
        inner = [i for i, m in enumerate(o.data.materials) if m is not None and (m.name == "interior" or
                 m.name.startswith(("verso_", "preenchimento_")))]
        sel = np.flatnonzero((vals == k) & ~np.isin(mats, inner))
        if len(sel):
            hits.append((o, sel))
    if not hits:
        out["faltaram"].append(p["nome"])
        continue
    owner, sel = max(hits, key=lambda h: len(h[1]))
    c, n, _, _ = face_stats(owner, sel)
    n = n.normalized() if n.length > 1e-6 else Vector((0, 0, 1))
    e = bpy.data.objects.new(f"fx_{p['nome']}", None)
    e.empty_display_type = "SPHERE"
    e.empty_display_size = 0.03
    bpy.context.scene.collection.objects.link(e)
    behind = cav.get(owner.name_full) if owner is not body else None
    if behind is not None:
        # a regiao e uma janela numa porta/gaveta: o fogo de verdade fica dentro, no corpo, perto do fundo da
        # cavidade e da parte de baixo da boca, com +Y para cima (aparece com a porta aberta e nao vai junto)
        n_o = behind["n"]
        pos = behind["c"] - n_o * (0.6 * behind["depth"])
        if abs(n_o.z) < 0.8:
            pos.z = behind["zmin"] + 0.25 * (behind["zmax"] - behind["zmin"])
        e.parent = None
        e.location = pos
        n = Z.copy()
    else:
        e.parent = owner if owner is not body else None
        e.location = c + n * 0.005          # (local ao dono: a origem dele e o pivo, sem rotacao)
    e.rotation_mode = "QUATERNION"
    e.rotation_quaternion = n.to_track_quat("Z", "Y")
    # emissao na regiao: copia do material com a cor da textura ligada a emissao
    for o, s in hits:
        made = {}
        for fi in s:
            poly = o.data.polygons[int(fi)]
            src_m = o.data.materials[poly.material_index]
            if src_m is None:
                continue
            if src_m.name not in made:
                em = src_m.copy()
                em.name = f"{src_m.name}_emissao_{p['nome']}"
                bs = next((nd for nd in em.node_tree.nodes if nd.type == "BSDF_PRINCIPLED"), None)
                if bs is not None:
                    lk = bs.inputs["Base Color"].links
                    if lk:
                        em.node_tree.links.new(lk[0].from_socket, bs.inputs["Emission Color"])
                    else:
                        bs.inputs["Emission Color"].default_value = bs.inputs["Base Color"].default_value
                    bs.inputs["Emission Strength"].default_value = 4.0
                o.data.materials.append(em)
                made[src_m.name] = len(o.data.materials) - 1
            poly.material_index = made[src_m.name]
    out["nos"][e.name] = {"movimento": "efeito", "pai": e.parent.name if e.parent is not None else None,
                          "posicao": b2g(e.location), "normal": b2g(n), "emissivo": True,
                          "faces": int(sum(len(s) for _, s in hits))}
    if behind is not None:
        out["nos"][e.name]["atras_de"] = owner.name
        out["nos"][e.name]["janela"] = owner.name       # (a regiao que brilha fica na peca)

# ---------------------------------------------------------------- exportar
# o verso das pecas finas, as cavidades e o que foi absorvido passam a conta estimada: o corpo paga o excesso
total = sum(tris_of(o) for o in [body] + [o for o, *_ in objs.values()])
if total > max_tris:
    bt = tris_of(body)
    mod = body.modifiers.new("dec2", "DECIMATE")
    mod.decimate_type = "COLLAPSE"
    mod.ratio = max(0.3, (bt - (total - max_tris) * 1.02) / bt)
    mod.use_collapse_triangulate = True
    bpy.context.view_layer.objects.active = body
    bpy.ops.object.modifier_apply(modifier=mod.name)
for o in [body] + [o for o, *_ in objs.values()]:
    bpy.context.view_layer.objects.active = o
    for x in bpy.context.scene.objects:
        x.select_set(x is o)
    bpy.ops.object.shade_auto_smooth(angle=1.0472)
    out["nos"][o.name]["tris"] = tris_of(o)
scene = bpy.context.scene
scene.render.fps = FPS
scene.frame_start, scene.frame_end = 1, 2 * FPS + 1
scene.frame_set(1)
bpy.ops.export_scene.gltf(filepath=dst, export_format="GLB", use_selection=False, export_yup=True,
                          export_apply=True, export_animations=True, export_animation_mode="ACTIONS")
out["tris"] = sum(v.get("tris", 0) for v in out["nos"].values())
out["tris_in"] = st["tris_in"]
out["label_match_max_dist"] = st["label_match_max_dist"]
if posed_path:          # pose animada (porta aberta, registro 1/4 de volta) sem animacoes, para a previa
    for name, (obj, p, *_r) in objs.items():
        info = out["nos"][name]
        if p.get("movimento") == "dobradica":
            obj.animation_data_clear()
            obj.rotation_quaternion = Quaternion(g2b(info["eixo"]), math.radians(info["abre_graus"]))
        elif p.get("movimento") == "gira":
            obj.animation_data_clear()
            obj.rotation_quaternion = Quaternion(g2b(info["eixo"]), math.radians(45))
        elif p.get("movimento") == "desliza":
            obj.animation_data_clear()
            obj.location = obj.location + g2b(info["eixo"]) * info["distancia_m"]
    bpy.ops.export_scene.gltf(filepath=posed_path, export_format="GLB", use_selection=False, export_yup=True,
                              export_apply=True, export_animations=False)
    for name, (obj, p, *_r) in objs.items():       # (de volta ao repouso)
        obj.rotation_quaternion = Quaternion()
        obj.location = g2b(out["nos"][name]["pivo"])
if colored_path:        # cada parte numa cor (corpo cinza), para conferir o corte
    for i, o in enumerate([body] + [o for o, *_ in objs.values()]):
        m = bpy.data.materials.new(f"cor_{o.name}")
        m.use_nodes = True
        b = m.node_tree.nodes.get("Principled BSDF")
        b.inputs["Base Color"].default_value = (*COLORS[i % len(COLORS)], 1)
        b.inputs["Roughness"].default_value = 0.6
        o.data.materials.clear()
        o.data.materials.append(m)
    bpy.ops.export_scene.gltf(filepath=colored_path, export_format="GLB", use_selection=False, export_yup=True,
                              export_apply=True, export_animations=False)
json.dump(out, open(out_json, "w"), indent=1, ensure_ascii=False)
print("PARTS-OK", json.dumps({k: v for k, v in out.items() if k != "nos"}))
