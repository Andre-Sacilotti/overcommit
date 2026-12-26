# Image generation local: Qwen-Image-2.1-Turbo

Status (2026-11-19): **operacional**. Servico em `127.0.0.1:8792`, modelo
Q4_K_M + text encoder Qwen3-VL-8B Q4_K_XL, engine stable-diffusion.cpp
(`sd-cli`), 8 steps. Tool `orq_image` importado no Open WebUI e testado com
tool call real do `sage-vision`. O scheduler fica parado depois da imagem e
recarrega no proximo chat.

## Decisao: por que Q4_K_M + stable-diffusion.cpp

O Qwen-Image-2.1-Turbo tem um DiT de **7B** e um text encoder **Qwen3-VL 8B**
(nao e um modelo 20B unico). Em bf16 os dois passam de 30 GB; o repo FP8/INT8
da Unsloth tem 7,26 GB so do DiT e mais o text encoder INT8. Isso cabe nos
24 GB somados, mas exige sharding entre as duas 3060, `diffusers` novo
(`QwenImage21Pipeline`, transformers >= 5.17) e sobra pouca VRAM/RAM. O sistema
tem apenas ~6 GB de RAM disponivel, entao offload agressivo para RAM nao e
confortavel.

Escolha: **GGUF Q4_K_M** do DiT (4,20 GB) + **Qwen3-VL-8B-Instruct-UD-Q4_K_XL**
(5,15 GB) + VAE bf16 (0,68 GB), rodando em **uma** RTX 3060 12 GB com
`sd-cli` (stable-diffusion.cpp). O build aplica o schedule de 8 steps do Turbo
e faz auto-fit: no teste, o VAE ficou na CPU e o resto na GPU. Pico real:
**11.503 MiB** na GPU 1 (sobram ~400 MiB); a GPU 0 tem o desktop e nao serve
para esse pico.

Trade-offs:

| opcao | VRAM | qualidade | pronta? |
|---|---|---|---|
| FP8/INT8 + diffusers | ~17-20 GB somados, sharding | melhor | exigiria stack nova e e fragil com 2x12 GB |
| GGUF Q8_0 + sd.cpp | ~13-14 GB | quase bf16 | nao cabe em uma 3060 |
| **GGUF Q4_K_M + sd.cpp** | **~11,5 GB de pico** | LPIPS 0,153 (vs bf16) | **sim, testado** |
| GGUF Q3_K_XL | menor | pior | fallback se faltar VRAM |

O modelo e o mesmo do guia Unsloth; o que muda e a quantizacao/engine. Nao foi
usado Unsloth Studio/ComfyUI: o `sd-cli` e um processo one-shot, sem servidor
extra e sem VRAM retida entre pedidos, que e exatamente o handoff desejado.

## Licenca (explicita)

**Qwen Research License Agreement** (release 2026-09-20), a mesma do
`Qwen/Qwen-Image-2.1-Turbo` no Hugging Face. E **non-commercial**: uso apenas
para pesquisa/avaliacao. Uso comercial exige licenca separada da Qwen
(`model-business@notice.qwencloud.com`). A licenca tambem exige copia do
acordo e atribuicao em redistribuicao, e "Built with Qwen"/"Improved using
Qwen" se o material for usado para treinar/melhorar outro modelo. Nao foi
concedida licenca de trademark. Para este workspace (uso local de pesquisa) e
ok; nao trate as imagens como liberadas para produto comercial sem revisao.

Fontes:

- Guia Turbo: <https://unsloth.ai/docs/models/qwen-image-2.1/qwen-image-2.1-turbo>
- Model card GGUF: <https://huggingface.co/unsloth/Qwen-Image-2.1-Turbo-GGUF>
- Model card oficial / licenca: <https://huggingface.co/Qwen/Qwen-Image-2.1-Turbo>

## Arquivos baixados

Em `~/strata/models/Qwen-Image-2.1-Turbo/`:

