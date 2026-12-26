# PersonaPlex 7B 4-bit local (full-duplex, GPU 1)

Status (2026-11-19 17:05 -03): **operacional e backend default** em
`http://127.0.0.1:8998`, UI web + WebSocket `/api/chat`, na **RTX 3060 12 GB
da GPU 1**. O scheduler agora tem um **registro de backends de voz** que
compartilham a 8998 (`personaplex`, `turnbased` Voxtral+Kokoro e o placeholder
`nemotron`), um por vez e exclusivo com o LLM. O start aceita
`?backend=personaplex|turnbased|nemotron`; sem backend usa o default
(`personaplex`). Ver `docs/voice-local.md` para o contrato completo.

- Serviço/código: `~/strata/services/personaplex-src` (fork 4-bit do moshi)
- Venv: `~/strata/services/personaplex-venv`
- Pesos: `~/strata/models/personaplex-4bit`
- UI estática: `~/strata/services/personaplex-ui` (build do client oficial)
- Controle manual: `tools/personaplex-run.sh start|stop|restart|status|logs`
- Controle pelo scheduler: `POST /admin/personaplex/start|stop`,
  `GET /admin/personaplex/status` (porta 8080; aliases `/admin/voice/*`)
- Log: `~/.local/state/orquestrator/logs/personaplex.log`
- Log do script chamado pelo scheduler:
  `~/.local/state/orquestrator/logs/voice-script.log` (inclui o backend)
- PID: `~/.local/state/orquestrator/personaplex.pid`
- Teste de áudio: `tools/personaplex-test.py`
- Patch local do servidor: `docs/personaplex-server.patch`

Este documento cobre a **Fase 1** do relatório de voz
(`/tmp/opencode/voice-research/RELATORIO-voz-realtime.md`): serviço standalone.
A integração do botão de voz dos Dots e o proxy same-origin da UI ficam em
`docs/opendots-local.md`.

## 1. O que é

PersonaPlex é um fine-tune do Moshi (Kyutai) com 7B parâmetros para
speech-to-speech **full-duplex**: recebe e gera áudio ao mesmo tempo, com
controle por **text prompt** (papel/persona) e **voice prompt** (18 vozes
fixas). Não é um pipeline STT→LLM→TTS: é um único modelo autorregressivo de
áudio, 24 kHz, 12,5 frames/s (frame de 80 ms), 16 codebooks (8 usados na
inferência).

| Item | Valor |
|---|---|
| Checkpoint | `brianmatzelle/personaplex-7b-v1-bnb-4bit` |
| Commit HF | `bde165223cb92cc30fd8279878978838c12d25c5` |
| Arquivo | `model_bnb_4bit.pt` — 6.982.777.068 bytes (6,98 GB) |
| SHA-256 | `4325d78ce91394de89d295b6489676db4f1a41d61ccbcb226d3fff7732868c2c` |
| Assets | `kyutai/personaplex-rl-seamless` @ `3fa800309a4b743a8a6d764253eb45def0334afc` |
| `config.json` | 1.215 B, sha256 `64d61fc3…b732` |
| `tokenizer-e351c8d8-checkpoint125.safetensors` | 384.644.900 B, sha256 `09b782f0…63f50` |
| `tokenizer_spm_32k_3.model` | 552.778 B, sha256 `78d43365…18d2d` |
| `voices.tgz` | 6.095.521 B (18 `.pt`), sha256 `8564e9ca…b7bb` |
| UI | build do client `NVIDIA/personaplex` @ `16419a2ef7b98611f58c9df07477d00e5ad61d5f` |
| Runtime | torch 2.4.1+cu121, bitsandbytes 0.50.2, moshi-personaplex 0.1.0 (editable) |
| VRAM medida | **~9,2 GiB na GPU 1** (contexto 2048) |
| RAM medida | ~3,3 GB RSS no processo; sistema ~10 GB usados / 20 GB disponíveis |
| Licença | código MIT; pesos base **NVIDIA Open Model License**; fine-tune Kyutai RL **CC BY-NC 4.0** |

