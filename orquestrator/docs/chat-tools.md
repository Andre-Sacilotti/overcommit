# Tools do chat: design, seguranca e integracao

Status: **motor e router prontos, ainda nao ligados ao agendador**. Esta rodada
criou apenas arquivos novos para evitar conflito com o subagente que implementa
sessoes persistentes de chat em `orq/web/*`, `orq/store.py` e `orq/api.py`.
`scheduler.py`, `config.yaml` e o servico `orquestrator.service` nao foram tocados.

## Arquivos

| Arquivo | Papel |
|---|---|
| `orq/chat_tools.py` | motor das tools: schemas, validacao, limites, aprovacao, execucao |
| `orq/chat_tools_api.py` | router stand-alone: `GET /api/chat/tools`, `POST /api/chat/tools/execute`, `POST /api/chat/vision/image`, `POST /api/chat/vision/pdf`, `POST /api/chat/uploads` |
| `tests/test_chat_tools.py` | 22 testes sem GPU/rede externa |
| `docs/chat-tools.md` | este documento |

## Tools

| Tool | Executa sozinha? | Limites default | Observacoes |
|---|---|---|---|
| `fetch` | sim | 15 s, 2 MB, 20k chars no texto | GET http/https, SSRF bloqueado, allowlist |
| `read_file` | sim | 200 KB lidos, 20k chars no texto | binario e reportado, nao despejado |
| `write_file` | **aprovacao** | 1 MB novo, backup 10 MB | backup do existente, escrita atomica |
| `run_script` | **aprovacao** | 60 s, 100 KB por stream | sem shell/stdin/sudo, env sanitizado |
| `pdf_extract` | sim | 50 MB, 20 paginas, 20k chars | pdftotext → pypdf → PyMuPDF |
| `image_inspect` | sim | 25 MB, OCR 10k chars | Pillow/EXIF + tesseract (fallback; 4 modelos tem vision) |
| `artifact_create` | sim | 2 MB, 100 arquivos, 60 s | publica HTML/arquivos no Artifact Server local; staged upload com SHA-256 |
| `artifact_list` | sim | 100 itens | lista artifacts por projeto/busca |

Data URI de vision usa um cap separado de 8 MB (`limits.vision_max_bytes`) para
nao mandar base64 gigante ao backend; a imagem pode ter ate 25 MB para OCR.

Retorno uniforme, sempre JSON-serializavel:

```json
{"ok": true, "summary": "...", "text": "...", "meta": {"...": "..."}}
{"ok": false, "approval_required": true, "summary": "...",
 "text": "...", "preview": {"...": "..."}, "meta": {"approval_token": "..."}}
```

`ok` significa "a acao pedida terminou bem". Preview de aprovacao tem
`ok: false` + `approval_required: true`; nada foi executado.

Schemas OpenAI/llama.cpp ficam em `tool_schemas()` (`type: function`,
`function.name/description/parameters`). `approved` **nao** e um parametro de
tool: nao aparece no schema e nao pode ser setado pelo modelo.

## Imagem, PDF e vision (atualizado 2026-11-18)

O main agent confirmou vision local em **4 dos 5 modelos**. O desenho deve usar
**imagem nativa quando o modelo escolhido tem vision** e OCR/metadados apenas
como fallback:

| Modelo | Entrada de imagem | Como foi verificado |
|---|---|---|
| `orchestrator` (Sage) | **sim** | mmproj `Sage-A1.5-mmproj.gguf`, projector na CPU, contexto 64K; teste real HTTP 200 em 50,5 s; reasoning descreveu a imagem vermelha/borda/ORQ |
| `planner` (Qwen3.8-27B) | **sim** | mmproj-BF16, `--image-min-tokens 1024`; teste real HTTP 200 em 23 s e vision ativa |
| `coder` (Strata Flash-Next) | **sim** | `profiles/coder.json` com `vision.mmproj`, `strata-vision`, `ui_vision_enabled` e `--vision`; teste real HTTP 200 em 72,1 s e reasoning descreveu corretamente |
| `coder3d` (Qwen3.5-4B GLB-3D) | **sim** | `mmproj-Qwen3.5-4B-BF16.gguf` (675.568.768 B, sha256 `ae08d9d7…454b91`) + `--mmproj` no `config.yaml`; teste HTTP 200 em 10,7 s (carga 8,1 s), vision ativa com variacao de cor |
| `researcher` (MiroThinker) | nao | texto puro; os repos GGUF nao trazem mmproj |

