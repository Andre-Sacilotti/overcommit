"""Acha partes nomeadas numa malha texturizada, para depois cortar e animar (blender_parts.py).

Como: parts_render.py renderiza a malha de varias vistas com o id da face por pixel. Aqui, em cada vista, o Qwen3-VL
recebe a lista de partes (nome + descricao) e devolve as caixas das que aparecem; o SAM 2 transforma cada caixa em
mascara. Cada face vota pela fracao dos seus pixels dentro da mascara, contando so as vistas em que a parte foi achada.
Depois limpa no grafo de vizinhanca: fica a maior componente (ou as `quantidade` maiores) e os buracos pequenos do
corpo cercados pela parte (a janelinha da porta) entram nela. Partes com movimento "efeito" (fogo, fumaca, luz) nao
competem com as outras: viram uma regiao a parte.

Uso (env ag-seg): python parts_find.py --mesh raw.glb --views views.npz --parts parts.json --out DIR [--ref ref_rgba.png]
parts.json: [{"nome": "porta", "descricao": "round door with a small window", "movimento": "dobradica"}, ...]
Saida: DIR/labels.npz (centroides das faces no frame do glTF, rotulo por face: 0 = corpo, k = parte k; fx por face),
DIR/parts_find.json (por parte: vistas, faces, componentes, centro e normal), DIR/views.jpg e DIR/labels.jpg."""
from __future__ import annotations

import argparse
import json
import math
import os
import re
import time
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw

VLM = "Qwen/Qwen3-VL-4B-Instruct"
SAM = "facebook/sam2.1-hiera-large"
PALETTE = [(200, 200, 200), (230, 70, 50), (60, 140, 230), (250, 190, 40), (90, 200, 110), (180, 90, 220),
           (240, 130, 190), (60, 200, 200), (150, 110, 60)]


def view_dir(az, el):
    a, e = math.radians(az), math.radians(el)
    return np.array([math.sin(a) * math.cos(e), math.sin(e), math.cos(a) * math.cos(e)], np.float32)


def ask_prompt(parts):
    lines = [f'- "{p["nome"]}": {p["descricao"]}' for p in parts]
    return ("This is a render of a single 3D object. Find these parts of the object:\n" + "\n".join(lines) +
            "\nFor every part that is visible in this image, give a tight bounding box around that part only "
            "(never around the whole object). If a part has several visible instances, box each one. Skip parts "
            "that are not visible. Answer only with a JSON list like "
            '[{"label": "<part name>", "bbox_2d": [x1, y1, x2, y2]}].')


def parse_boxes(text, names, w, h):
    m = re.search(r"\[.*\]", text, re.S)
    if not m:
        return []
    try:
        items = json.loads(m.group(0))
    except json.JSONDecodeError:
        items = [json.loads(x) for x in re.findall(r"\{[^{}]*\}", m.group(0)) if x]
    out = []
    for it in items if isinstance(items, list) else []:
        if not isinstance(it, dict) or "bbox_2d" not in it:
            continue
        lab = str(it.get("label", "")).strip().strip('"').lower()
        k = next((i for i, n in enumerate(names) if n.lower() == lab), None)
        if k is None:
            k = next((i for i, n in enumerate(names) if n.lower() in lab or lab in n.lower()), None)
        if k is None:
            continue
        x0, y0, x1, y1 = [float(v) for v in it["bbox_2d"][:4]]
        # Qwen3-VL: coordenadas relativas 0-1000
        b = np.array([x0 / 1000 * w, y0 / 1000 * h, x1 / 1000 * w, y1 / 1000 * h])
        if b[2] - b[0] > 2 and b[3] - b[1] > 2:
            out.append((k, b))
    return out


def components(adj_pairs, mask):
    """Componentes conexas das faces em `mask` (grafo de vizinhanca por aresta)."""
    from scipy.sparse import coo_matrix
    from scipy.sparse.csgraph import connected_components
    idx = np.flatnonzero(mask)
    if len(idx) == 0:
        return idx, np.zeros(0, int)
    pos = -np.ones(len(mask), int)
    pos[idx] = np.arange(len(idx))
    a, b = adj_pairs[:, 0], adj_pairs[:, 1]
    k = mask[a] & mask[b]
    g = coo_matrix((np.ones(k.sum()), (pos[a[k]], pos[b[k]])), shape=(len(idx), len(idx)))
    _, lab = connected_components(g, directed=False)
    return idx, lab


