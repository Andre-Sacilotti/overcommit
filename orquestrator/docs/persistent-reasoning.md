# Modo persistente (`persistent-reasoning`)

Inspirado no *persistent reasoning* da OpenAI (prazo de 24 h, ferramenta de relógio, renovações e corte no
prazo), adaptado para o loop agêntico do **opencode2** e para os modelos locais. Os engines não mudam: o que
existe é um contrato em volta da sessão do opencode:

- **Plugin** `orquestrator/opencode/plugins/persistent-reasoning/` (dono do run, do relógio e do loop);
- **Espelho** no orquestrador (`orq.db` + `/api/persistent` + seção “Modo persistente” no dashboard).

O run só existe na sessão em que o usuário invocou `/persistent`. Sessão que nunca invocou o comando não é
tocada: os hooks retornam antes de mexer em `system`, `messages` ou `tools`, e as três ferramentas do plugin
(registradas globalmente por exigência da API de plugins do opencode) são removidas de `event.tools` em toda
sessão sem run. O teste E2E compara o request de uma sessão intocada com e sem o plugin: `tools`, `system` e
`messages` saem idênticos.

## Uso no opencode2

```
/persistent [duração] <objetivo>    liga o modo (padrão 24h; duração: 30s, 10m, 2h, 1d)
/persistent extend [duração]        renova o prazo (padrão: a janela atual) e retoma se estiver parado
/persistent off                     desliga o modo na sessão e tira o run
```

Exemplos: `/persistent 2h corrigir o teste que falha no CI e deixar o pytest verde`;
`/persistent investigate why the build is flaky` (24h). O texto depois da duração vira o objetivo e é
enviado como prompt normal ao modelo. O comando sem objetivo só registra a ajuda no log; o status ao vivo fica
no dashboard (não há `/persistent status`).

Ferramentas visíveis **só** durante o modo (diretas, fora do Code Mode):

| Ferramenta | O que faz |
|---|---|
| `persistent_clock` | devolve hora UTC atual, cutoff, restante e estado do run |
| `persistent_note` | anexa nota ao diário do run (o que tentou, o que aconteceu, próximo passo) |
| `persistent_done` | `summary` + `evidence`: marca o objetivo como cumprido e encerra as continuações |

`persistent_clock` e `persistent_done` são inspirados no `clock` hospedado e no fim de resposta da OpenAI;
`persistent_note` é o análogo local de “usar o que aprendeu em cada tentativa” sobrevivendo à compactação.

## Ciclo de vida

Estados do run: `active`, `done` (objetivo cumprido via `persistent_done`), `incomplete`
(`reasoning_deadline_exceeded`, prazo vencido) e `stopped` (só no espelho, depois de `/persistent off`).
Motivos: `activated`, `turn_start`, `updated`, `satisfied`, `reasoning_deadline_exceeded`, `stopped`.

- **Ativação** (`/persistent ...`): cria run novo (objetivo, janela e `run_id` novos), `deadline = agora +
  duração` em UTC absoluto, estado `active`, motivo `activated`.
- **A cada passo do modelo** (hook `context`):
  - `system` ganha um bloco estático `<context key="persistent-reasoning">` com objetivo, cutoff, janela e
    regras. O texto não muda entre passos do mesmo run — só em ativação/renovação — para preservar o cache de
    prefixo do motor;
  - no **fim** de `messages` entra uma mensagem `user` com `<persistent-runtime>` (hora UTC, cutoff, restante,
    estado, passos, continuações, aviso de orçamento em 10% / 5% e o diário de notas). É o único texto que
    varia a cada passo, de propósito: fica na cauda e não invalida o prefixo;
  - as três ferramentas ficam visíveis (e são escondidas nas sessões sem run).
- **Fim do turno sem `persistent_done`**: o hook `experimental.idle` admite uma mensagem **sintética** de
  continuação na mesma execução (`ctx.session.synthetic`). Mensagem sintética não dispara o hook `prompt`, então
  não renova o prazo por acidente. Se ainda houver trabalho próprio em background (shell, subagente lançado
  pela sessão, codemode), o plugin espera: o hook roda de novo quando termina. Trabalho de sessão filha não
  segura a sessão mãe.
- **Objetivo cumprido**: `persistent_done` guarda `summary`/`evidence`, muda para `done`, limpa os timers e
  manda o modelo escrever a resposta final. No idle seguinte o plugin guarda essa resposta como resultado
  `final` e não continua mais.
- **Prazo**: é wall-clock (fila do orquestrador, carregamento do modelo e espera de ferramenta contam). Um
  passo em voo pode terminar; ao vencê-lo, o run vira `incomplete` e, se o loop ainda pedir o próximo passo,
  esse passo é um **relatório final sem ferramentas** (`deadline_reached: true`, `tools` vazio). Se o prazo
  venceu entre execuções, não há passo extra: o run fica `incomplete` e o idle não continua. Não há outro fim
  automático.
