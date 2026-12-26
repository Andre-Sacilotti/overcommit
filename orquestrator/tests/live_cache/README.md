# Suite de testes AO VIVO do cache do Inkling-2-Mini (KV + estado recorrente)

Testa de verdade, contra o engine real, a pilha opencode -> orquestrador (:8080, FIFO, `dup_guard`) -> wrapper
`serve/server.py` (:18111) -> `ik2_main.cu` (anel de 8 snapshots + IK2_PARK de 4 conversas). Cada cenario e uma
regressao com criterio numerico, mensagem clara e docstring (`--describe N`: testa / por que / esperado no engine
corrigido / sintoma no engine atual / criterio).

**ATENCAO:** os cenarios DESLOCAM conversas em cache dos agentes reais (o park guarda 4, o anel 8). O agente que voltar
depois relê o prompt inteiro a frio (5-7 min a 200K). A suite recusa rodar se o engine nao estiver ocioso
(`GET /api/live`: `status.inflight`/`waiting` vazios, modelo carregado e **nenhum pedido concluido nos ultimos 60 s**
em `requests`); `--force` ignora.

## Arquivos

| arquivo | o que e |
|---|---|
| `run_live_cache.py` | CLI (rodar daqui) |
| `lc_lib.py` | cliente HTTP, medidas (orq.db, log, /park, /api/live), parsers, Ctx, tabela |
| `lc_scenarios.py` | os 14 cenarios (docstrings = documentacao) |
| `lc_sim.py` | MODELO offline da politica do motor + pilha HTTP falsa, so para validar a suite |
| `test_lc_lib.py` | 42 testes offline (parsers com arquivos sinteticos, --dry-run, suite contra o modelo) |
| `conftest.py` | `collect_ignore`: `pytest tests` do orquestrador NAO coleta nada desta pasta |

## Como rodar

```bash
cd ~/strata/orquestrator/tests/live_cache
python3 run_live_cache.py --dry-run [--large]   # so imprime o plano e os criterios; nao envia nada
python3 run_live_cache.py --list                # cenarios
python3 run_live_cache.py --describe 4          # docstring completa
python3 run_live_cache.py                       # 1..13 em serie (8 s de arrependimento; --yes pula)
python3 run_live_cache.py --only 4,5 --json /tmp/out.json
python3 run_live_cache.py --only 14 --large     # conversa de >= 100K (minutos de leitura fria)
python3 run_live_cache.py --force               # mesmo com o engine ocupado (desloca conversas alheias)
```

Opcoes: `--only 1,3-5`, `--lines N` (padrao 170 = ~6K tokens; o park exige >= `IK2_PARK_MIN`=4096), `--large`,
`--large-lines` (3000 ~ 105K), `--json ARQ`, `--pressure K` e `--rounds R` (cenario 11), `--dup-gap-ms` (13),
`--dup-force` e `--config` (13), `--equiv-direct` (12: fala direto com :18111), `--stop-on-fail`, `--orq-url/--engine-url/--db/--log/--events`.
Codigo de saida: **0** tudo PASS/SKIP; **1** algum FAIL/ERROR; **2** recusou rodar (engine ocupado, args invalidos).
Duracao tipica sem `--large`: ~10-15 min (cada leitura fria de ~6K leva ~9 s; ha ~40 delas).

A saida mostra cada passo (`prompt`, `cache`, `frio`, `total`, eventos `park:` do pedido), a tabela final
(cenario / checagem / esperado / medido / PASS|FAIL|FAIL GRAVE) e, para cada FAIL, os passos com as linhas
`park:` / `reading the prompt` / `done:` do log do motor e uma linha do `/park` depois de cada pedido.

## Como mede (sem inventar)

- Pedido: `POST :8080/v1/chat/completions`, modelo `Inkling-2-Mini (UD-Q4_K_XL)`, `Authorization: Bearer <apiKey>` (de
  `provider.local.options.apiKey` do opencode.json; nunca impressa), `x-opencode-session-id: ses_lc<run>_sNN_<nome>`
  (`x-opencode-parent-session-id` nos subagentes), `tools` falsa (sem tools nao ha tag de sessao),
  `reasoning_effort: "none"`, `max_tokens` 8 (stream/`/btw` conforme o cenario). Sessoes e textos unicos por execucao.
- Resultado: linha mais recente de `requests` (orq.db, `mode=ro`) com `ts > t0`: `prompt_tokens`, `cache_read_tokens`
  (NULL = 0), `total_s`, `ttft_s`, `status`; "frio" = prompt - cache_read. Cancelados: o prompt vem de `reading the prompt`.
- Motor: `Inkling-2-Mini_UD-Q4_K_XL.log` lido SO a partir do deslocamento anterior ao pedido (o arquivo acumula MBs/dias); linhas
  `park: out|in|gave up|dropped|kept|no room|... written`, `reading the prompt: X of Y`, `done: ... (cancel=...)`.
  `GET :18111/park` (slots, onde esta cada conversa, `disk`, `wr_b`) depois de cada pedido; o `conv` de uma sessao e o
  FNV-1a de `park_tag` (conferido por teste contra o `server.py`).
- Mantem >= 1 s entre pedidos (o `dup_guard` descarta N-1 em < 250 ms), exceto no cenario 13.

## Cenarios e criterios

