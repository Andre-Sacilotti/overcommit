"""Vistas de uma malha texturizada com o id da face por pixel (rasterizador do Hunyuan3D-2.1), para achar partes
(parts_find.py). Uso (env ag-hy21): python parts_render.py --mesh raw.glb --out views.npz [--gpu 1]
Saida: views.npz com images (V, H, W, 3) uint8, fid (V, H, W) int32 (-1 = fundo), views (V, 2) azimute/elevacao."""
from __future__ import annotations

import argparse
import math
import os
import time

import numpy as np
from PIL import Image

RES = 768
VIEWS = [(az, 20) for az in range(0, 360, 30)] + [(az, 55) for az in (45, 135, 225, 315)]


def look_at(eye, target, up=(0.0, 1.0, 0.0)):
    f = target - eye
    f = f / np.linalg.norm(f)
    s = np.cross(f, up)
    s = s / np.linalg.norm(s)
    u = np.cross(s, f)
    m = np.eye(4, dtype=np.float32)
    m[0, :3], m[1, :3], m[2, :3] = s, u, -f
    m[:3, 3] = -m[:3, :3] @ eye
    return m


def perspective(fovy_deg, near, far):
    t = 1.0 / math.tan(math.radians(fovy_deg) / 2)
    return np.array([[t, 0, 0, 0], [0, t, 0, 0], [0, 0, -(far + near) / (far - near), -2 * far * near / (far - near)],
                     [0, 0, -1, 0]], np.float32)


def view_dir(az, el):
    a, e = math.radians(az), math.radians(el)
    return np.array([math.sin(a) * math.cos(e), math.sin(e), math.cos(a) * math.cos(e)], np.float32)


class Renderer:
    """Id da face por pixel + cor (textura base com uma luz simples), na GPU."""

    def __init__(self, mesh, dev):
        import torch
        self.torch, self.dev = torch, dev
        self.v = torch.tensor(mesh.vertices, dtype=torch.float32, device=dev)
        self.f = torch.tensor(mesh.faces, dtype=torch.int32, device=dev)
        self.fn = torch.tensor(mesh.face_normals, dtype=torch.float32, device=dev)
        self.uv = self.tex = None
        vis = mesh.visual
        img = getattr(getattr(vis, "material", None), "baseColorTexture", None)
        if img is None:
            img = getattr(getattr(vis, "material", None), "image", None)
        if getattr(vis, "uv", None) is not None and img is not None:
            self.uv = torch.tensor(np.asarray(vis.uv), dtype=torch.float32, device=dev)
            t = np.asarray(img.convert("RGB"), np.float32) / 255.0
            self.tex = torch.tensor(t, device=dev).permute(2, 0, 1)[None]
        lo, hi = mesh.bounds
        self.center = ((lo + hi) / 2).astype(np.float32)
        self.radius = float(np.linalg.norm(hi - lo) / 2)

    def render(self, az, el):
        import custom_rasterizer as cr
        torch = self.torch
        d = view_dir(az, el)
        fov = 40.0
        dist = self.radius / math.sin(math.radians(fov) / 2) * 1.05
        eye = self.center + d * dist
        mvp = perspective(fov, dist * 0.2, dist * 3) @ look_at(eye, self.center)
        vh = torch.cat([self.v, torch.ones_like(self.v[:, :1])], 1)
        clip = vh @ torch.tensor(mvp, device=self.dev).t()
        fid, bary = cr.rasterize(clip[None], self.f, (RES, RES))
        fid = torch.flip(fid, [0]).long()            # (a linha 0 do rasterizador e a de baixo)
        bary = torch.flip(bary, [0])
        hit = fid > 0
        f0 = (fid - 1).clamp(min=0)
        col = torch.ones(RES, RES, 3, device=self.dev)
        if self.tex is not None:
            tri = self.f.long()[f0]                                    # (H, W, 3)
            uv = (bary[..., None] * self.uv[tri]).sum(-2)             # (H, W, 2)
            grid = torch.stack([uv[..., 0] * 2 - 1, (1 - uv[..., 1]) * 2 - 1], -1)[None]
            base = torch.nn.functional.grid_sample(self.tex, grid, align_corners=False)[0].permute(1, 2, 0)
        else:
            base = torch.full((RES, RES, 3), 0.7, device=self.dev)
        n = self.fn[f0]
        light = torch.tensor(d + np.array([0.3, 0.8, 0.2], np.float32), device=self.dev)
        light = light / light.norm()
        shade = 0.62 + 0.38 * (n @ light).clamp(min=0)
        col = torch.where(hit[..., None], base * shade[..., None], col)
        img = Image.fromarray((col.clamp(0, 1) * 255).byte().cpu().numpy())
        return img, (fid - 1).cpu().numpy()   # -1 = fundo


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--mesh", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--gpu", default=None)
    a = ap.parse_args()
    if a.gpu is not None:
        os.environ["CUDA_VISIBLE_DEVICES"] = a.gpu
    import trimesh
    t = time.time()
    mesh = trimesh.load(a.mesh, force="mesh", process=False)
    r = Renderer(mesh, "cuda")
    imgs, fids = [], []
    for az, el in VIEWS:
        img, fid = r.render(az, el)
        imgs.append(np.asarray(img))
        fids.append(fid.astype(np.int32))
    np.savez_compressed(a.out, images=np.stack(imgs), fid=np.stack(fids), views=np.array(VIEWS, np.float32),
                        faces=np.int64(len(mesh.faces)))
    print(f'{{"render_s": {time.time() - t:.1f}, "views": {len(VIEWS)}}}')


if __name__ == "__main__":
    main()