Os quatro modelos com vision estao marcados `input: [text, image]` no
`~/.omp/agent/models.yml`; `researcher` segue `[text]`. O omp/config e do main
agent; esta rodada nao alterou/baixou modelos.

Fluxo recomendado na UI/sessao de chat:

1. **Modelo com vision (`orchestrator`, `planner`, `coder`, `coder3d`):** anexe
   a imagem como parte de conteudo OpenAI multimodal:

   ```json
   {"role": "user", "content": [
     {"type": "text", "text": "Descreva a imagem e o erro no print."},
     {"type": "image_url", "image_url": {"url": "data:image/png;base64,..."}}
   ]}
   ```

   Nao chame `image_inspect` para "ver" a imagem: o modelo ja recebe os pixels.
   Use `ChatTools.image_data_uri(path)` (metodo de UI, nao tool) para validar o
   path no root, limitar tamanho, converter BMP/TIFF/GIF para PNG e montar o data
   URI. `GET /api/chat/tools` reporta `vision_models` em `capabilities.image`.
   Para anexos ja salvos (reload de sessao), a UI pode pedir
   `POST /api/chat/vision/image {"path": "uploads/<chat_id>/x.png"}` e usar o
   `data_uri` retornado. O data URI de vision e limitado a 8 MB; para imagens
   maiores, reduza/redimensione antes de anexar. Nao coloque o data URI no
   resultado de uma tool/modelo: ele iria para o contexto e pode ter megabytes.
2. **Modelo sem vision (`researcher`):** chame `image_inspect`, que entrega
   dimensoes/formato/EXIF e OCR. Deixe claro no prompt/UI que e OCR, nao
   compreensao visual.
3. **PDF:** primeiro `pdf_extract` (camada de texto). Se o PDF for escaneado,
   `pdf_extract` retorna `ok: false`; para um modelo com vision, a UI pode
   rasterizar as paginas com `POST /api/chat/vision/pdf` (`ChatTools.pdf_pages_data_uris`,
   PyMuPDF ou `pdftoppm`, default 5 paginas/120 dpi, cap 8 MB por pagina/24 MB
   total) e enviar cada `data_uri` como `image_url`. Em modelo de texto, use OCR
   de imagem; hoje nao ha OCR direto de PDF no motor.
4. **`fetch`:** continua sendo GET textual (HTML→texto, JSON etc.). Ele nao
   devolve bytes de imagem e nao cria data URI. Para uma imagem remota com
   vision, baixe pelo fluxo de upload/anexo (ou uma tool futura que grave em
   `chat_uploads`) e anexe como `image_url`; para modelos de texto, salve e use
   `image_inspect`.

Configuracao opcional do router (default
`["orchestrator", "planner", "coder", "coder3d"]`):

```yaml
chat_tools:
  vision_models: [orchestrator, planner, coder, coder3d]
```

Nada foi baixado, carregado ou reiniciado nesta rodada para habilitar vision: o
main agent ja fez config/testes/restart e e dono do `config.yaml`, do omp e do
servico.

## Fluxo de aprovacao

1. O modelo emite `tool_calls` (`write_file` ou `run_script`).
2. O cliente chama `POST /api/chat/tools/execute` com `name`, `arguments` e
   `approved` ausente/false.
3. O motor valida tudo, monta o preview e responde `approval_required: true` com
   `preview` e `meta.approval_token`. Nada e escrito/executado.