| # | cenario | criterio |
|---|---|---|
| 1 | continuacao S1 -> S2 | cache(S2) >= 95% do prompt de S1 |
| 2 | re-envio identico (a quente e do park) | cache >= 95% do prompt, nos dois casos |
| 3 | alternancia S,T,S,T,S | cada retorno >= 95%; zero `dropped`; S e T ainda em /park |
| 4 | **cauda apos troca do park (bug conhecido)**: S1,T1,S2,S3(mesma contagem, ultima msg diferente) | cache(S2) >= 95% e **cache(S3) >= 90%** do prompt de S1 (hoje 0) |
| 5 | cauda sem troca (anel; controle do 4) | cache(S3) >= 90% de S1 |
| 6 | pedido stale (N-1 msgs, >= 3K tokens a menos, fluxo tool_call/tool) | `kept the conversation in the model`, zero `dropped`, passo N+2 >= 90% do passo N |
| 7 | `/btw` (stream, sem max_tokens): hot / park / cold | passo real >= 90% do prompt anterior ao /btw (cold: do prompt do /btw); /btw hot/park reusa >= 90% |
| 8 | compactacao (mesma sessao, prompt novo): modelo e park | `dropped the conversation in the model` / `dropped a parked conversation`; sem `written`; passo seguinte >= 95%; /park sem copia da velha |
| 9 | cancelamento no PREFILL (new / ext / other) | retomada >= 90% do prompt anterior; comportamento observado nas notas |
| 10 | cancelamento na GERACAO | proximo pedido (com texto parcial) >= 95% do cancelado; sem ele >= 95% de S1 |
| 11 | subagentes M1,M2,B1,B2 + pressao | voltas >= 90%; sub com `disk=0` e `wr_b=0`; sob pressao M1/M2 mantem cache e o 1o `gave up` e de subagente |
| 12 | equivalencia gulosa a frio vs restaurado | texto(a) == texto(B3) (**FAIL GRAVE** se difere); restauracao realmente exercitada; B4 repete B3 |
| 13 | guarda de duplicata (15-50 ms) | 2o em < 0,5 s com `X-Orq-Dup-Dropped: 1`, 1 linha no orq.db, 1o normal, passo seguinte nao descartado. **SKIP** enquanto `config.yaml` tiver `dup_guard: false` (desligado em 01/12 ~18:5x; `--dup-force` roda assim mesmo e falha por design) |
| 14 | (`--large`) >= 100K: park/disco e compactacao | L2 >= 95%; tempo e caminho (RAM/disco) registrados; conversa morta sem gravacao de ~|L| posicoes |

### Determinismo (cenario 12)
`temperature: 0` funciona por :8080: o Inkling-2-Mini nao tem bloco `sampling:` em `config.yaml` (o `force_sampling` do
orquestrador so impoe o que esta la) e no `server.py` o campo do pedido vence o default 1.0 do json (`temperature<=0` =
guloso, sem top_p). O cenario ainda checa na pratica (B4 repete B3). A tarefa e copiar 3 linhas (comeco/meio/fim do
texto): distribuicao concentrada, robusta a ruido numerico, e um KV corrompido em qualquer trecho muda a saida.
`--equiv-direct` usa :18111 (sem fila, sem orq.db: o cache vem do `usage` da resposta).

## Como foi validada (offline) e o que NAO foi

`python3 -m pytest -q tests/live_cache/test_lc_lib.py` (42 testes, ~40 s; `LC_TMPDIR` escolhe a pasta dos temporarios;
`LC_FORBID_LIVE=1` e imposto: qualquer conexao a :8080/:18111 levanta erro). Cobre parsers (linhas REAIS do log),
banco/log sinteticos, `idle_report`, `/park`, o `--dry-run` de todos os cenarios, a recusa com engine ocupado, o cliente
em HTTP/1.1 chunked + cancelamento, e a suite inteira contra `lc_sim.py` (`--sim ideal|legacy|corrupt`): `ideal` = 13/13
PASS; `legacy` (anel vazio depois da copia de volta) = o cenario 4 FALHA com cache 0 e os controles 1 e 5 passam;
`corrupt` = FAIL GRAVE no 12.

`lc_sim.py` e uma reimplementacao em Python por LEITURA do `.cu` (o motor esta sendo alterado): prova a logica dos
cenarios, **nao** o engine. Nao validado: comportamento do motor real (tempos, `reading the prompt` real, o cancelamento
real do prefill, disco/RAM), o formato exato das linhas do log apos as mudancas em curso, e o `tool_call`/`tool`
renderizado pelo template do Inkling-2 no cenario 6 (se der HTTP 400 o cenario acusa ERROR).

## Limites conhecidos

- O park tem 4 slots: conversas reais ocupam lugar. Antes de cada cenario o resultado depende do que ja esta la
  (as nossas sao as mais recentes, entao saem por ultimo, mas um subagente nosso sai ANTES de uma principal alheia por
  regra: no cenario 11 a perda de cache de subagentes so e checada se havia >= 3 slots livres).
- Disco x RAM nao se forca pela API (`IK2_PARK_GB`/`IK2_PARK_FREE_GB` sao do ambiente do motor): o 14 informa o
  caminho observado.
- "Sub nunca grava em disco" e verificado por `/park` (`disk`, `wr_b` do slot do sub), nao pelo log (a linha
  `to the disk` nao diz de quem e a conversa).
- Bit a bit: prefill em pedacos diferentes nao e identico numericamente; ver a docstring do cenario 12.