| arquivo | bytes | uso |
|---|---:|---|
| `qwen-image-2.1-turbo-Q4_K_M.gguf` | 4.199.565.120 | DiT (denoiser) |
| `Qwen3-VL-8B-Instruct-UD-Q4_K_XL.gguf` | 5.148.699.488 | text encoder |
| `vae_models/vae/qwen_image_2.1_vae_bf16.safetensors` | 675.508.656 | VAE |

Engine em `~/strata/tools/sd-cpp/`:

- `sd-master-982-0518b34-u27b9ddc-bin-Linux-Ubuntu-22.04-x86_64-cuda13/`
  (build CUDA 13 do release pinado da Unsloth);
- `cuda13-libs/` com copias de `libcudart.so.13`, `libcublas.so.13` e
  `libcublasLt.so.13` (~596 MB) do runtime CUDA 13 do Unsloth Studio
  (`~/.unsloth/studio/.../nvidia/cu13/lib`). Copiadas para nao depender do
  path do Studio. O sistema tem CUDA 12.2; o build CUDA 12 tambem existe, mas
  nao foi necessario.

O servico injeta `LD_LIBRARY_PATH=~/strata/tools/sd-cpp/cuda13-libs` no
subprocesso. Se o build/lib for movido, ajuste `ORQ_IMAGE_LD_LIBRARY_PATH`.

Reproducao dos downloads:

```bash
MODEL=~/strata/models/Qwen-Image-2.1-Turbo
mkdir -p "$MODEL"
hf download unsloth/Qwen-Image-2.1-Turbo-GGUF \
  qwen-image-2.1-turbo-Q4_K_M.gguf --local-dir "$MODEL"
hf download unsloth/Qwen3-VL-8B-Instruct-GGUF \
  Qwen3-VL-8B-Instruct-UD-Q4_K_XL.gguf --local-dir "$MODEL"
hf download unsloth/Qwen-Image-2.1-FP8 \
  vae/qwen_image_2.1_vae_bf16.safetensors --local-dir "$MODEL/vae_models"

mkdir -p ~/strata/tools/sd-cpp && cd ~/strata/tools/sd-cpp
curl -L -o sd.zip \
  https://github.com/unslothai/stable-diffusion.cpp/releases/download/master-982-0518b34-u27b9ddc/sd-master-982-0518b34-u27b9ddc-bin-Linux-Ubuntu-22.04-x86_64-cuda13.zip
unzip -o sd.zip
# libs CUDA13: copie libcudart.so.13, libcublas.so.13 e libcublasLt.so.13
# de um runtime CUDA13 (ex.: Unsloth Studio) para cuda13-libs/.
```

Total: ~10 GB de pesos + ~0,3 GB do `sd-cli` + ~0,6 GB de libs.

## Servico

- URL: **http://127.0.0.1:8792**
- Codigo: `orq/image_gen/` (`service.py`, `engine.py`, `config.py`)
- Storage: `~/.local/state/orquestrator/images/` (PNG/JPEG + `logs/`)
- Start/stop: `bin/orq-image start|stop|status`
- Log do servico: `~/.local/state/orquestrator/logs/image-service.log`
- Log por imagem: `~/.local/state/orquestrator/images/logs/gen-*.log`

```bash
cd /home/user/strata/orquestrator
./bin/orq-image start
./bin/orq-image status
./bin/orq-image stop

# foreground (debug)
python3 -m orq.image_gen
```

`stop` espera ate 60 s uma geracao em voo terminar (o uvicorn faz shutdown
graceful); se precisar matar, o lifespan do servico mata o `sd-cli` e o
`bin/orq-image` tambem limpa filhos. Testado: `stop` no meio de um 512
terminou a imagem (11,8 s) e liberou a GPU.

Variaveis principais (todas opcionais):