4. A UI mostra o card de aprovacao. So um clique humano envia o mesmo pedido com
   `approved: true` e, de preferencia, o `approval_token`.
5. O token e um hash de integridade de args + estado do arquivo/script. Se o
   arquivo ou os args mudarem entre preview e aprovacao, a execucao e recusada
   (`meta.approval_expired: true`). O token **nao** substitui `approved`: nao e
   um segredo de autorizacao.

Boas praticas de UI:

- `write_file`: mostrar path, tamanho, se sobrescreve, hash/tamanho do existente,
  head do conteudo e aviso de backup. Ideal: diff lado a lado quando houver
  versao anterior.
- `run_script`: mostrar comando completo, cwd, timeout, hash do script e chaves
  do ambiente. Deixar claro que e execucao de codigo com os privilegios do
  usuario, nao um sandbox.
- Botoes "Aprovar" e "Cancelar". Cancelar vira um resultado de tool
  `{"ok": false, "error": "cancelado pelo usuario"}` e o loop segue sem executar.
- Nunca reaproveitar `approval_token` de outro chat/turno. O preview e barato;
  gerar de novo.

## Seguranca

### Paths e workspace

- Toda tool de arquivo aceita **path relativo**. Path absoluto e recusado.
- A resolucao usa `Path.resolve()` (segue symlinks) e exige que o resultado
  continue dentro do root. `..` e recusado explicitamente; symlink para fora do
  root e recusado antes de abrir/gravar.
- Roots: `workspace` (default) e, quando configurado pelo router, `uploads`
  (`state_dir/chat_uploads`). O path `uploads/<chat_id>/<nome>` e aceito pelas
  tools de leitura. Um subdiretorio real chamado `uploads` no workspace fica
  sombreado por esse alias; documente/evite.
- `write_file` confere tambem o diretorio pai resolvido; cria pais dentro do
  root, grava em arquivo temporario no mesmo diretorio e faz `os.replace`
  (atomico). Preserva o modo do arquivo existente. `write_file` so grava em
  `workspace`; `uploads` e populado apenas pelo endpoint de upload.
- Backup do existente em `state_dir/chat_backups/` (default do router) com
  timestamp + path sanitizado + sufixo unico. O backup e feito antes do
  `os.replace`. Arquivo existente acima de `write_backup_max_bytes` (10 MB) e
  recusado para nao copiar um arquivo gigante por acidente.
- `read_file` detecta NUL/controle (< 30%) e reporta binario sem texto. O cap e
  aplicado na leitura, nao depois.

### `run_script`

- `path`/`argv[0]` precisa ser arquivo regular executavel **no workspace** (o
  alias `uploads` e somente leitura para tools); `path` + `args` **ou** `argv`,
  nunca os dois.
- Sem `shell=True`. `cwd` default e o workspace (ou subdiretorio validado).
- `stdin=DEVNULL`; `start_new_session=True`; timeout derruba o grupo com
  `SIGKILL`; ao terminar, o grupo e limpo de novo para nao deixar daemon segurando
  pipes. stdout/stderr sao drenados em threads com cap por stream e depois
  cortados para o contexto do modelo.
- Ambiente construido do zero: `PATH`, `HOME=<workspace>`, `LANG/LC_ALL=C.UTF-8`,
  `TERM=dumb`, `TMPDIR=<state_dir>/chat_tmp`, `OMP_THREAD_LIMIT=1`. Segredos como
  `STRATA_API_KEY`, `OPENAI_API_KEY`, `AWS_*` etc. nao entram. `sudo`, `su`,
  `doas` e `pkexec` sao recusados como executavel/primeiro argumento.
- **Aviso:** isso nao impede o script de abrir `/etc/passwd`, acessar a rede ou
  chamar outro binario. A fronteira de seguranca e a aprovacao humana; um sandbox
  real exigiria namespaces/seccomp/container, fora do escopo.

### `fetch` e SSRF

