// asset-gen (opencode 2.3): tool `gerar_asset` - um modelo 3D (GLB) ou uma textura PBR tileable gerados na GPU local
// pelo orquestrador (orq/assetgen.py). Precisa reiniciar o opencode para carregar.
//
// Como: POST :8080/v1/assets/generate {async: true} cria o job e devolve o id; o plugin consulta
// GET /v1/assets/jobs/<id> a cada 3 s (nenhum pedido HTTP fica minutos aberto) e mostra a fase no titulo da tool.
// Se o agente for interrompido, DELETE no job: o subprocesso morre e a GPU e solta.
// Enquanto o job roda, o LLM local sai da GPU (o motor guarda as conversas no disco) e volta sozinho depois; os
// pedidos que chegam no meio esperam na fila do orquestrador.
import { existsSync } from "node:fs"
import { dirname, join, relative } from "node:path"
import { Schema } from "effect"

const BASE = (process.env.ORQ_URL || "http://127.0.0.1:8080").replace(/\/+$/, "")
const POLL_MS = 3_000
const MAX_MS = 60 * 60 * 1000

const DESCRIPTION =
  "Generate a game asset on the local GPU and save it into the project under assets/generated/<name>-<date>/. " +
  "tipo \"modelo3d\": a single 3D object as a textured GLB (PBR, real-world scale in meters, origin at the bottom " +
  "center, Y up - ready for Godot), plus a 3-view preview PNG. tipo \"textura\": a seamless tileable PBR material " +
  "(albedo, normal in OpenGL convention, roughness, height, ambient occlusion PNGs) plus previews. " +
  "It takes about 1-2 minutes for a texture and 3-8 minutes for a model; the local model is unloaded meanwhile and " +
  "this conversation resumes afterwards. Generate one asset per call and never call it in parallel. " +
  "Write `prompt` in English as a concrete visual description: object type, shape and proportions, materials, " +
  "colors, wear and details (e.g. \"industrial furnace made of rusty riveted steel plates, heavy cast-iron door " +
  "with a small glowing window, short chimney pipe on top, pressure gauge and valves on the side\"). For textures " +
  "describe only the surface (e.g. \"worn oak wooden floor planks with visible grain and small gaps\"). " +
  "After it returns, look at the preview image with the read tool before telling the user it is done. " +
  "ANIMATED PARTS (modelo3d only): pass `partes` to get the model split into separate nodes you can animate in " +
  "Godot - a door that opens on its hinge, a valve or rotor that spins, a drawer that slides, plus effect markers " +
  "(fire, smoke, light). Each part must be visible from the front 3/4 view and must also be described in `prompt`. " +
  "The GLB then has one node per part with its origin on the pivot, the body as node \"corpo\", an " +
  "AnimationPlayer with abrir_<nome> (hinge/slide, 1 s, play backwards to close) and girar_<nome> (spin, loops) - " +
  "it plays ONE animation at a time, so use the partes.gd shipped next to the GLB (the report shows how) to run " +
  "several at once - and an empty node fx_<nome> per effect, child of the part it sits on with local +Y out of the " +
  "surface; when the effect region is a window in a door or drawer, fx_<nome> sits instead inside the cavity behind " +
  "it, on the body, with +Y up. Add GPUParticles3D (ParticleProcessMaterial.direction = Vector3(0, 1, 0)) or " +
  "OmniLight3D under it; the effect region already glows (emissive material, flicker it by animating " +
  "emission_energy_multiplier). partes.json next to the GLB lists every " +
  "node with pivot, axis (Godot coordinates), opening angle and animation name. Parts are cut from a single " +
  "generated mesh: behind an opened door there is a dark closed cavity, not a modeled interior. Adds about 2 min."

const Parte = Schema.Struct({
  nome: Schema.String.annotate({ description: "Node name, short, e.g. \"porta\" (not \"corpo\", that is the body)" }),
  descricao: Schema.String.annotate({
    description: "In English, only this part as it looks, e.g. \"round cast iron door with a small window\"",
  }),
  movimento: Schema.String.annotate({
    description: "\"dobradica\" (door, lid, hatch: opens on a hinge), \"gira\" (valve, wheel, rotor, crank: spins " +
      "on its own axis), \"desliza\" (drawer, sliding gate), \"fixo\" (separate node that does not move) or " +
      "\"efeito\" (fire, smoke, light: a marker plus a glowing region, no separate mesh)",
  }),
  lado: Schema.optional(Schema.String.annotate({
    description: "dobradica: side of the hinge seen from the front - \"esquerda\", \"direita\", \"cima\", " +
      "\"baixo\", \"tras\" or \"fora\" (outer edge, for a pair of doors)",
  })),
  eixo: Schema.optional(Schema.String.annotate({
    description: "gira/dobradica: force the axis \"x\", \"y\" or \"z\" (Godot, Y up) when the guess is wrong",
  })),
  angulo_max: Schema.optional(Schema.Number.annotate({ description: "dobradica: opening angle in degrees (default 100)" })),
  distancia_m: Schema.optional(Schema.Number.annotate({ description: "desliza: travel in meters" })),
  quantidade: Schema.optional(Schema.Number.annotate({
    description: "How many copies of this part the object has (e.g. 2 for a pair of doors), up to 4",
  })),
})