### Licença e uso

- O checkpoint 4-bit é uma **quantização NF4 de terceiros** (brianmatzelle) do
  base `nvidia/personaplex-7b-v1`; o código de quantização vem do fork do
  moshi (MIT).
- O fine-tune `kyutai/personaplex-rl-seamless` adiciona **CC BY-NC 4.0** (não
  comercial). Os assets usados aqui (tokenizer/Mimi/vozes) vêm desse repo.
- Portanto: **uso pessoal/experimental**. Para uso comercial, usar o base
  NVIDIA (licença NVIDIA Open Model, acesso gated) e quantizar/validar por
  conta própria.
- O modelo é **English-only** (base e RL). Não fala português; para pt-BR
  continue no pipeline STT+LLM+TTS (`docs/stt.md`).

## 2. Download e instalação (reprodução)

```bash
mkdir -p ~/strata/models/personaplex-4bit ~/strata/services
cd ~/strata/services
GIT_LFS_SKIP_SMUDGE=1 git clone \
  https://huggingface.co/brianmatzelle/personaplex-7b-v1-bnb-4bit personaplex-src

cd ~/strata/models/personaplex-4bit
hf download brianmatzelle/personaplex-7b-v1-bnb-4bit model_bnb_4bit.pt \
  --revision bde165223cb92cc30fd8279878978838c12d25c5 \
  --local-dir ~/strata/models/personaplex-4bit
hf download kyutai/personaplex-rl-seamless \
  config.json tokenizer-e351c8d8-checkpoint125.safetensors \
  tokenizer_spm_32k_3.model voices.tgz \
  --revision 3fa800309a4b743a8a6d764253eb45def0334afc \
  --local-dir ~/strata/models/personaplex-4bit
tar xzf voices.tgz   # cria voices/ com 18 arquivos .pt

python3 -m venv ~/strata/services/personaplex-venv
~/strata/services/personaplex-venv/bin/pip install -U pip wheel setuptools
cd ~/strata/services/personaplex-src
~/strata/services/personaplex-venv/bin/pip install -e moshi/.
~/strata/services/personaplex-venv/bin/pip install bitsandbytes
```

O `pip install -e` é importante: o script roda o código do clone, não uma
cópia em `site-packages`. Assim o patch de bind local (abaixo) vale.

### UI web

O repo 4-bit **não inclui `dist.tgz`** e o repo oficial `nvidia/personaplex-7b-v1`
é gated (403). A UI foi compilada do client MIT do GitHub:

```bash
git clone --depth 1 https://github.com/NVIDIA/personaplex /tmp/personaplex-gh
cd /tmp/personaplex-gh/client
npm ci
npm run build
mkdir -p ~/strata/services/personaplex-ui
cp -a dist/. ~/strata/services/personaplex-ui/
```

O client usa `worker_addr` vazio quando servido pelo próprio host; ele conecta
em `ws://127.0.0.1:8998/api/chat` e manda `text_prompt`, `voice_prompt`,
`text_seed`/`audio_seed` (o servidor antigo ignora os seeds; ver patch).

### Patch local do servidor

`docs/personaplex-server.patch` contém três correções pequenas no
`moshi/moshi/server.py` (MIT):

1. `web.run_app(..., host=args.host)`: o upstream ignorava `--host` e subia em
   `0.0.0.0`; agora respeita `--host 127.0.0.1`.