- Apenas `http://` e `https://`; URL com userinfo (`user:pass@host`) e recusada.
- Resolve o host e verifica **todos** os IPs. Bloqueia loopback, privado,
  link-local, multicast, reservado, unspecified e qualquer `not is_global`
  (inclui `127.0.0.0/8`, `10/8`, `172.16/12`, `192.168/16`, `169.254/16`,
  `::1`, ULA e IPv4 mapeado em IPv6).
- Allowlist do operador aceita tres formas:
  - `host` — confia no host em qualquer porta;
  - `host:porta` — confia no par exato (ex.: `127.0.0.1:8787`);
  - CIDR — confia na faixa, mas ainda respeita as portas publicas permitidas.
- Sem allowlist de host, portas publicas permitidas sao 80/443.
- Redirects sao seguidos manualmente (max 3) e **cada destino e revalidado**;
  loop de redirect e recusado. Cookies/auth nao sao enviados; `trust_env=False`
  evita proxy/variaveis do ambiente.
- Corpo e lido em streaming ate 2 MB; o excesso e descartado e marcado
  `meta.truncated`. HTML vira texto por parser simples (remove `script`, `style`,
  `head`; blocos viram linhas).
- TOCTOU de DNS rebinding: entre a resolucao/validacao e o connect o DNS poderia
  mudar. Para o cenario local (dashboard em loopback, operador aprova allowlist)
  e um risco residual aceito e documentado. Uma versao futura pode pinar o IP no
  transporte e usar SNI/Host corretos.

### Uploads

- `POST /api/chat/uploads?chat_id=<id>&filename=<nome>` com corpo binario cru, ou
  `multipart/form-data` com campo `file` (quando `python-multipart` existe).
- `chat_id` validado (`[A-Za-z0-9][A-Za-z0-9_-]{0,63}`); nome passa por basename,
  NFKD/ASCII, `[A-Za-z0-9._-]`, sem dotfiles, ate 120 chars. Sem overwrite: em
  colisao vira `nome-1.ext`, `nome-2.ext`, ...
- Limite default 20 MB (`chat_tools.upload_max_bytes`, teto 64 MB). Grava com
  modo `0600` em `state_dir/chat_uploads/<chat_id>/`.
- Formatos: PNG, JPEG, GIF, WebP, BMP, TIFF e PDF. A extensao precisa bater com o
  magic bytes; `text/plain` renomeado para `.png` e recusado (415).
- Resposta inclui `ref` (`uploads/<chat_id>/<arquivo>`) para usar direto nas
  tools, `suggested_tool` (`image_inspect` ou `pdf_extract`) e `vision.models`.
  Se o modelo escolhido tem vision, prefira anexar o arquivo como `image_url`
  (o browser ja tem o `File`); use `ref` para OCR/PDF em modelos de texto.
- Nao ha TTL/limpeza automatica. O operador deve limpar
  `state_dir/chat_uploads` quando quiser; o dashboard futuro pode mostrar uso.

## Integracao no chat (merge posterior)

### Router

Em `scheduler.build_app`, depois de `register_api(app, cfg)`:

```python
from orq.chat_tools_api import register_chat_tools_api
register_chat_tools_api(app, cfg)
```

O router usa `cfg["state_dir"]` e a chave nova `chat_tools` (nao e necessario
editar `config.yaml` agora; sem `chat_tools.workspace`, o default seguro e
`state_dir/chat_workspace`, um diretorio vazio, e **nao** o cwd do agendador):

```yaml
chat_tools:
  workspace: /home/user/strata        # root de leitura/escrita/execucao
  allow_private_hosts:                 # SSRF: somente o necessario
    - "127.0.0.1:8787"
  upload_max_bytes: 20971520
  vision_models: [orchestrator, planner, coder, coder3d]  # vision local
  limits:                              # opcional; sobrescreve DEFAULT_LIMITS
    run_timeout_s: 60
    fetch_max_bytes: 2097152
    vision_max_bytes: 8388608
```