const input = Schema.Struct({
  tipo: Schema.String.annotate({ description: "\"modelo3d\" (3D model, GLB) or \"textura\" (tileable PBR texture)" }),
  prompt: Schema.String.annotate({ description: "Visual description in English (see the tool description)" }),
  tamanho_m: Schema.optional(Schema.Number.annotate({
    description: "modelo3d: real size in meters of the object's largest dimension (e.g. 1.8 for a furnace)",
  })),
  max_tris: Schema.optional(Schema.Number.annotate({
    description: "modelo3d: triangle budget (default 20000; props 2000-10000, hero objects up to 50000)",
  })),
  nome: Schema.optional(Schema.String.annotate({ description: "Short name for the folder/file, e.g. \"fornalha\"" })),
  gerador: Schema.optional(Schema.String.annotate({
    description: "modelo3d: \"hy21\" (Hunyuan3D-2.1: sharper shapes, all sides textured, about 7 min) or " +
      "\"trellis\" (TRELLIS: about 2.5 min, good for organic shapes like rocks and plants). Default: the configured one",
  })),
  rugosidade: Schema.optional(Schema.Number.annotate({
    description: "textura: average roughness 0-1 (0.2 polished metal, 0.5 painted, 0.8 stone/wood; default 0.7)",
  })),
  seed: Schema.optional(Schema.Number.annotate({ description: "Seed, to repeat or vary a result" })),
  partes: Schema.optional(Schema.Array(Parte).annotate({
    description: "modelo3d: up to 8 parts to split out and animate (see the tool description). Example for a " +
      "furnace: [{nome:\"porta\", descricao:\"round cast iron door with a small window\", movimento:\"dobradica\", " +
      "lado:\"esquerda\"}, {nome:\"registro\", descricao:\"red valve handwheel\", movimento:\"gira\"}, " +
      "{nome:\"chamine\", descricao:\"chimney pipe\", movimento:\"fixo\"}, {nome:\"fogo\", " +
      "descricao:\"small glowing window\", movimento:\"efeito\"}]. Requires gerador hy21 (the default)",
  })),
})
const output = Schema.Struct({ ok: Schema.Boolean, dir: Schema.String })

const PHASES = {
  queued: "na fila",
  waiting_gpu: "esperando a GPU (o LLM sai)",
  reference: "imagem de referencia",
  generator: "gerando o modelo 3D",
  texture: "gerando a textura",
  parts: "achando as partes",
  post: "pos-processamento (o LLM volta)",
}

async function call(method, path, body, signal) {
  const res = await fetch(`${BASE}${path}`, {
    method,
    headers: { "Content-Type": "application/json", Accept: "application/json" },
    body: body ? JSON.stringify(body) : undefined,
    signal,
  })
  let data = null
  try {
    data = await res.json()
  } catch {}
  if (!res.ok && res.status !== 202) {
    const msg = data?.error?.message || `HTTP ${res.status}`
    throw new Error(`gerar_asset: ${msg}`)
  }
  return data
}

const sleep = (ms, signal) =>
  new Promise((resolve, reject) => {
    const t = setTimeout(resolve, ms)
    signal?.addEventListener("abort", () => (clearTimeout(t), reject(new Error("interrompido"))), { once: true })
  })

// a pasta do projeto da sessao: o contexto da tool (varias formas conforme a versao), a sessao, o cwd
async function projectDir(ctx, tctx) {
  const d =
    tctx?.directory || tctx?.worktree || tctx?.location?.project?.directory || tctx?.location?.directory || null
  if (d) return d
  try {
    const s = await ctx.session.get({ sessionID: tctx?.sessionID })
    const sd = s?.directory || s?.info?.directory || s?.data?.directory
    if (sd) return sd
  } catch {}
  return process.cwd()
}

function rel(dir, p) {
  return typeof p === "string" && p.startsWith(dir + "/") ? p.slice(dir.length + 1) : p
}

// caminho res:// do arquivo: a partir do project.godot mais proximo acima dele (ou da pasta do projeto)
function resPath(dir, file) {
  for (let d = dirname(file); ; d = dirname(d)) {
    if (existsSync(join(d, "project.godot"))) return "res://" + relative(d, file)
    if (d === dirname(d)) break
  }
  return "res://" + rel(dir, file)
}