| variavel | default | efeito |
|---|---|---|
| `ORQ_IMAGE_PORT` | `8792` | porta |
| `ORQ_IMAGE_STATE_DIR` | `~/.local/state/orquestrator/images` | imagens e logs |
| `ORQ_IMAGE_MODEL_DIR` | `~/strata/models/Qwen-Image-2.1-Turbo` | pesos |
| `ORQ_IMAGE_SD_CLI` | build CUDA13 acima | binario |
| `ORQ_IMAGE_LD_LIBRARY_PATH` | `~/strata/tools/sd-cpp/cuda13-libs` | libs CUDA13 |
| `ORQ_IMAGE_SCHEDULER` | `http://127.0.0.1:8080` | scheduler do chat |
| `ORQ_IMAGE_GPU` | `auto` | `0`, `1` ou `auto` (mais livre) |
| `ORQ_IMAGE_REQUIRED_FREE_MIB` | `11400` | VRAM minima para comecar |
| `ORQ_IMAGE_FREE_TIMEOUT_S` | `90` | espera por VRAM |
| `ORQ_IMAGE_STOP_TIMEOUT_S` | `120` | espera `state=stopped` |
| `ORQ_IMAGE_GENERATION_TIMEOUT_S` | `600` | timeout do `sd-cli` |
| `ORQ_IMAGE_QUEUE_TIMEOUT_S` | `900` | fila interna (1 worker) |
| `ORQ_IMAGE_WAIT_INFLIGHT_S` | `0` | espera chat em voo antes de recusar |
| `ORQ_IMAGE_ALLOW_STOP` | `1` | permite `POST /admin/stop` |
| `ORQ_IMAGE_STEPS` / `WIDTH` / `HEIGHT` | `8` / `1024` / `1024` | defaults |
| `ORQ_IMAGE_MAX_PIXELS` | `4194304` | limite de area |
| `ORQ_IMAGE_VAE_TILING` | `0` | adiciona `--vae-tiling` |
| `ORQ_IMAGE_EXTRA_ARGS` | vazio | flags extras do `sd-cli` |
| `ORQ_IMAGE_TOKEN` | vazio | se setado, exige `X-API-Key`/Bearer nos POSTs |

## API

### `POST /generate`

```bash
curl -s http://127.0.0.1:8792/generate \
  -H 'Content-Type: application/json' \
  -d '{
    "prompt": "a compact mining conveyor, low-poly game asset, dark background",
    "negative_prompt": "",
    "width": 1024,
    "height": 1024,
    "steps": 8,
    "seed": 42,
    "output_format": "png"
  }'
```

Resposta:

```json
{
  "path": "/home/user/.local/state/orquestrator/images/....png",
  "url": "http://127.0.0.1:8792/images/....png",
  "width": 1024,
  "height": 1024,
  "seed": 42,
  "elapsed_s": 23.8,
  "steps": 8,
  "format": "PNG",
  "model": "Qwen-Image-2.1-Turbo Q4_K_M",
  "engine": "stable-diffusion.cpp (sd-cli)",
  "gpu": 1,
  "log": ".../logs/gen-....log",
  "scheduler": {"state": "stopped", "current": null, "inflight": {}, "waiting": []}
}
```

- `width`/`height`: multiplos de 32, 256..2048 (default 1024).
- `steps`: 1..50; **use 8**. Com 8 o servico passa o schedule do Turbo; outros
  valores usam o schedule default do `sd-cli` e nao foram avaliados.
- `seed`: inteiro; ausente/negativo = aleatorio.
- `output_format`: `png` (default, RGBA) ou `jpeg`/`jpg` (converte para RGB).
- `wait_for_gpu=false`: falha na hora se o scheduler/VRAM nao estiverem livres.

### `GET /images/<file>`

Estatico, com `image/png`/`image/jpeg`. Teste real: 971.463 bytes em ~7 ms
(cache quente) / 292 ms no primeiro fetch.

### OpenAI-compatible `POST /v1/images/generations`

Para o botao de Image Generation do Open WebUI:

```bash
curl -s http://127.0.0.1:8792/v1/images/generations \
  -H 'Content-Type: application/json' \
  -d '{
    "model": "qwen-image-2.1-turbo",
    "prompt": "a tiny isometric lighthouse island, pastel colors",
    "size": "512x512",
    "n": 1,
    "steps": 8,
    "seed": 7,
    "response_format": "b64_json"
  }'
```

