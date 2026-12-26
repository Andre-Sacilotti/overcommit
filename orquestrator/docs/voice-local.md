# Voz local: backends na porta 8998 (produção)

Data: 2026-11-19  
Estado: **PersonaPlex é o backend default e está no ar**; o backend
**turnbased** (Voxtral-Small-24B-2507 Q4_K_M + Kokoro-82M) está instalado e
validado, sobe sob demanda. O **Nemotron VoiceChat 11B GGUF** ainda não existe
(entrada desabilitada). Um backend de voz por vez, exclusivo com o LLM.

Documentos relacionados: `docs/personaplex.md` (backend full-duplex),
`docs/voice-realtime.md` (decisão), `docs/voice-models-voxtral-kokoro.md`
(medições e runtime), `docs/voice-models-integracao-f.md` (o que o overlay do
OpenDots precisa implementar).

## 1. Registro de backends

O bloco `personaplex:` do `config.yaml` virou um registro. O nome do bloco e os
endpoints `/admin/personaplex/*` foram mantidos por compatibilidade com o
OpenDots; o nome “personaplex” no scheduler hoje significa “voz local”.

```yaml
personaplex:
  enabled: true
  host: 127.0.0.1
  port: 8998
  default_backend: personaplex
  backends:
    personaplex:   # full-duplex, GPU 1, English-only, sem tools
    turnbased:     # HTTP turn-based, pt-BR, tools, 2 GPUs
    nemotron:      # enabled: false; script ainda não instalado
```

| Backend | Modo | Protocolo | Língua | Tools | Script | Health |
|---|---|---|---|---|---|---|
| `personaplex` (default) | full-duplex | WebSocket Moshi (Opus 24 kHz) | en | não | `tools/personaplex-run.sh` | `/` |
| `turnbased` | turn-based | HTTP multipart WAV | pt-BR | sim | `tools/voice-lab/voice-run.sh` | `/health` |
| `nemotron` | full-duplex | WebSocket (previsto) | en | sim (previsto) | `tools/nemotron-run.sh` (futuro) | `/health` |

O formato antigo (bloco flat com `script`, `health_path`, `pid_file`) continua
aceito e vira um único backend chamado `personaplex`.

## 2. Contrato HTTP (scheduler 8080)

| Método | Rota | Uso |
|---|---|---|
| `POST` | `/admin/personaplex/start?backend=turnbased` | sobe o backend pedido (query) |
| `POST` | `/admin/personaplex/start` com `{"backend":"turnbased"}` | idem, JSON |
| `POST` | `/admin/voice/start` | alias novo (query ou JSON) |
| `POST` | `/admin/personaplex/stop` / `/admin/voice/stop` | para o backend ativo |
| `GET` | `/admin/personaplex/status` / `/admin/voice/status` | status completo |
| `GET` | `/status` | inclui `voice` e `personaplex` |

Sem `backend`, o start usa `default_backend` (`personaplex`). Se o backend
pedido for diferente do ativo, o scheduler **para o ativo primeiro**. Antes de
subir a voz ele exige o LLM ocioso (409 se houver pedido em voo/fila) e para o
LLM ocioso; nenhum pedido de texto é interrompido.

Erros:

| Situação | HTTP | `error.type` |
|---|---|---|
| backend fora do mapa | 400 | `unknown_backend` |
| backend desabilitado/sem script | 503 | `backend_unavailable` |
| LLM com pedido em voo/fila | 409 | `personaplex_busy` |
| falha do script/timeout | 503 | `personaplex_error` |

Status (campos antigos preservados para o OpenDots atual):

```json
{
  "enabled": true,
  "running": true,
  "pid": 490652,
  "port": 8998,
  "url": "http://127.0.0.1:8998/",
  "health": 200,
  "swap": "exclusive",
  "backend": "personaplex",
  "default_backend": "personaplex",
  "backend_info": {"name": "personaplex", "mode": "full-duplex", "protocol": "websocket-moshi",
                   "language": "en", "tools": false},
  "backends": {
    "personaplex": {"running": true, "health": 200, "pid": 490652, "script": "...", "mode": "full-duplex"},
    "turnbased":   {"running": false, "health": null, "pid": null, "script": "...", "mode": "turn-based"},
    "nemotron":    {"running": false, "health": null, "enabled": false}
  },
  "llm": {"state": "stopped", "current": null, "inflight": 0, "waiting": 0}
}
```

O bloco `voice` do `/status` mantém `mode: "personaplex"|"text"` para o overlay
antigo e adiciona `backend`, `default_backend`, `backend_mode`, `protocol`,
`language`, `tools`, `turn_based` e o resumo de `backends`.