def cleanup(labels, k, keep_n, adj, areas):
    """Parte k: fica com as `keep_n` maiores componentes (por area); ilhas do corpo cercadas por ela (>= 80% da
    borda; separadas do resto do corpo) entram nela: o painel do meio de uma porta de moldura, o puxador, a
    janelinha. O tamanho so limita a 1.5x a area da parte (a moldura de uma porta almofadada tem menos area que o
    painel)."""
    idx, lab = components(adj, labels == k)
    if len(idx) == 0:
        return labels, 0
    sizes = np.bincount(lab, weights=areas[idx])
    order = np.argsort(-sizes)
    good = [c for c in order[:keep_n] if sizes[c] >= 0.15 * sizes[order[0]]]
    labels[idx[~np.isin(lab, good)]] = 0
    part_area = sizes[good].sum()
    idx2, lab2 = components(adj, labels == 0)
    if len(idx2):
        s2 = np.bincount(lab2, weights=areas[idx2])
        big = np.argmax(s2)
        comp = -np.ones(len(labels), int)
        comp[idx2] = lab2
        a_, b_ = adj[:, 0], adj[:, 1]
        for c in range(len(s2)):
            if c == big or s2[c] >= 1.5 * part_area:
                continue
            # so entra se a ilha estiver cercada pela parte k (vizinhos do outro lado da borda)
            ia, ib = comp[a_] == c, comp[b_] == c
            nb = np.concatenate([b_[ia & ~ib], a_[ib & ~ia]])
            if len(nb) and (labels[nb] == k).mean() >= 0.8:
                labels[idx2[lab2 == c]] = k
    return labels, len(good)


def smooth(labels, adj, iters=2):
    """Filtro de maioria: uma face cujos vizinhos (>= 2) concordam num rotulo diferente adota esse rotulo."""
    nf = len(labels)
    nb = [[] for _ in range(nf)]
    for a, b in adj:
        nb[a].append(b)
        nb[b].append(a)
    for _ in range(iters):
        new = labels.copy()
        for f in range(nf):
            if len(nb[f]) < 2:
                continue
            vals, cnt = np.unique(labels[nb[f]], return_counts=True)
            j = np.argmax(cnt)
            if vals[j] != labels[f] and cnt[j] >= 2:
                new[f] = vals[j]
        labels = new
    return labels