Retorna `{created, data:[{b64_json|url, revised_prompt}]}`. `n` e serial
(1..4). `size=auto` cai no default. `GET /v1/models` lista
`qwen-image-2.1-turbo`.

### Health/status

- `GET /healthz`: `ok`, `ready`, `missing`, `state`, `queue`, modelo/engine.
- `GET /status`: inclui schedulers, GPUs (VRAM livre), policy, ultima imagem,
  contagem e erros.

## Politica de GPU (handoff)

Default **sequencial e seguro**: nunca LLM + imagem ao mesmo tempo.

1. Le `GET http://127.0.0.1:8080/status`.
2. Se `inflight` ou `waiting` nao vazios, ou `state=starting`, responde **409
   `gpu_busy`** (nao mata o chat). Opcional: `ORQ_IMAGE_WAIT_INFLIGHT_S`
   espera o chat terminar antes de recusar.
3. Se ha LLM carregado (`state=ready` com `current`) e nao ha request em voo,
   `POST /admin/stop` com Host/Origin loopback; espera `state=stopped` (o
   scheduler so para depois de drenar a fila e liberar a VRAM).
4. Escolhe a GPU com mais VRAM livre, exige 11.400 MiB e recheca o scheduler.
   Se um chat chegou nesse intervalo, recusa em vez de disputar.
5. Roda `sd-cli` como subprocesso com `CUDA_VISIBLE_DEVICES`; ao sair, a VRAM
   e liberada. O servico **nao** chama `/admin/load`: o scheduler recarrega no
   proximo chat.
6. Uma fila interna (1 worker) serializa chamadas; o `/status` mostra
   `queue`.
7. Se `GET /status` do scheduler falhar (servico fora do ar), o handoff nao
   tenta parar nada: so exige VRAM livre e gera. Testado com o scheduler
   parado (a imagem 512 rodou normalmente).

Janela de corrida: entre a checagem final e o `sd-cli` comecar, um chat novo
pode pedir carga ao scheduler. A janela e pequena, mas existe; por isso o
default e nao conversar durante a geracao. Se acontecer, o `sd-cli` pode
falhar por OOM e sair (a VRAM e liberada); o chat segue no scheduler. Nao foi
alterado o scheduler para criar um lock global.

Medido: com Sage carregado (11,3 GB em cada GPU), o pedido de imagem deu
**409**; depois de `/admin/stop`, GPU 1 ficou com 11.893 MiB livres e a imagem
rodou.

## Medicoes reais

Direct `sd-cli`, 1024x1024, 8 steps, seed 42, GPU 1:

| etapa | tempo |
|---|---:|
| load text encoder | 2,51 s |
| load DiT | 2,99 s |
| load VAE | 0,40 s |
| conditioning (Qwen3-VL) | 2,77 s |
| sampling 8 steps | 19,86 s |
| VAE decode | 2,75 s |
| **total reportado** | **25,42 s** |
| **wall** | **26,85 s** |

VRAM (plano auto-fit): DiT 4.005 MiB + conditioner 4.904 MiB na GPU; VAE
644 MiB na RAM; total de params 9.067 MB (8.422 MB VRAM + 644 MB RAM). Pico
observado: **11.503 MiB** na GPU 1 (408 MiB livres). Depois do processo:
18 MiB.

Servico (mesmo prompt/seed, 1024): **23,8 s** de parede; PNG 1024 RGBA
971.463 bytes. 512x512: **9,6 s** (tool standalone); JPEG 512: **13,9 s**
(converte RGB). Cada pedido e um processo novo (cold load); o disco/cache do
sistema deixa o load em ~6-7 s.

Tool call real no Open WebUI (`sage-vision` + `orq_image`, 512x512):

- 05:41:05 request do chat comeca (Sage ja carregado);
- 05:41:28 scheduler para, imagem comeca;
- 05:41:45 imagem pronta, scheduler comeca a recarregar;
- 05:42:15 resposta final do Sage;
- **~70 s de parede** no total (tool call + imagem + follow-up), imagem
  renderizada no chat.