- **Falha de execução** (`session.execution.failed`): não há contador nem pausa. O plugin agenda nova
  continuação sintética depois de `PERSISTENT_RETRY_MS` (padrão 15 s, limitado ao restante do prazo) e segue
  tentando até o objetivo ou o prazo. O último erro fica no dashboard como informação.
- **Interrupção manual** (Esc / `session.execution.interrupted`): suspende a continuação (o hook de idle não
  roda em interrupção). Volta com uma mensagem sua na sessão (que **não** renova o prazo: é steer/retomada) ou
  com `/persistent extend` (renova, motivo `updated`).
- **Renovação**:
  - novo turno do usuário **depois** de `done`/`incomplete`, com o modo ainda ligado: abre run novo
    (`turn_start`, objetivo = texto do prompt, mesma duração anterior, diário/resultados zerados);
  - mensagem no meio de um run `active` (steer) ou retomada após interrupção: não renova nem troca o objetivo;
  - `/persistent extend [duração]`: renova o cutoff (`updated`), mantém objetivo/diário/resultados, limpa
    `wrapup_sent`/`suspended`, e admite continuação se a sessão estiver ociosa.
- **`/persistent off`**: remove o run, limpa timers e manda a linha `stopped` para o espelho. A próxima
  mensagem da sessão é uma sessão normal (as ferramentas somem do request).
- **Compactação**: o estado mora fora do transcript (arquivo do plugin). O hook `compaction` orienta o resumo a
  preservar objetivo, cutoff, estado e diário; depois da compactação o bloco estático e o lembrete voltam a
  ser injetados pelo hook `context`. O cutoff **não** é renovado.
- **Retomada após restart**: o estado fica em `state.json`; ao carregar, run `active` com prazo futuro e sessão
  ociosa (e não suspenso por interrupção) recebe continuação sintética depois de `PERSISTENT_RESUME_MS`
  (padrão 3 s). Run `active` cujo prazo passou durante a queda vira `incomplete`. Run interrompido não é
  retomado sozinho. (O opencode carrega plugins sob demanda; se o plugin ainda não foi carregado, a primeira
  mensagem na sessão já segue o run salvo normalmente.)

Subagentes lançados durante o modo não são persistentes (não têm run próprio); o prazo da sessão raiz cobre a
espera por eles. O modo não aparece em sessões filhas nem em outras sessões.

## Espelho no orquestrador e dashboard

O plugin faz upsert best-effort em `POST http://127.0.0.1:8080/api/persistent/upsert` (debounce de 250 ms;
timeout 1,5 s; se o orquestrador estiver fora, o run continua e o plugin só registra uma linha no log a cada
60 s). O payload leva:

- `run_id`, `session_hash` (sha256 curto, 8 hex — **nunca** o id da sessão), `provider`, `model`, `agent`;
- `state`, `reason`, `duration_s`, `started_ts`, `deadline_ts`, `ended_ts`, `updated_ts` (segundos);
- `steps` (chamadas ao modelo), `attempts` (continuações sintéticas admitidas), `wrapup`;
- `objective`, `notes` (diário), `results` (lista até 30: `attempt` = resposta ao fim de uma tentativa antes da
  continuação, `done` = resumo/evidência do `persistent_done`, `final` = resposta final depois de `done` ou do
  wrap-up) e `last_error`.

`PERSISTENT_SHARE_CONTENT=0` envia só metadados (objetivo vazio, notas e resultados vazios). O conteúdo nunca
vai para `events.jsonl` nem para logs do orquestrador; o dashboard só lê `orq.db`.

No orquestrador:

- tabela `persistent_runs` em `orq.db` (`orq/store.py`, upsert/lista/poda junto com o histórico);
- `orq/persistent_api.py`: `POST /api/persistent/upsert` (só loopback, validações e limites de tamanho) e
  `GET /api/persistent`;
- o snapshot de `/api/live` e do SSE `/api/stream` inclui `persistent` (ativos primeiro, depois mais
  recentes);
- aba **Persistente** (`orq/web/index.html`, `app.js`, `app.css`), separada da aba Ao vivo: estado,
  modelo/agente, hash da sessão, contagem regressiva do prazo, objetivo, passos/continuações, motivo e o
  **último resultado sempre visível**; “ver resultados e diário” abre a lista completa de resultados
  intermediários (mais recentes primeiro) e as notas do diário. O contador local atualiza a cada 1 s; o resto
  chega pelo snapshot a cada 2 s. Tudo é escapado (`esc`).

## Arquivos