def sheet(imgs, cols, w):
    rows = math.ceil(len(imgs) / cols)
    s = Image.new("RGB", (cols * w, rows * w), (255, 255, 255))
    for i, im in enumerate(imgs):
        s.paste(im.resize((w, w), Image.LANCZOS), ((i % cols) * w, (i // cols) * w))
    return s


def front_view(ref, images, fids):
    """A vista mais parecida com a imagem de referencia (silhueta + tons): a "frente" do objeto."""
    def crop(mask, gray):
        ys, xs = np.nonzero(mask)
        box = (xs.min(), ys.min(), xs.max() + 1, ys.max() + 1)
        m = np.asarray(Image.fromarray(mask).crop(box).resize((96, 96))) > 0
        g = np.asarray(Image.fromarray(gray).crop(box).resize((96, 96)), np.float32)
        return m, g
    rr = Image.open(ref).convert("RGBA")
    r, rg = crop(np.asarray(rr)[..., 3] > 127, np.asarray(rr.convert("L")))
    best = (-9.0, 0, 0.0, 0.0)
    for vi in range(len(images)):
        s, sg = crop(fids[vi] >= 0, np.asarray(Image.fromarray(images[vi]).convert("L")))
        iou = (r & s).sum() / max(1, (r | s).sum())
        u = r & s
        x, y = rg[u] - rg[u].mean(), sg[u] - sg[u].mean()
        ncc = float((x * y).sum() / (np.sqrt((x * x).sum() * (y * y).sum()) + 1e-6))
        best = max(best, (float(iou) + ncc, vi, float(iou), ncc))
    return best


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--mesh", required=True)
    ap.add_argument("--views", required=True)
    ap.add_argument("--parts", required=True)
    ap.add_argument("--out", required=True, type=Path)
    ap.add_argument("--ref", default=None)
    ap.add_argument("--gpu", default=None)
    ap.add_argument("--vote-th", type=float, default=0.4)
    ap.add_argument("--max-mask", type=float, default=0.6)
    ap.add_argument("--batch", type=int, default=4)
    a = ap.parse_args()
    if a.gpu is not None:
        os.environ["CUDA_VISIBLE_DEVICES"] = a.gpu
    import torch
    import trimesh
    from transformers import AutoModelForImageTextToText, AutoProcessor, Sam2Model, Sam2Processor

    a.out.mkdir(parents=True, exist_ok=True)
    parts = json.loads(Path(a.parts).read_text())
    names = [p["nome"] for p in parts]
    t0 = time.time()
    rep = {"parts": {}}
    V = np.load(a.views)
    images, fids, views = V["images"], V["fid"], V["views"]
    rep["views"] = len(images)
    mesh = trimesh.load(a.mesh, force="mesh", process=False)
    nf = len(mesh.faces)
    assert nf == int(V["faces"]), "a malha nao e a mesma das vistas"
    adj_mesh = mesh.copy()
    adj_mesh.merge_vertices(merge_tex=True, merge_norm=True)      # (as costuras de UV nao cortam a vizinhanca)
    adj = np.asarray(adj_mesh.face_adjacency)
    areas = np.asarray(mesh.area_faces)
    dev = "cuda"

    # 1) caixas: o VLM olha todas as vistas
    proc = AutoProcessor.from_pretrained(VLM)
    vlm = AutoModelForImageTextToText.from_pretrained(VLM, dtype=torch.bfloat16).to(dev).eval()
    rep["vlm_load_s"] = round(time.time() - t0, 1)
    t1 = time.time()
    q = ask_prompt(parts)
    boxes_per_view, raw = [], []
    proc.tokenizer.padding_side = "left"
    for b0 in range(0, len(images), a.batch):         # (varias vistas por geracao: o decode e o gargalo)
        imgs = [Image.fromarray(images[vi]) for vi in range(b0, min(len(images), b0 + a.batch))]
        msgs = [[{"role": "user", "content": [{"type": "image", "image": im}, {"type": "text", "text": q}]}]
                for im in imgs]
        inp = proc.apply_chat_template(msgs, tokenize=True, add_generation_prompt=True, return_dict=True,
                                       return_tensors="pt", padding=True).to(dev)
        with torch.no_grad():
            out = vlm.generate(**inp, max_new_tokens=60 + 45 * len(parts), do_sample=False)
        texts = proc.batch_decode(out[:, inp["input_ids"].shape[1]:], skip_special_tokens=True)
        for im, text in zip(imgs, texts):
            raw.append(text)
            boxes_per_view.append(parse_boxes(text, names, im.width, im.height))
    rep["vlm_s"] = round(time.time() - t1, 1)
    rep["vlm_peak_gib"] = round(torch.cuda.max_memory_allocated() / 2 ** 30, 2)
    del vlm
    torch.cuda.empty_cache()

    # 2) mascaras (SAM 2) e votos por face
    t2 = time.time()
    sproc = Sam2Processor.from_pretrained(SAM)
    sam = Sam2Model.from_pretrained(SAM).to(dev).eval()
    P = len(parts)
    inside = np.zeros((nf, P), np.float32)
    seen = np.zeros((nf, P), np.float32)
    hits = np.zeros(P, int)
    overlays = []
    for vi in range(len(images)):
        img = Image.fromarray(images[vi])
        fid = fids[vi]
        fg = fid >= 0
        vis_cnt = np.bincount(fid[fg], minlength=nf)
        vis = vis_cnt >= 2
        ov = img.copy()
        bx = boxes_per_view[vi]
        if bx:
            inp = sproc(images=img, input_boxes=[[b.tolist() for _, b in bx]], return_tensors="pt").to(dev)
            with torch.no_grad():
                out = sam(**inp, multimask_output=True)
            masks = sproc.post_process_masks(out.pred_masks.cpu(), inp["original_sizes"])[0]   # (caixas, 3, H, W)
            ious = out.iou_scores[0].float().cpu().numpy()
            per_part = {}
            for bi, ((k, b), mm) in enumerate(zip(bx, masks)):
                # das 3 mascaras, a que melhor preenche a caixa sem vazar (a porta inteira, nao so o aro)
                x0, y0, x1, y1 = [int(round(v)) for v in b]
                inb = np.zeros_like(fg)
                inb[max(0, y0):y1, max(0, x0):x1] = True
                inb &= fg
                best, m = -9.0, None
                for j in range(mm.shape[0]):
                    c = mm[j].numpy().astype(bool) & fg
                    if not c.any():
                        continue
                    s = (c & inb).sum() / max(1, inb.sum()) - 2.0 * (c & ~inb).sum() / c.sum() + 0.2 * ious[bi, j]
                    if s > best:
                        best, m = s, c
                if m is None:
                    continue
                if m.sum() > a.max_mask * fg.sum():          # (a mascara do objeto inteiro nao e a parte)
                    continue
                per_part[k] = per_part.get(k, np.zeros_like(m)) | m
            draw = ImageDraw.Draw(ov)
            for k, m in per_part.items():
                hits[k] += 1
                in_cnt = np.bincount(fid[m], minlength=nf)
                inside[vis, k] += in_cnt[vis] / vis_cnt[vis]
                seen[vis, k] += 1
                col = PALETTE[1 + k % (len(PALETTE) - 1)]
                ov = Image.composite(Image.blend(ov, Image.new("RGB", img.size, col), 0.5), ov,
                                     Image.fromarray(m.astype(np.uint8) * 255))
                draw = ImageDraw.Draw(ov)
            for k, b in bx:
                draw.rectangle(b.tolist(), outline=PALETTE[1 + k % (len(PALETTE) - 1)], width=3)
        overlays.append(ov)
    rep["sam_s"] = round(time.time() - t2, 1)

    # 3) rotulos por face
    score = np.where(seen > 0, inside / np.maximum(seen, 1), 0)
    geo = [k for k, p in enumerate(parts) if p.get("movimento") != "efeito"]
    fx = [k for k, p in enumerate(parts) if p.get("movimento") == "efeito"]
    labels = np.zeros(nf, np.int16)
    if geo:
        sg = score[:, geo]
        best = np.argmax(sg, 1)
        ok = sg[np.arange(nf), best] >= a.vote_th
        labels[ok] = np.array(geo)[best[ok]] + 1
    labels = smooth(labels, adj)
    fxl = np.zeros(nf, np.int16)
    if fx:
        sf = score[:, fx]
        best = np.argmax(sf, 1)
        ok = sf[np.arange(nf), best] >= a.vote_th
        fxl[ok] = np.array(fx)[best[ok]] + 1
    for k, p in enumerate(parts):
        lab = labels if k in geo else fxl
        lab, ncomp = cleanup(lab, k + 1, int(p.get("quantidade", 1)), adj, areas)
        sel = lab == k + 1
        info = {"movimento": p.get("movimento"), "views_found": int(hits[k]), "faces": int(sel.sum()),
                "area_frac": round(float(areas[sel].sum() / areas.sum()), 4), "components": ncomp}
        if sel.any():
            w = areas[sel]
            info["center"] = ((mesh.triangles_center[sel] * w[:, None]).sum(0) / w.sum()).round(4).tolist()
            nrm = (mesh.face_normals[sel] * w[:, None]).sum(0)
            info["normal"] = (nrm / (np.linalg.norm(nrm) + 1e-9)).round(3).tolist()
        else:
            info["missing"] = True
        rep["parts"][p["nome"]] = info
    if a.ref and Path(a.ref).exists():
        s, vi, iou, ncc = front_view(a.ref, images, fids)
        rep["front"] = {"view": vi, "az_el": views[vi].tolist(), "iou": round(iou, 3), "ncc": round(ncc, 3),
                        "dir": view_dir(*views[vi]).round(4).tolist()}
    lab_imgs = []
    for vi in (0, 3, 6, 9):
        fid = fids[vi]
        base = images[vi].astype(np.float32)
        on = fid >= 0
        colr = np.array(PALETTE, np.float32)[np.where(on, labels[np.maximum(fid, 0)], 0) % len(PALETTE)]
        mix = np.where(on[..., None], base * 0.35 + colr * 0.65, 255)
        fxm = on & (fxl[np.maximum(fid, 0)] > 0)
        mix[fxm] = mix[fxm] * 0.4 + np.array([255, 150, 0]) * 0.6
        lab_imgs.append(Image.fromarray(mix.clip(0, 255).astype(np.uint8)))
    sheet(overlays, 4, 256).save(a.out / "views.jpg", quality=85)
    sheet(lab_imgs, 4, 384).save(a.out / "labels.jpg", quality=88)
    (a.out / "vlm_raw.json").write_text(json.dumps(raw, indent=1, ensure_ascii=False))
    np.savez_compressed(a.out / "labels.npz", centroids=mesh.triangles_center.astype(np.float32), labels=labels,
                        fx=fxl, names=np.array(names))
    rep["total_s"] = round(time.time() - t0, 1)
    rep["peak_gib"] = round(torch.cuda.max_memory_allocated() / 2 ** 30, 2)
    (a.out / "parts_find.json").write_text(json.dumps(rep, indent=1, ensure_ascii=False))
    print(json.dumps(rep, ensure_ascii=False))


if __name__ == "__main__":
    main()