Se o router nao for registrado, `orq/chat_tools.py` continua importavel e
testavel; o front-end nao ganha nada ate o merge. Para um app isolado de
teste/smoke (sem scheduler/GPU): `from orq.chat_tools_api import build_app;
app = build_app(cfg)`. Prefira um `workspace` deliberadamente estreito (um
projeto ou um diretorio de trabalho), nao `$HOME`/`/`: todas as tools de arquivo
e o `run_script` operam nele.

### Loop de tool calls

O agendador **nao executa tools**: ele apenas repassa o campo `tools` ao backend
(inclusive no streaming, que ja repassa SSE). O loop e do cliente/UI:

1. `POST /v1/chat/completions` com `tools: tool_schemas()` e mensagens normais.
2. Se a resposta vier com `finish_reason: "tool_calls"` / `message.tool_calls`,
   acumule os deltas por `index` no streaming (`id`, `function.name`,
   `function.arguments` fragmentado).
3. Para cada call, chame `POST /api/chat/tools/execute` com o JSON de
   `function.arguments`.
4. Se `approval_required`, pare o loop e mostre a UI de aprovacao. Com aprovar,
   repita a chamada com `approved: true` + token; com cancelar, gere um resultado
   de erro local.
5. Anexe a mensagem do assistant com `tool_calls` **e** uma mensagem por tool:
   `{"role": "tool", "tool_call_id": <id>, "name": <name>, "content": "<JSON curto>"}`.
6. Repita no maximo 6 iteracoes ou ate nao haver tool calls. O JSON da tool deve
   ir cortado (ex.: `text` no maximo 8k chars) para nao estourar o contexto; o
   `meta` resume tamanhos/truncamento.
7. Se o modelo chamar a mesma tool com os mesmos args em loop, pare e devolva
   erro ao usuario. O scheduler nao tem limite de loop por request.

Limites de contexto: `fetch`/`read_file`/`pdf_extract` ja cortam em 20k chars e
`run_script` em 20k chars, mas o cliente deve cortar de novo antes de reenviar ao
modelo (o orcamento de contexto e do modelo, nao da tool).

## UI futura (sem tocar em `orq/web/*` agora)

- Aba Chat: botao de clipe + drop zone; upload via `fetch('/api/chat/uploads?...',
  {method:'POST', body: file})`; chips de anexo com nome/kind/ref e botao remover.
- Ativar tools por padrao, com toggle "usar ferramentas" e indicador de iteracao.
- Card de tool call: nome, args resumidos, status (`rodando`, `ok`, `erro`,
  `aguardando aprovacao`, `cancelado`), `summary`; resultado expansivel com
  `text` e `meta`.
- Modal de aprovacao para `write_file`/`run_script` com preview, token e botoes.
  Nunca executar no `onclick` sem segundo passo claro.
- Imagem: se o modelo selecionado esta em `vision_models`, converter o anexo em
  `image_url` data URI e envia-lo na mensagem (nao chamar `image_inspect`); se o
  modelo e texto, chamar `image_inspect` e mostrar dimensoes, EXIF e OCR, com
  aviso "sem vision: OCR/metadados". O card de tool mostra o caminho escolhido.
- PDF: se o modelo tem vision, oferecer "enviar paginas como imagem" usando
  `POST /api/chat/vision/pdf` (max 5 paginas/120 dpi por default) e anexar os
  data URIs; senao, `pdf_extract` e aviso de PDF escaneado.
- Persistencia: o subagente de sessoes e dono do store/UI; as mensagens de tool
  devem ser salvas junto com o chat (assistant com `tool_calls` + role `tool`).
  O `chat_id` do upload deve ser o mesmo da sessao para evitar orfaos.
- Uploads referenciados por `ref`; nao reenviar bytes ao modelo, so o resultado
  da tool.

## Selecao de backend PDF e imagem

`pdf_extract` detecta em tempo de execucao:

```json
{"available": ["pdftotext", "pypdf", "pymupdf"], "missing": []}
```

Sem backend, retorna erro estruturado listando o que falta; **nada e instalado
automaticamente**. Por default tenta `pdftotext`, depois `pypdf`, depois
`PyMuPDF`; `backend` explicito desativa o fallback. PDF escaneado (sem camada de
texto) retorna `ok: false`; para vision, use a rasterizacao separada
`pdf_pages_data_uris`/`POST /api/chat/vision/pdf`.

`image_inspect` usa Pillow para formato/dimensoes/modo/EXIF e `tesseract` para
OCR quando instalado. `capabilities()` agora reporta `vision_models` (default
`orchestrator`, `planner`, `coder`, `coder3d`), `vision_available`,
`tool_uses_vision: false` e `preferred_input`. O metodo `image_data_uri()`
(fora do schema de tools) prepara o `image_url` para os modelos com vision;
`pdf_pages_data_uris()` faz o mesmo para paginas de PDF via PyMuPDF ou
`pdftoppm` (nao e tool; use pela UI/endpoint).

## Artifacts (2026-11-19)

`artifact_create` publica no Artifact Server oficial
(`http://127.0.0.1:8788`, veja `docs/artifacts.md`) e `artifact_list` consulta a
mesma instalacao. Ambas executam sem aprovacao humana (nao escrevem no
workspace; publicam conteudo imutavel e sandboxed no servidor de artifacts).

Parametros de `artifact_create`: `title` (obrigatorio), `description`, `html`
(publica como `index.html`), `files` (`[{path, content, encoding?: text|base64}]`),
`project` (id `prj_...` ou nome; cria o projeto se nao existir), `tags`,
`entry`, `routing` (`static|spa`) e `public`. O retorno traz `artifact_id`,
`version_id`, `review_url`, `artifact_url` e `version_url`.

O Artifact Server nao tem campo de descricao: `description` volta no
`meta.description` do resultado. Limites default: 2 MB e 100 arquivos por
publicacao. O token e lido de
`~/strata/services/artifact-server-data/local-api-token` a cada chamada
(`chat_tools.artifact_server`) e nunca vai para o modelo nem para o browser.

Testes: `python3 -m pytest -q tests/test_artifact_tools.py` (3 testes com um
Artifact Server fake) e o teste real descrito em `docs/artifacts.md`.

## Limitacoes conhecidas
- **Visao:** `orchestrator` (Sage), `planner` (Qwen3.8-27B), `coder` (Strata) e
  `coder3d` tem vision local; use `image_url` data URI nesses modelos.
  `researcher` (MiroThinker) e texto puro e depende de `image_inspect`
  (OCR/EXIF), que nao e compreensao visual. Nenhum modelo de visao foi baixado
  ou carregado nesta rodada; o main agent ja configurou/testou/reiniciou os
  quatro.
- **Modelos locais como tool-callers:** a confiabilidade varia. `coder3d` nao e
  um tool-caller geral (ver `docs/coder3d.md`); use modelos maiores para o loop
  de tools e sempre valide args no backend (feito aqui).
- **MiroThinker (`researcher`) e tools:** o modelo foi treinado no formato MCP
  `<use_mcp_tool>`, enquanto o llama.cpp/OpenAI espera `<tool_call>`. Sem ajuste
  ele devolve XML cru no `content` em vez de `tool_calls`. O scheduler agora:
  injeta um `tool_prompt` obrigatorio no system prompt quando a request tem
  `tools` (nunca em texto puro), converte `<tool_call>`, `<use_mcp_tool>` e o
  `<tools>` malformado para `tool_calls` OpenAI, e sintetiza SSE quando o cliente
  pediu stream (o upstream e forcado a non-stream para normalizar).
  Config: `researcher.tool_call_format: miro` + `tool_prompt` no `config.yaml`.
  Testes: `tests/test_tool_prompt.py`; suite completa 177 testes. O Miro pode
  fazer varias buscas em sequencia (deep research); o limite e o loop de tools do
  cliente. Se o texto puro for usado, o prompt nao e injetado. Amostragem do
  Miro ajustada ao card: `temp 1.0`, `top_p 0.95`, `repeat_penalty 1.05`
  (top_k/min_p nos defaults do llama.cpp). Com resultado rico (snippets), o
  segundo turno fecha a resposta; com resultado pobre ele busca mais. O parser
  adapta os argumentos ao schema real da tool: `search_web` do Open WebUI usa
  `query` (mapeia de `objective`/`search_queries`) e o do OpenDots usa
  `objective`/`search_queries`; chaves fora do schema sao removidas.