| Arquivo | Papel |
|---|---|
| `orquestrator/opencode/plugins/persistent-reasoning/index.js` | plugin (hooks, ferramentas, comando, estado, timers, espelho) |
| `orquestrator/opencode/plugins/persistent-reasoning/persistent.test.js` | testes unitários (`node --test`, ctx falso, timers curtos) |
| `orquestrator/opencode/plugins/persistent-reasoning/package.json` | entrada do plugin (`type: module`, `exports: {"./index.js"}`) |
| `orquestrator/orq/persistent_api.py` | rotas do espelho |
| `orquestrator/orq/store.py` | tabela/métodos `persistent_runs` |
| `orquestrator/orq/api.py` | `persistent` no snapshot de `/api/live` e `/api/stream` |
| `orquestrator/orq/web/{index.html,app.js,app.css}` | seção do dashboard |
| `orquestrator/tests/test_persistent.py` | store + API do espelho (sem GPU/opencode) |
| `orquestrator/tests/test_persistent_e2e.py` | E2E opcional com opencode2 real + provider falso + espelho falso (`PERSISTENT_E2E=1`, sem GPU) |

Para ativar no opencode, a entrada em `plugins` do `~/.config/opencode/opencode.json`:

```json
"/home/user/overcommit/orquestrator/opencode/plugins/persistent-reasoning"
```

(ao lado da entrada do `subagent-serial`). Depois `scripts/sync.sh` atualiza a cópia filtrada do repo.
Como manda o AGENTS, mudança de plugin só vale depois que o opencode recarregar; isso e o restart do
orquestrador (para carregar as rotas novas) pedem OK do usuário.

Variáveis de ambiente lidas pelo plugin:

| Variável | Padrão | Efeito |
|---|---|---|
| `PERSISTENT=0` | ligado | desliga o plugin por completo |
| `PERSISTENT_DEFAULT_DURATION` | `24h` | janela padrão quando o comando não informa duração |
| `PERSISTENT_STATE_DIR` | `~/.local/state/orquestrador/persistent-reasoning` | diretório do `state.json` (0600) |
| `PERSISTENT_LOG` | `~/.local/state/orquestrador/persistent-reasoning.log` | log local (ids só como hash curto) |
| `PERSISTENT_ORQ_URL` | `http://127.0.0.1:8080` | base do espelho; `""`/`0` desliga |
| `PERSISTENT_SHARE_CONTENT=0` | compartilha | manda só metadados para o espelho |
| `PERSISTENT_RETRY_MS` | `15000` | espera antes de nova continuação após falha de execução |
| `PERSISTENT_RESUME_MS` | `3000` | espera antes de retomar run carregado do disco |
| `PERSISTENT_SAVE_MS` | `250` | debounce de gravação do `state.json` |
| `PERSISTENT_MIRROR_MS` | `250` | debounce do upsert no espelho |
| `PERSISTENT_ORQ_TIMEOUT_MS` | `1500` | timeout de cada upsert |

## Testes

```sh
# plugin (rápido, sem opencode/GPU)
cd orquestrator/opencode/plugins/persistent-reasoning && node --test

# espelho no orquestrador (sem GPU)
cd orquestrator && python3 -m pytest -q tests/test_persistent.py tests/test_store.py

# E2E com opencode2 de verdade, provider OpenAI-compatible falso e espelho falso (sem GPU)
cd orquestrator && PERSISTENT_E2E=1 python3 -m pytest -q tests/test_persistent_e2e.py
```

O E2E sobe um `opencode2 serve` isolado (XDG/HOME temporários, porta própria, provider falso) e cobre:
sessão que nunca invocou `/persistent` recebe request idêntico ao de uma execução sem o plugin; fluxo
`/persistent -> persistent_note -> resposta parcial -> continuação sintética -> persistent_done -> resposta
final` com bloco de system estável entre passos e espelho com hash (sem id da sessão); e prazo curto que vence,
faz o wrap-up sem ferramentas e para de chamar o modelo.

## Limites conhecidos

- Não é reasoning nativo: o modelo local não ganha um modo especial do engine, só o contrato (objetivo,
  relógio, diário, continuação, prazo). Modelos pequenos podem ignorar regras ou responder sem texto útil; por
  isso o prazo e o estado `incomplete` continuam sendo o corte duro.
- O resultado intermediário é capturado no fim de cada tentativa (quando o turno termina sem
  `persistent_done` e o plugin continua) e nas notas do diário; texto de passos intermediários com tool calls
  não entra na lista de resultados. Passos e continuações aparecem ao vivo no contador do dashboard.
- Se o plugin for carregado duas vezes na mesma instalação, o hook de idle é idempotente por passo
  (`last_continue_step`) e os eventos são deduplicados por id; ainda assim o desenho espera uma instância por
  localização, como os outros plugins locais.
- Não suporta multiagente no sentido da OpenAI: só a sessão que invocou o comando é persistente.