2. Guarda contra path traversal no `voice_prompt` (issue #101): só aceita
   basename dentro de `voices/`.
3. `seed = int(request.query["seed"])`: o upstream usava `request["seed"]` e
   dava `KeyError` quando o cliente mandava `seed` (a UI manda
   `text_seed`/`audio_seed`, então não quebrava a UI).

Reaplicar após reinstalar o clone:

```bash
cd ~/strata/services/personaplex-src
git apply /home/user/strata/orquestrator/docs/personaplex-server.patch
```

## 3. Subir/parar

### Pelo scheduler (uso normal, swap automatico)

```bash
# texto: qualquer POST /v1/chat/completions derruba a voz e carrega o LLM
curl -X POST http://127.0.0.1:8080/admin/personaplex/start   # LLM idle -> voz default
curl -X POST 'http://127.0.0.1:8080/admin/personaplex/start?backend=turnbased'
curl -X POST http://127.0.0.1:8080/admin/personaplex/stop    # voz -> nada; texto carrega depois
curl http://127.0.0.1:8080/admin/personaplex/status
curl http://127.0.0.1:8080/status | jq .personaplex,.voice
```

- `start`: 409 se houver pedido de LLM em voo/fila ou carga; se o LLM estiver
  ocioso, para o LLM (sem recarregar), espera a VRAM e chama o script do
  backend pedido com `start --scheduler`. Sem `backend`, usa o default
  (`personaplex`).
- `start?backend=turnbased` para o PersonaPlex antes de subir o Voxtral+Kokoro;
  `start?backend=personaplex` faz o caminho inverso. Backend desconhecido
  devolve 400; `nemotron` devolve 503 enquanto o script não existir.
- `stop`: chama `tools/personaplex-run.sh stop --scheduler` e **nao** carrega
  o LLM; o proximo texto carrega sob demanda.
- Qualquer `/v1/chat/completions` (e `/admin/load/{id}`): se a voz estiver no
  ar, o scheduler a para antes de enfileirar o LLM. Se a voz nao parar, o
  pedido recebe 503 `personaplex_busy` em vez de falhar 90 s depois com a GPU
  ocupada.
- `GET /status` inclui `personaplex` (`running`, `pid`, `health`, `llm`,
  `last_error`) e `voice` (`mode: personaplex|text`).

### Pelo script (manual/debug)

```bash
cd ~/strata/orquestrator
tools/personaplex-run.sh start     # para o LLM, espera a GPU 1, sobe a voz
tools/personaplex-run.sh status
tools/personaplex-run.sh logs 100
tools/personaplex-run.sh logs -f
tools/personaplex-run.sh stop      # para a voz e recarrega o orchestrator
```

Flags (podem vir antes ou depois do comando):

| flag | efeito |
|---|---|
| `--no-llm` | nao chama `/admin/stop` nem `/admin/load`; quem chamou gerencia o LLM |
| `--scheduler` | modo do scheduler: implica `--no-llm` e nao restaura o LLM em falha |

Sem flags o comportamento manual continua igual ao anterior.

`start` (manual) faz, em ordem:

1. confere porta 8998 e arquivos;
2. `POST http://127.0.0.1:8080/admin/stop` e espera até 120 s o scheduler
   ficar `stopped` (ele só para quando não há pedido em voo/fila);
3. exige ≥ 11.000 MiB livres na GPU 1;
4. sobe com `CUDA_VISIBLE_DEVICES=1` (dentro do processo vira `cuda:0`),
   `setsid`, log/PID em `~/.local/state/orquestrator/`;
5. espera HTTP 200 em `/` por até 240 s. Se falhar, **recarrega o LLM**
   automaticamente.

`stop` envia SIGTERM, espera 30 s, espera a VRAM e faz
`POST /admin/load/orchestrator` (modelo configurável em
`PERSONAPLEX_RESTORE_MODEL`). O POST bloqueia até o modelo ficar pronto
(timeout de 300 s; um timeout de 10 s abortava um load que estava em
andamento) e o script ainda faz polling por até 180 s. `stop` é idempotente:
com a voz já parada e o LLM carregado, retorna em <1 s.
`PERSONAPLEX_NO_RESTORE=1` pula a recarga (deixa a máquina sem LLM; use só em
manutenção).

O scheduler chama o script com `--scheduler` e redireciona a saida para
`~/.local/state/orquestrator/logs/voice-script.log` (o cabecalho de cada acao
inclui o backend). O script usa stdout em arquivo (nao em pipe) justamente para
nao herdar o pipe do processo Moshi.

Comando manual equivalente (para debug):

```bash
cd ~/strata/services/personaplex-src
CUDA_VISIBLE_DEVICES=1 \
  ~/strata/services/personaplex-venv/bin/python -m moshi.server \
  --host 127.0.0.1 --port 8998 \
  --hf-repo kyutai/personaplex-rl-seamless \
  --moshi-weight ~/strata/models/personaplex-4bit/model_bnb_4bit.pt \
  --mimi-weight ~/strata/models/personaplex-4bit/tokenizer-e351c8d8-checkpoint125.safetensors \
  --tokenizer ~/strata/models/personaplex-4bit/tokenizer_spm_32k_3.model \
  --voice-prompt-dir ~/strata/models/personaplex-4bit/voices \
  --static ~/strata/services/personaplex-ui \
  --quantize-4bit --num-codebooks 8 --context 2048 --device cuda
```

Variáveis úteis (ou `~/.config/personaplex.env`):

| Variável | Default | Uso |
|---|---|---|
| `PERSONAPLEX_CONTEXT` | `2048` | 2048 frames ≈ 164 s; `1024` se faltar VRAM |
| `PERSONAPLEX_NUM_CODEBOOKS` | `8` | menos codebooks = menos compute/qualidade |
| `PERSONAPLEX_PORT` | `8998` | porta HTTP/WS |
| `PERSONAPLEX_GPU` | `1` | GPU física; o script exige ≥ 11 GiB livres |
| `PERSONAPLEX_RESTORE_MODEL` | `orchestrator` | modelo recarregado no `stop` |
| `PERSONAPLEX_NO_RESTORE` | `0` | `1` não recarrega o LLM |
| `PERSONAPLEX_NO_LLM` | `0` | `1` equivale a `--no-llm` (nao chama `/admin/*`) |
| `PERSONAPLEX_MIN_FREE_MIB` | `11000` | trava de segurança de VRAM |

O scheduler le a secao `personaplex:` do `config.yaml` (`enabled`, `script`,
`host`, `port`, `health_path`, `pid_file`, `start_timeout_s`,
`stop_timeout_s`). Variaveis de ambiente equivalentes para o processo do
scheduler: `PERSONAPLEX_SCRIPT`, `PERSONAPLEX_HOST`, `PERSONAPLEX_PORT`,
`PERSONAPLEX_HEALTH_PATH`, `PERSONAPLEX_PID_FILE` (uteis em um drop-in do
systemd). O `PERSONAPLEX_*` lido pelo script continua valendo para o modo
manual; mantenha porta/host iguais nos dois.

### Contexto e VRAM

O default do modelo é 3000 frames (~4 min de KV). Ficamos em **2048** para
deixar ~2,7 GiB de folga na 3060; a sessão dura ~164 s de histórico. Se o
discurso for mais longo, o modelo continua (janela deslizante), mas perde o
início. Se houver OOM (não houve), use `PERSONAPLEX_CONTEXT=1024`.

## 4. Testes feitos (2026-11-19)

### Swap automatico pelo scheduler (12:35–12:37 -03)

Medido no host real (GPU0+GPU1), com o manager novo:

| cenario | medicao |
|---|---|
| voz no ar -> texto (`POST /v1/chat/completions`) | 32,4 s no total; script stop **1,7 s**, 8998 fechou, LLM `orchestrator` `ready` em **30,2 s**, chat 200 |
| LLM idle -> voz (`POST /admin/personaplex/start`) | **20,5 s** (LLM stopped em 0,7 s + PersonaPlex health 200); GPU1 9.185 MiB usados |
| LLM ready -> voz via proxy do OpenDots (`POST /api/voice/start`) | **28,3 s** (inclui o polling do proxy e o start do modelo) |
| `POST /admin/personaplex/stop` | **1,8 s**; LLM ficou `stopped` (o proximo texto carrega) |
| `GET /status` | `voice.mode=personaplex` com a voz e `text` com o LLM; `personaplex.health=200` |

Medicao nova com o registro de backends (19/11 17:00–17:05): PersonaPlex start
isolado **26,6 s**; texto -> PersonaPlex **31,4 s** (stop do LLM 0,8 s + start
30,5 s); PersonaPlex -> turnbased **31,3 s** (stop 2,2 s + start 29,0 s);
turnbased -> texto **32,8 s** (stop da voz 2,1 s + load do orchestrator ~29,5 s).
O status agora inclui `backend`/`default_backend`/`backends`; ver
`docs/voice-local.md`.

O bug do primeiro `start` (script terminava, mas o `communicate()` ficava
esperando EOF de um neto) foi corrigido redirecionando a saida do script para
arquivo e esperando `proc.wait()`. O manager tambem considera sucesso quando a
porta 8998 responde 200 mesmo se o processo pai do script falhar.

### Ciclo de swap manual (historico)

Testado ponta a ponta em 19/11: `stop` → LLM `orchestrator` `ready` em ~7 s e
chat de 8 tokens OK (`reasoning_content` presente) → `start` → voz 200 em
~27 s. O `stop` com a voz já parada retornou em 0,4 s. Um timeout curto de
10 s no `POST /admin/load` foi corrigido; o endpoint só responde depois da
carga.

### Carga

- `start` → health 200 em ~25 s (carregamento + warmup).
- Log: `GPU memory after pre-quantized load`; `nvidia-smi` logo após: **9.185
  MiB usados, 2.726 MiB livres** na GPU 1. Após várias sessões: ~9,24 GiB.
- GPU 0 intocada (apenas Xorg/Firefox/herdr, ~0,9 GiB); scheduler `stopped`.
- RAM do processo: ~3,28 GB RSS; `free` ~10 GB usados / 20 GB disponíveis.

### UI web

- `GET http://127.0.0.1:8998/` → 200, HTML do PersonaPlex; assets 200.
- Headless Chrome (1280×900) renderizou a tela inicial e o iframe cross-origin
  em `http://127.0.0.1:8899` (sem `X-Frame-Options`).
- Teste real com microfone fake (Chrome `--use-fake-device-for-media-stream`,
  WAV de 40 s): clique em Connect, handshake, áudio do servidor e transcrição
  na tela. Stats do client:
  - `Audio played: 0:16.58`, `Missed audio: 0:00.02`;
  - `Latency: 0.155–0.166 s`;
  - `Min/Max buffer: 0.002 / 0.112`.
- Screenshots: `/tmp/opencode/personaplex-ui.png` (tela inicial) e
  `/tmp/opencode/personaplex-ui-live.png` (conversa).

### WebSocket / áudio (sem browser)

`tools/personaplex-test.py` envia WAV 24 kHz como Opus (frames de 80 ms),
recebe Opus, salva WAV e mede tempos. Teste com
`assets/test/input_assistant.wav` (pergunta sobre arroz grudento e guarnição):

- handshake: **3,0–3,25 s** (prefill do system prompt a cada sessão);
- primeiro áudio do servidor: **~0,3 s após o handshake**;
- entrada de 40 s + 15 s de silêncio; saída de **54,7 s**;
- taxa: **~0,95–1,04 s de áudio por segundo de parede** (tempo real);
- texto do servidor transcrito pelo Whisper local:

  > “Hey, let me know if you have any questions. Hmm, make sure you rinse the
  > rice, use the right water to rice ratio, don't over cook it, add a little
  > butter or oil, then cover it tight, that usually keeps it from getting
  > sticky. Yeah, a quick garnish could be sliced fresh herbs like parsley or
  > chives, a drizzle of lemon juice, a sprinkle of toasted sesame seeds, even
  > a little bit of turmeric or sushi seasoning gives a bright pop…”

- O modelo respondeu **nas pausas do usuário** (8–16 s e 26–34 s), ficando em
  silêncio enquanto o usuário falava. É full-duplex de verdade, não
  turn-based.

### Interrupção (barge-in)

Teste: pergunta sobre envio de peça (`input_service.wav`), e aos 8 s o áudio é
trocado pela pergunta do arroz (`input_assistant.wav`). Transcrição da saída:

> “Hmm, no guarantee. I can't promise it will ship. I can only... Okay, so the
> trick is to keep the heat gentle. Add a bit of water or a splash of milk.
> Stir constantly. Don't let it boil too hard and turn it off as soon as it
> starts to bubble…”

Ou seja: ele **terminou a frase anterior** e depois respondeu à nova pergunta;
não cortou instantaneamente no meio da palavra. Para barge-in imediato, o
modelo RL é melhor que o base, mas o 4-bit ainda tem latência de reação. Na
prática, o cliente toca o áudio e o usuário pode falar por cima; o modelo
responde ao novo tópico em seguida.

### Qualidade

- Inglês natural e coerente; respondeu corretamente às duas perguntas
  (arroz e guarnição) e à pergunta de logística.
- Whisper local transcreveu a saída sem erros graves (“sushi seasoning” virou
  “slushy seasoning” na transcrição, mas o áudio é inteligível).
- Vozes testadas: `NATF0.pt`, `NATF2.pt`; as 18 opções `NATF*`, `NATM*`,
  `VARF*`, `VARM*` estão em `voices/`.
- **Não fala português.** Não use para atendimento pt-BR.

## 5. Portas e convivência

| Porta | Serviço | Observação |
|---:|---|---|
| 8998 | PersonaPlex (HTTP UI + WS `/api/chat`) | bound `127.0.0.1`; uma sessão por vez |
| 8794 | OpenDots (produção) | `/voice` embute 8998 em iframe; `/api/voice/status` → `reachable:true` |
| 3000 | Open WebUI | não foi alterado; chat depende do LLM no scheduler |
| 8080 | Scheduler `orquestrador` | `/admin/stop`, `/admin/load/{mid}`, `/status` |
| 8793 | faster-whisper (CPU) | usado nos testes de transcrição |

**Swap, não coexistência.** O scheduler usa as duas 3060 para o LLM. Com a voz
no ar (~9,2 GiB na GPU 1), o `orchestrator` (Sage, ~21 GB) não cabe. O serviço
de voz fica **exclusivo**, mas o swap agora e automatico:

- um pedido de texto (`/v1/chat/completions`) para a voz e carrega o LLM;
- `POST /admin/personaplex/start` para o LLM ocioso e sobe a voz;
- a pagina `/voice` do OpenDots chama o start via proxy antes de carregar o
  iframe.

Nada precisa ser feito a mao. Se um pedido de texto chegar enquanto a voz esta
subindo, ele espera o start terminar e entao derruba a voz (o lock do manager
serializa). Se houver pedido de LLM em voo, o start devolve 409 e nao mexe em
nada.

### Limitação operacional do `/admin/stop`

`/admin/stop` só para o LLM quando **não há pedidos em voo nem na fila**. Em
19/11 havia dois pedidos `coder` órfãos (cliente desconectado) na fila; o
`stop` ficou 120 s sem efeito e o scheduler alternou `coder`/`orchestrator`
até drenar. O gerenciador do PersonaPlex devolve **409** nesse caso em vez de
esperar 120 s. Se acontecer de novo:

- aguarde a fila drenar e chame o start de novo;
- **não** mate o processo do scheduler nem o `llama` à mão;
- o script manual (`--no-llm` ou sem flags) continua disponivel, mas nao
  contorne o 409 do scheduler.

## 6. Limitações conhecidas

- **English-only**; sem pt-BR.
- **Uma sessão por vez** (lock global do Moshi). O segundo cliente recebe erro
  ou fica esperando; o OpenDots deve abrir uma aba por vez.
- **Sem auth**; bound em loopback. Não exponha 8998 na rede. O iframe do
  OpenDots usa `/voice/app` (mesma origem, proxy only-static); o WebSocket vai
  direto para `127.0.0.1:8998` e o CSP libera `ws://127.0.0.1:8998`.
- **Microfone no iframe**: dentro do `/opendots` do Open WebUI o quadro pai
  nao delega `microphone`; use **Open in new tab** em `/voice` para abrir
  direto em `127.0.0.1:8794` (contexto seguro para `getUserMedia`).
- **Contexto 2048** (~164 s); o modelo não tem memória longa nem tools/RAG.
- **Checkpoint 4-bit de terceiros**, com `torch.load(weights_only=False)` no
  loader (pickle). O SHA-256 foi conferido; ainda assim, é código/pesos não
  auditados linha a linha. Rode só localmente.
- **Barge-in não é instantâneo**: ele tende a terminar a frase antes de
  responder ao novo tópico.
- **Setup de sessão ~3 s** (prefill do system prompt). A UI mostra “connecting”
  nesse intervalo.
- **Sem systemd**: não sobe no boot; o scheduler sobe a voz sob demanda via
  script, mas o script em si nao e um servico.
- **Restart do scheduler derruba a voz**: o PersonaPlex iniciado pelo
  `orquestrator.service` fica no cgroup do servico; `systemctl --user restart
  orquestrator` mata o processo (KillMode=mixed). Depois do restart,
  `GET /status` mostra a voz parada e a proxima `/voice` (ou
  `POST /admin/personaplex/start`) sobe de novo. Se a voz foi iniciada a mao
  pelo script no terminal do usuario, ela nao esta nesse cgroup.

## 7. Rollback

```bash
cd ~/strata/orquestrator
# com o manager: pare a voz; o proximo texto carrega o LLM
curl -X POST http://127.0.0.1:8080/admin/personaplex/stop
# ou o script manual (recarrega o LLM):
tools/personaplex-run.sh stop          # voz para, orchestrator volta
# desligar o gerenciador sem remover nada: personaplex.enabled: false no config.yaml
# opcional: remover tudo
rm -rf ~/strata/services/personaplex-src \
       ~/strata/services/personaplex-venv \
       ~/strata/services/personaplex-ui \
       ~/strata/models/personaplex-4bit \
       ~/.local/state/orquestrator/personaplex.pid \
       ~/.local/state/orquestrator/logs/personaplex.log
```

O `stop` restaura o LLM; se ele falhar, rode manualmente:

```bash
curl -X POST http://127.0.0.1:8080/admin/load/orchestrator
```

Nada foi instalado com sudo/systemd; não há container, firewall ou alteração no
Open WebUI/OpenDots por este serviço.

## 8. Referências

- Relatório completo: `/tmp/opencode/voice-research/RELATORIO-voz-realtime.md`
- Fork 4-bit: https://huggingface.co/brianmatzelle/personaplex-7b-v1-bnb-4bit
- Base NVIDIA: https://huggingface.co/nvidia/personaplex-7b-v1 (gated)
- RL Kyutai: https://huggingface.co/kyutai/personaplex-rl-seamless
- Código oficial: https://github.com/NVIDIA/personaplex (MIT)
- Licença NVIDIA Open Model: https://www.nvidia.com/en-us/agreements/enterprise-software/nvidia-open-model-license/
- OpenDots `/voice`: `docs/opendots.md`, `docs/continuacao.md`