// trecho de GDScript com os nomes de verdade (testado no Godot 4.7: porta abre enquanto o registro gira)
function gdscript(dir, r) {
  const nos = r.partes?.nos || {}
  const anims = Object.values(nos).filter((v) => v.animacao)
  const fx = Object.keys(nos).filter((n) => n.startsWith("fx_"))
  const lines = []
  if (anims.length && r.files?.script) {
    lines.push("GDScript (Godot 4): the imported AnimationPlayer plays only one animation at a time (opening a door " +
      "would stop a spinning part), so use partes.gd, which makes one AnimationPlayer per animation:")
    lines.push(`  var anim := preload("${resPath(dir, r.files.script)}").tocadores($Model)   # $Model = the instanced GLB`)
    for (const v of anims.slice(0, 3))
      lines.push(v.laco ? `  anim["${v.animacao}"].play("${v.animacao}")   # loops`
        : `  anim["${v.animacao}"].play("${v.animacao}")   # anim["${v.animacao}"].play_backwards("${v.animacao}") closes`)
  }
  if (fx.length)
    lines.push(`Effects: add a GPUParticles3D under $Model.find_child("${fx[0]}"); it needs process_material AND ` +
      "draw_pass_1 (a QuadMesh with a StandardMaterial3D: billboard_mode = BILLBOARD_PARTICLES, unshaded, " +
      "vertex_color_use_as_albedo = true), or nothing is drawn. An OmniLight3D's range is omni_range.")
  return lines
}

function report(dir, r) {
  const lines = [`Asset saved in ${rel(dir, r.dir)}/`]
  for (const [k, v] of Object.entries(r.files || {})) lines.push(`- ${k}: ${rel(dir, v)}`)
  for (const p of r.previews || []) lines.push(`- preview: ${rel(dir, p)}`)
  if (r.mesh) {
    const m = r.mesh
    const [w, d, h] = m.size_m || []
    let s = `Mesh: ${m.tris} triangles`
    if (h !== undefined) s += `, ${w} x ${d} x ${h} m (width x depth x height)`
    if (m.parts !== undefined) s += `, ${m.parts} connected part(s)`
    if (m.small_parts) s += ` of which ${m.small_parts} are tiny loose bits`
    lines.push(s + ".")
  }
  if (r.partes) {
    const nos = r.partes.nos || {}
    lines.push("Nodes (Godot, Y up; pivots and axes in meters, model space):")
    for (const [n, v] of Object.entries(nos)) {
      if (n === "corpo") continue
      let s = `- ${n}: ${v.movimento}`
      if (v.atras_de) s += ` inside the cavity behind ${v.atras_de} (on the body, +Y up; the glowing window is on ${v.janela || v.atras_de})`
      else if (v.pai) s += ` under ${v.pai}`
      if (v.animacao) s += `, animation "${v.animacao}"${v.laco ? " (loops)" : ""}`
      if (v.abre_graus !== undefined) s += `, opens ${Math.abs(v.abre_graus)} deg`
      if (v.eixo) s += `, axis ${v.eixo_nome || JSON.stringify(v.eixo)}`
      lines.push(s)
    }
    if ((r.partes.faltaram || []).length)
      lines.push(`NOT FOUND (left in the body): ${r.partes.faltaram.join(", ")} - describe them differently, make ` +
        "sure the prompt shows them from the front, or try another seed.")
    lines.push(...gdscript(dir, r))
    lines.push("Use the preview_aberto and preview_partes images to check the cut.")
  }
  if (r.texture) {
    let s = `Texture: seam ratio ${r.texture.seam} (about 1.0 = seamless)`
    if (r.texture.normals) s += `, normals from ${r.texture.normals}`
    lines.push(s + ".")
  }
  const t = r.times || {}
  lines.push(`Seed ${r.seed}. Took ${Math.round(t.total_s || 0)} s (waiting for the GPU ${t.lease_wait_s ?? 0} s).`)
  if (r.reference?.warning) lines.push(`Warning: ${r.reference.warning}.`)
  lines.push("Look at the preview with the read tool to check the result before using it.")
  return lines.join("\n")
}

export default {
  id: "asset-gen",
  setup(ctx) {
    ctx.tool.transform((m) => {
      m.add({
        name: "gerar_asset",
        options: { codemode: false },
        description: DESCRIPTION,
        input,
        output,
        execute: async (args, tctx) => {
          const signal = tctx?.signal || tctx?.abort
          const dir = await projectDir(ctx, tctx)
          const job = await call("POST", "/v1/assets/generate", { ...args, out_dir: dir, async: true }, signal)
          const id = job.job_id
          const t0 = Date.now()
          let last = ""
          try {
            for (;;) {
              await sleep(POLL_MS, signal)
              const v = await call("GET", `/v1/assets/jobs/${id}`, null, signal)
              if (v.phase !== last) {
                last = v.phase
                try {
                  tctx?.metadata?.({ title: `gerar_asset: ${PHASES[v.phase] || v.phase}` })
                } catch {}
              }
              if (v.state === "done") {
                const r = v.result
                return { output: { ok: true, dir: r.dir }, content: report(dir, r), metadata: { job: id } }
              }
              if (v.state !== "running") throw new Error(`gerar_asset: ${v.error?.message || v.state}`)
              if (Date.now() - t0 > MAX_MS) throw new Error("gerar_asset: o job passou de 1 h")
            }
          } catch (e) {
            // interrompido ou erro de rede: o job nao fica segurando a GPU
            try {
              await fetch(`${BASE}/v1/assets/jobs/${id}`, { method: "DELETE" })
            } catch {}
            throw e
          }
        },
      })
    })
  },
}