Screenshots/test artefacts:

- `/tmp/opencode/image-gen-owui.png` — chat do Open WebUI com a imagem
  renderizada e o tool "Explored orq_image_generate";
- `/tmp/opencode/image-gen-mining-conveyor.png` — imagem 1024 do conveyor;
- `/tmp/opencode/image-gen-lighthouse.png` — 512 do farol;
- `/tmp/opencode/image-gen-crystal.jpg` — JPEG 512;
- `/tmp/opencode/image-gen-static.png` — screenshot do PNG aberto direto em
  `http://127.0.0.1:8792/images/...` no Chrome (HTTP 200, 37 ms, 1024x1024);
- `/tmp/opencode/image-gen-service.png` — copia do PNG servido por 8792.

## Tool do Open WebUI: `orq_image`

Arquivo: `docs/openwebui-orq-image-tool.py` (novo; **nao** e o
`openwebui-orq-tools.py` do outro subagente). Id importado: **`orq_image`**.
Funcao: `orq_image_generate(prompt, width=1024, height=1024, steps=8,
seed=-1)`. Retorna markdown `![...](http://127.0.0.1:8792/images/...)` +
path/seed/tempo, que o Open WebUI renderiza.

Import via API (ja feito no banco de producao; repita no fork/DB separado):

```python
import json, pathlib, urllib.request
token = pathlib.Path('/tmp/opencode/owui.token').read_text().strip()
content = pathlib.Path('docs/openwebui-orq-image-tool.py').read_text()
payload = {
    'id': 'orq_image',
    'name': 'Orquestrator Image Generation',
    'content': content,
    'meta': {
        'description': 'Generate images locally with Qwen-Image-2.1-Turbo via 127.0.0.1:8792.',
        'manifest': {'title': 'Orquestrator Image Generation', 'author': 'orquestrator',
                     'version': '0.1.0'},
    },
}
req = urllib.request.Request(
    'http://127.0.0.1:3000/api/v1/tools/create',
    data=json.dumps(payload).encode(),
    headers={'Authorization': f'Bearer {token}', 'Content-Type': 'application/json'},
    method='POST')
print(urllib.request.urlopen(req, timeout=60).read().decode())
```

No chat: **+** > **Tools** > **Orquestrator Image Generation**. Nao alterei
`toolIds` dos modelos existentes (outro subagente e dono disso); o anexo e por
chat. Se quiser fixar, adicione `orq_image` ao `meta.toolIds` de
`sage-vision`/`qwen-vision`/`coder-vision` — mas isso e decisao/integracao do
subagente do Open WebUI.

Se `ORQ_IMAGE_TOKEN` estiver setado, preencha o Valve `api_key` do tool; o
default e vazio (sem auth).

Teste via API: `/api/chat/completions` com `tool_ids: ["orq_image"]` retorna
`finish_reason: tool_calls` com os argumentos corretos; o caminho de API
stateless (sem metadata de chat salvo) **nao** executa a tool. A execucao real
acontece no fluxo do chat da UI, que foi o teste acima.

## OpenAI Image Generation (botao do Open WebUI)

Nao alterei o container de producao. Para o fork/teste aplicar em **Admin >
Settings > Images**:

- Enable Image Generation: **on**
- Image Generation Engine: **OpenAI**
- API Base URL: `http://127.0.0.1:8792/v1`
- API Key: `dummy` (o servico nao exige, por padrao)
- Model: `qwen-image-2.1-turbo`
- Default Size: `1024x1024` (512 economiza tempo)
- Steps: `8`

O Open WebUI chama `POST /images/generations` com `response_format=b64_json`
e depois sobe a imagem para o proprio storage; o servico responde no formato
esperado. Nao e necessario reiniciar o container para o servico, so para
aplicar configuracao do fork/DB.

## Agentes omp / CLI

Sem MCP novo (para nao tocar no `orq-bridge`/`~/.omp/agent/mcp.json`). Use HTTP
ou o CLI:

```bash
# CLI (start/stop tambem disponiveis)
bin/orq-image generate "a compact mining conveyor, low-poly game asset" \
  --width 1024 --height 1024 --steps 8 --seed 42
bin/orq-image generate "a red cube" --width 512 --height 512 --json

# HTTP (o mesmo que o tool usa)
curl -s http://127.0.0.1:8792/generate \
  -H 'Content-Type: application/json' \
  -d '{"prompt":"a red cube on a table","width":512,"height":512,"steps":8}'

# OpenAI-compatible
curl -s http://127.0.0.1:8792/v1/images/generations \
  -H 'Content-Type: application/json' \
  -d '{"prompt":"a red cube","size":"512x512","response_format":"url"}'
```

Para um agente que esta no meio de uma chamada ao scheduler: espere a resposta
do LLM terminar; o servico recusa (409) enquanto houver request em voo. Agende
a imagem como passo separado, nao dentro do mesmo turno que ainda esta
esperando o modelo.

## O que o subagente do Open WebUI precisa integrar

1. Importar `docs/openwebui-orq-image-tool.py` como `orq_image` (o banco de
   producao ja tem; o fork/DB de teste precisa repetir).
2. Opcional: anexar `orq_image` aos `toolIds` dos modelos de workspace; nao
   fiz isso para nao conflitar com o trabalho paralelo.
3. Opcional: habilitar **Admin > Settings > Images** no fork com a base
   `http://127.0.0.1:8792/v1` e modelo `qwen-image-2.1-turbo`.
4. Se o fork servir a UI fora de loopback, `8792` tambem precisa de proxy/rota
   (as URLs de imagem sao absolutas em `127.0.0.1`). Nao expor sem auth.
5. Artifact Server (8788): nao foi alterado. Se quiser card/artifact, use a URL
   `http://127.0.0.1:8792/images/<file>` ou copie o arquivo via API do 8788;
   o servico de imagem nao publica nada sozinho.

## Limitacoes

- **Licenca non-commercial** (Qwen Research); revisar antes de uso comercial.
- **8 steps / CFG 1**: e o schedule treinado. `steps` diferente de 8 nao foi
  avaliado; `negative_prompt` praticamente nao tem efeito com CFG 1.
- **Sem edicao/img2img/reference/LoRA**: so text-to-image. O modelo suporta
  edicao, mas precisaria de `--llm_vision`, `-r` e mais VRAM (o guia usa 2048).
- **2048**: a API aceita, mas nao foi testado e provavelmente estoura 12 GB;
  use 1024 (ou 512 para rascunho).
- **Qualidade Q4**: Q4_K_M tem drift visivel vs bf16 (LPIPS 0,153 no model
  card); Q6/Q8 nao cabem junto com o text encoder na 3060.
- **Cold load por pedido**: ~6-7 s de load + amostragem; nao ha modo warm
  (manter VRAM quente conflita com o handoff).
- **Uma GPU**: nao divide o modelo entre as duas 3060; a segunda fica para o
  desktop/scheduler.
- **Fila**: 1 geracao por vez; chamadas concorrentes esperam ate
  `ORQ_IMAGE_QUEUE_TIMEOUT_S`.
- **Corrida com chat**: documentada acima; default e nao usar LLM e imagem
  juntos.
- **Loopback**: 8792 so em `127.0.0.1`; POSTs checam Host/Origin. Para LAN,
  proxy com auth.
- **Saida RGBA**: o Turbo gera PNG RGBA (alfa cheio); JPEG achata para RGB.

## Nota de estado no fechamento

No ultimo check (2026-11-19 05:52), o `orquestrator.service` estava **inactive**
(outro subagente parou/reiniciou o scheduler durante o trabalho; nao foi este
subagente e, conforme a restricao, nao reiniciei systemd). O servico de imagem
continua no ar em `8792`, idle, com GPU livre; o handoff completo (parar LLM
ocioso -> gerar -> liberar VRAM -> scheduler recarregar) foi testado antes,
com o scheduler ativo. Se o scheduler estiver fora do ar, o servico de imagem
funciona mesmo assim desde que haja VRAM livre.