## 3. OpenDots: o que enviar

O Dot deve guardar o backend escolhido (settings por Dot) e o proxy do
OpenDots deve repassar em `POST /api/voice/start`:

```json
{"backend": "turnbased"}
```

- Sem `backend` → `default_backend` (`personaplex`), preservando o
  comportamento atual.
- `personaplex` → overlay WebSocket Moshi atual, sem mudanças.
- `turnbased` → overlay HTTP turn-based (`docs/voice-models-integracao-f.md`):
  WAV 16 kHz mono no upload; resposta com `transcript`, `text`, `tool_calls` e
  `audio_b64` WAV 24 kHz; `POST /v1/voice/continue` para tools.
- `nemotron` → 503 `backend_unavailable` até a outra frente instalar o script.

## 4. Backend turnbased: runtime e medições

Comando efetivo (defaults do `voice-run.sh`; o LLM é parado pelo scheduler):

```bash
CUDA_VISIBLE_DEVICES=0,1 llama-server \
  -m ~/strata/models/voxtral-small-24b-2507-q4km/mistralai_Voxtral-Small-24B-2507-Q4_K_M.gguf \
  --mmproj ~/strata/models/voxtral-small-24b-2507-q4km/mmproj-mistralai_Voxtral-Small-24B-2507-f16.gguf \
  --mmproj-offload -ngl 99 -sm layer --tensor-split 0.45,0.55 \
  -c 40960 -np 1 -t 12 -tb 12 -ctk q8_0 -ctv q8_0 -fa on --jinja \
  --host 127.0.0.1 --port 9000
# Kokoro: CUDA_VISIBLE_DEVICES=1 KOKORO_DEVICE=cuda, porta 9001
# gateway: 127.0.0.1:8998
```

Os testes da frente de voz do OpenDots usaram `VOXTRAL_CTX=12288` (22 tools =
~5,2k tokens no primeiro prompt; 4 rodadas de tool com resultados grandes
chegam a ~10,6k tokens). Depois outra frente elevou o default do script para
`40960` com KV `q8_0`, que mantém a mesma lógica com margem extra. Detalhes e
medições em `docs/opendots-local.md`; o backup do original (4096) é
`tools/voice-lab/voice-run.sh.bak-voicetools-20261119`.

### 1 GPU (`VOXTRAL_GPUS=0 -ngl 24`, Kokoro CPU)

| Etapa | Medido |
|---|---:|
| STT | 5,4–5,7 s |
| Chat/resposta curta | 2,1–2,8 s |
| TTS Kokoro CPU | 0,54–0,55 s (warm) |
| **Turno total** | **8,3–9,0 s** |
| Turno com tool (ida+volta) | 11,0 + 5,0 = **16,0 s** |
| VRAM GPU0 | 10,70 GB usados / 1,2 GB livres |
| Start | 12,7 s |

### 2 GPUs (`-ngl 99 -sm layer`, Tensor split 0,45/0,55)

| Etapa | Kokoro CPU | Kokoro GPU1 |
|---|---:|---:|
| STT | 0,9–1,4 s | 0,92–1,12 s |
| Chat/resposta curta | 0,48–0,56 s | 0,49–0,55 s |
| TTS | 0,49–0,70 s | **0,15–0,16 s** (warm) |
| **Turno total (mediana)** | **2,27–2,40 s** | **1,61 s** |
| Áudio de 7,75 s (STT+chat+TTS) | — | 2,03 + 3,22 + 0,37 = **5,62 s** |
| Turno com tool | 2,55 + 1,87 = **4,4 s** | — |
| VRAM GPU0 / GPU1 | 9,1 / 8,0 GB | 9,1 / 8,5 GB |
| VRAM livre GPU0 / GPU1 | 2,8 / 3,9 GB | 2,8 / 3,4 GB |

`-sm row` **não funciona** neste build/CUDA: `device CUDA0 does not support
split buffers`; o processo morre no load. O perfil de 2 GPUs com `-sm layer` é
o default do script. O perfil de 1 GPU continua disponível por env
(`VOXTRAL_GPUS=0 VOXTRAL_NGL=24 VOXTRAL_SPLIT_MODE= VOXTRAL_TENSOR_SPLIT=
KOKORO_DEVICE=cpu KOKORO_GPU=`).

### Start/swap medidos