- **Fetch:** nao executa JavaScript, nao faz login/cookies, nao envia POST, nao
  devolve binarios e faz extracao HTML heuristica. Sites com paywall/anti-bot
  podem falhar. DNS rebinding e risco residual.
- **PDF:** `pdf_extract` cobre so a camada de texto; PDF escaneado nao tem OCR
  direto no motor. Para modelos com vision, `pdf_pages_data_uris` rasteriza ate
  5 paginas por default (PyMuPDF/`pdftoppm`); caps de 20 paginas / 50 MB no
  texto e 8 MB por pagina renderizada.
- **Imagem:** OCR depende de idioma/fonte/qualidade do tesseract; EXIF pode vir
  incompleto ou ausente.
- **run_script:** nao e sandbox de SO. Aprovacao e a fronteira; um script
  aprovado pode acessar arquivos/rede com os privilegios do usuario.
- **PDF/imagem:** parsers (pypdf/PyMuPDF/Pillow/tesseract) processam input nao
  confiavel no processo do agendador; mantenha as libs atualizadas e trate
  uploads como nao confiaveis. `pdf_extract` limita paginas/tamanho, mas nao e
  um sandbox de parser.
- **Auditoria:** as tools nao gravam ledger proprio; quem integrar deve logar
  chamadas/aprovacoes (o store existente e do outro subagente). O
  `approval_token` e integridade, nao autenticacao.
- **API:** `local_post_ok` (Host/Origin loopback) e a unica protecao; nao ha
  token CSRF proprio, igual ao restante do dashboard.
- **Uploads e backups:** sem TTL/quota agregada; o limite e por arquivo/backup.
  Uploads ficam em `state_dir/chat_uploads` e backups em
  `state_dir/chat_backups` ate limpeza manual.

## Testes e ambiente

```bash
python3 -m pytest -q tests/test_chat_tools.py   # 22 testes
python3 -m pytest -q tests/                     # suite completa
```

Cobertura nova: schemas; read (cap/binario/traversal/symlink); write (aprovacao,
backup, cap, traversal, symlink, token expirado, backup grande, uploads read-only);
run (aprovacao,
env sanitizado, argv, timeout, cap de saida, sudo/executavel); fetch (SSRF
default/IPv6/link-local, allowlist, HTML→texto, redirect SSRF, cap, 404, esquemas
invalidos); PDF (texto real, arquivo invalido, cap, rasterizacao para vision);
imagem (Pillow/EXIF, OCR, data URI/vision, symlink); API (tools/execute, 403 por
Origin, upload cru/multipart de imagem e PDF, traversal de filename, formato
invalido, vision image/pdf).

Bibliotecas detectadas neste ambiente (nenhuma instalada nesta rodada):

- Pillow 11.2.1
- pypdf
- PyMuPDF (`fitz`)
- `pdftotext` e `pdfinfo` em `/usr/bin`
- `tesseract` em `/usr/bin`
- `python-multipart` para o modo multipart

Ausencias sao degradadas: PDF sem extrair retorna `ok: false` com a lista; imagem
sem Pillow retorna erro estruturado; sem tesseract o OCR e pulado. Nao houve uso
de GPU, download de modelo, restart do `orquestrator.service` ou kill do
`coder3d`.