| Operação | Tempo |
|---|---:|
| `voice-run.sh start` isolado (cache quente) | 12,7–13,3 s |
| `voice-run.sh start` após PersonaPlex (cache frio) | 29,0 s |
| `voice-run.sh stop` | 2,1 s |
| PersonaPlex → turnbased (via scheduler) | 31,3 s (stop 2,2 + start 29,0) |
| turnbased → texto (`orchestrator`) | 32,8 s (stop 2,1 + load ~29,5) |
| texto → PersonaPlex | 31,4 s (stop LLM 0,8 + start 30,5) |
| PersonaPlex start isolado | 26,6 s |
| PersonaPlex stop | 1,7–3,8 s |

## 5. Operação

```bash
# status/health do turnbased quando ativo
tools/voice-lab/voice-run.sh status
tools/voice-lab/voice-run.sh logs 120
curl -fsS http://127.0.0.1:8998/health | python3 -m json.tool

# subir/trocar pelo scheduler
curl -X POST 'http://127.0.0.1:8080/admin/personaplex/start?backend=turnbased'
curl -X POST 'http://127.0.0.1:8080/admin/personaplex/start?backend=personaplex'
curl -X POST 'http://127.0.0.1:8080/admin/personaplex/stop'
```

PIDs: `~/.local/state/orquestrator/voice.pid` (gateway), `voice-voxtral.pid`,
`voice-kokoro.pid`. Logs: `voice-gateway.log`, `voice-voxtral.log`,
`voice-kokoro.log`; o log do script chamado pelo scheduler é
`voice-script.log`.

Limites do gateway: upload 25 MiB, áudio 120 s, TTS 4000 caracteres, um turno
por vez (segundo turno concorrente recebe 429 após 2 s), bind loopback, sem
auth. Kokoro 24 kHz mono PCM16; entrada aceita WAV PCM 1–2 canais (a página
grava 16 kHz mono).

## 6. Limitações e riscos

- **Turnbased não é full-duplex**: sem barge-in; o microfone deve ficar mudo
  durante o TTS. Turno de ~1,6 s (2 GPUs) a ~9 s (1 GPU), tools ~4–16 s.
- **PersonaPlex é English-only**; turnbased é pt-BR. A escolha é por Dot.
- **3 vozes** no Kokoro (`pf_dora`, `pm_alex`, `pm_santa`), mapeadas de
  NATF/VARF→`pf_dora`, NATM→`pm_alex`, VARM/SANTA→`pm_santa`; não há 18 vozes.
- **STT do Voxtral** não é ASR dedicado; o prompt forte é obrigatório. O
  faster-whisper local (8793) é fallback.
- **Tools** rodam no backend do OpenDots, não no gateway.
- **VRAM**: turnbased ocupa as duas GPUs; com Kokoro GPU1 sobram ~2,8/3,4 GB.
  Não rode LLM junto. O scheduler garante a exclusividade. Outros processos de
  GPU (ex.: o laboratório Nemotron da outra frente na 8997/GPU0, ~7,7 GB) fazem
  o `voice-run.sh start` falhar com “VRAM insuficiente” em vez de arriscar OOM;
  pare o processo externo antes de subir o turnbased.
- **Nemotron** é só placeholder; start retorna 503 até o script existir. Um
  `nemotron.pid` vivo em outra porta (laboratório) aparece em
  `backends.nemotron.pid_file_pid`, mas `running:false`; o manager só considera
  ativo quem escuta na 8998.

## 7. Rollback

1. `curl -X POST http://127.0.0.1:8080/admin/personaplex/start?backend=personaplex`
   (ou apenas `stop` para deixar sem voz).
2. Restaurar `config.yaml` de `backups/voicebackends-20261119-*` ou
   `config.yaml.bak-voicevoxtral-20261119-1645`; reiniciar
   `systemctl --user restart orquestrator` se o manager novo precisar sair.
3. O backend turnbased não altera banco, OpenDots, Open WebUI, Open Design ou
   File tools; `profiles/coder.json` não foi tocado (hash preservado).
4. PersonaPlex continua instalado em `~/strata/services/personaplex-*` e
   `~/strata/models/personaplex-4bit`; o script antigo
   `tools/personaplex-run.sh` foi preservado.

## 8. Testes

- `tests/test_voice_gateway.py` (14): health, turn, continue, transcribe,
  speech/proxy, mapeamento de vozes, JSON inválido, WAV inválido, limites.
- `tests/test_voice_backends.py` (4): config flat e nested, status legado,
  backend desconhecido, desabilitado/sem script.
- `tests/test_scheduler.py`: testes existentes do PersonaPlex + 4 novos de
  registry (start A, start B para A, stop, texto derruba o ativo, alias,
  status legado).
- Suíte completa: **162 passed**; `ruff` limpo nos arquivos novos; `bash -n`
  no `voice-run.sh`.
