# Parametros de runtime dos modelos no dashboard

A aba **Parametros** em http://127.0.0.1:8080/dashboard?tab=params edita, por
modelo, os flags de runtime que vivem no `cmd` do `config.yaml` **e** o contexto
do `coder`/Strata, que vive no profile do engine.

| campo | onde vive | editavel | validacao |
|---|---|---|---|
| split | `-ts` no cmd | sim, se o modelo usa | numeros >= 0 separados por virgula, soma > 0, ate 8 partes |
| KV cache K | `-ctk` no cmd | sim, se o modelo usa | `q4_0`, `q5_0`, `q8_0` ou `f16` |
| KV cache V | `-ctv` no cmd | sim, se o modelo usa | `q4_0`, `q5_0`, `q8_0` ou `f16` |
| contexto llama | `-c` no cmd | sim, se o modelo usa | inteiro entre 1024 e 1048576 |
| contexto coder | `--max-context` em `profiles/coder.json` | sim | inteiro entre 1024 e 262144 |
| camadas na GPU | `-ngl` no cmd | nao (leitura) | — |
| flash attention | `-fa` no cmd | nao (leitura) | — |
| slots paralelos | `-np` no cmd | nao (leitura) | — |
| micro-batch | `-ub` no cmd | nao (leitura) | — |

Modelos que nao declaram um flag no `cmd`/profile aparecem como **nao usa**.
`planner` e `coder3d` nao usam `-ts`; o `coder` so expoe `ctx` (os outros
campos continuam `nao usa`).

## Coder/Strata: qual contexto manda

Levantado em 2026-11-19 **sem carregar o coder** (`strata serve --help`,
`strata serve --plan`, `strata models inspect coder-iq1_m`, leitura dos JSONs):

| lugar | valor | papel |
|---|---|---|
| `profiles/coder.json` -> `args` -> `--max-context` | **131072** | **contexto efetivo do engine** (KV/estado); e o campo que o dashboard edita |
| `config.yaml` -> `coder.cmd` -> `c 230000` | removido em 2026-11-19 16:04 | **nao era efetivo**: `strata serve 0.2.6` recusa `c N` com `unrecognized arguments`; o `--plan` falha antes de carregar |
| `omp/models-local.yml` -> `coder.contextWindow` | 102400 | dica do **cliente** omp; nao altera o engine. Se for menor, o omp corta prompts antes do engine |
| Open WebUI `coder-vision` -> `max_tokens` | 65536 | teto de **saida** do cliente, nao contexto; nao limita o KV do Strata |

Precedencia pratica: **profile (`--max-context`) > anuncio do omp > max_tokens
do Open WebUI**. O `c N` nao entra na precedencia porque o CLI atual rejeita.
Se um dia o cmd voltar a ter `c N`, o dashboard mostra um aviso na linha do
coder e continua editando o profile; o texto do `config.yaml` nao e alterado
por causa disso.

Faixa validada: **1024..262144**. O teto vem de
`strata models inspect coder-iq1_m` (`context_tokens: 262144`, o contexto
nativo do modelo), nao de um numero inventado. O valor em uso/baseline e
**131072** (recomendado para 2x RTX 3060 12 GB). O profile usa
`--kv-resident 32768`: acima disso o K/V e transmitido da RAM, entao aumentar o
contexto consome mais RAM, nao so VRAM. Validar a faixa nao garante que a
configuracao cabe; o proximo load e a prova real.

O `omp` continua anunciando 102400 e o Open WebUI continua com
`max_tokens=65536`; nada neles e editado por esta aba. Se quiser que o cliente
omp use todo o contexto novo, ajuste `contextWindow` manualmente em
`omp/models-local.yml` (campo de cliente, sem relacao com o scheduler).

## Como usar

1. Abra **Parametros** no dashboard.
2. Edite `-ts`, `-ctk`, `-ctv` e/ou `-c` dos modelos llama.
3. No `coder`, edite `ctx`, use **−**/**+** (passo 8192; Shift = 32768) e veja
   a linha `fonte: profile ... · gravado ... · baseline ...`.
4. **Aplicar** grava o `config.yaml` e/ou o `profiles/coder.json` (cada um com
   backup) e atualiza a definicao em memoria do agendador. Nada e recarregado.
5. **Resetar para o baseline de hoje** restaura **somente** esses campos para o
   snapshot imutavel. O resto do `config.yaml` e do profile nao muda.

Se o modelo editado estiver no ar, a resposta e a UI avisam: os valores novos
valem no **proximo carregamento daquele modelo**. O processo atual continua com
os valores antigos; requests em voo e a fila nao sao interrompidos. O chip
`pendente · vale no proximo load` aparece quando `pending_fields` contem `ctx`
(ou outro campo). Para forcar o uso imediato, descarregue/carregue o modelo
conscientemente; o editor nunca faz isso sozinho por causa do custo/risco de
VRAM.

## Baseline

Arquivo: `data/model_params_baseline.json` (0444, snapshot imutavel).

Ele guarda:

- `created_at`, `source`, `source_sha256`;
- `git_commit` (null: este projeto nao e um repositorio git);
- `config_backup`: o `config.yaml.bak-modelparams-baseline-*` criado junto;
- `models`: por modelo, apenas os campos editaveis suportados;
- `profiles`: para o coder, `path`, `flag`, `ctx`, `sha256` e `mtime_ns` do
  `profiles/coder.json` no momento do snapshot;
- `amended_at`/`amendment`: quando o baseline foi complementado sem reescrever
  os valores dos outros modelos.

Valores do baseline criado em **2026-11-19** (o coder foi incluido depois, com
o ctx lido do profile; os demais ficaram intactos):

| modelo | `-ts` | `-ctk` | `-ctv` | ctx |
|---|---|---|---|---|
| orchestrator | 9.5,12.5 | q8_0 | q8_0 | 65536 (`-c`) |
| coder | nao usa | nao usa | nao usa | **131072** (`--max-context` no profile) |
| researcher | 10,12 | q4_0 | q4_0 | 80000 (`-c`) |
| planner | nao usa | q4_0 | q4_0 | 102400 (`-c`) |
| coder3d | nao usa | q8_0 | q8_0 | 102400 (`-c`) |
| writer | 9.5,12.5 | q4_0 | q4_0 | 65536 (`-c`) |

O baseline **nao e reescrito** pelo Apply nem pelo Reset. Para criar outro
snapshot deliberadamente (por exemplo, depois de validar uma configuracao nova):

```bash
cd /home/user/strata/orquestrator
python3 -m orq.model_params snapshot --config config.yaml
# ja existe: use --force apenas se quiser substituir o snapshot
python3 -m orq.model_params show --config config.yaml
```

Criar um snapshot tambem copia o config para
`config.yaml.bak-modelparams-baseline-<timestamp>` e registra hash/mtime do
profile do coder. O `Resetar` usa os valores do JSON; se o modelo deixou de
suportar um campo (config/profile mudou), ele e ignorado e reportado em
`skipped`.

## O que aplica quando

| momento | efeito |
|---|---|
| Apply/Reset | valida, faz backup, grava `config.yaml` (patch textual) e/ou `profiles/coder.json` (JSON atomico) e troca a definicao em memoria do agendador |
| modelo fora do ar | o proximo load ja usa os valores novos |
| modelo no ar / carregando | o processo atual **nao** muda; o proximo load usa os valores novos |
| request em voo | nao e tocado; a troca de definicao nao para nem reinicia backend |
| restart do `orquestrator.service` | o agendador le o `config.yaml` e o profile ja gravados |

O valor de `running` mostrado pela API/UI e o snapshot com que o backend atual
subiu; `pending_fields` lista o que so valera no proximo load. No coder, o
`ctx` em memoria vem de `param_overrides.ctx` (gravado pelo Apply), sem
inventar um `-c` no cmd.

## API local

Tudo em loopback. GET e leitura; POST/PUT checam `Host`/`Origin` via
`local_post_ok` e recusam origem externa com 403.

```bash
# estado desejado + baseline + suporte por modelo
curl -s http://127.0.0.1:8080/api/model-params | python3 -m json.tool

# aplicar em modelos llama (PUT ou POST)
curl -s -X PUT http://127.0.0.1:8080/api/model-params \
  -H 'Content-Type: application/json' \
  -d '{"models":{"writer":{"split":"9.5,12.5","ctk":"q4_0","ctv":"q4_0","ctx":65536}}}'

# aplicar o ctx do coder/Strata (grava --max-context no profile)
curl -s -X PUT http://127.0.0.1:8080/api/model-params \
  -H 'Content-Type: application/json' \
  -d '{"models":{"coder":{"ctx":139264}}}'

# reset de todos os modelos editaveis (inclui o ctx do coder)
curl -s -X POST http://127.0.0.1:8080/api/model-params/reset \
  -H 'Content-Type: application/json' -d '{}'

# reset so do coder
curl -s -X POST http://127.0.0.1:8080/api/model-params/reset \
  -H 'Content-Type: application/json' -d '{"model":"coder"}'
```

Respostas de erro usam `{"error": {"message": "...", "type": "model_params_error"}}`
com 400 (validacao), 403 (origem) ou 500 (falha de escrita). A resposta de
Apply/Reset inclui `config_changed` e `profile_changed` (com `ctx`, `profile` e
`backup`) para a UI mostrar o que foi gravado.

## Seguranca da gravacao

- `config.yaml`: patch **textual**; so as linhas dos valores dos flags mudam;
  comentarios, ordem, policy, consultores e os demais flags ficam intactos.
- Profile: troca **textual** apenas do token de `--max-context`; layout
  (listas inline, indentacao) e ordem das chaves ficam intactos. Se o formato
  for exotico, cai para um round-trip JSON indentado. Se o profile nao tiver o
  arg, a operacao e recusada (nada de inserir flag no escuro).
- Antes de gravar, o YAML/JSON editado e reparseado e comparado com o original
  (mascarando apenas o valor pedido). Se qualquer outra parte mudaria, a
  operacao e abortada.
- Backups antes de toda gravacao:
  `config.yaml.bak-modelparams-<YYYYmmdd-HHMMSS>[-n]` e
  `profiles/coder.json.bak-modelparams-<YYYYmmdd-HHMMSS>[-n]`.
- A escrita e atomica (`os.replace` + fsync) e preserva o modo do arquivo.
- Se a gravacao do segundo arquivo falhar, os arquivos ja gravados voltam do
  backup (rollback da transacao).
- Uma falha de validacao nao cria backup nem toca em nada.

## Limitacoes

- O editor **nao recarrega** modelo. Alterar `-ts`/`-c`/KV/ctx de um modelo no
  ar nao muda o que ele esta rodando; a UI mostra `pendente`/`proximo load`.
- Validar faixa nao garante que a configuracao cabe na RAM/VRAM. O coder usa
  `--kv-resident 32768`; acima disso o K/V extra vem da RAM.
- O `omp`/Open WebUI anunciam limites de cliente (102400 e 65536,
  respectivamente). Eles nao sao o contexto do engine e nao sao editados por
  esta aba.
- Se o `config.yaml` for editado manualmente depois que o servico subiu, a
  memoria do agendador fica com a definicao antiga. O editor preflight recusa
  aplicar um flag que nao existe na memoria; nesse caso reinicie o servico
  (sem modelo em voo) para recarregar o YAML.
- Se o cmd do coder voltar a ter `c N`, o proximo load tende a falhar com
  `unrecognized arguments`; o aviso aparece no dashboard. O campo editavel
  continua sendo `--max-context` no profile.

## Ativacao pendente (2026-11-19 16:20)

O `orquestrator.service`/processo em 8080 ainda roda o codigo anterior a esta
mudanca (iniciado 15:24). A aba nova e os campos `ctx_source`/`limits` do coder
so aparecem depois de **reiniciar o servico**, o que **nao foi feito** porque
PersonaPlex/voice e trabalhos F/G estavam em andamento. O `profiles/coder.json`
e o baseline ja foram atualizados (131072), e o `config.yaml` foi conferido:
o `c 230000` invalido ja nao esta presente.

Validacao depois do restart, sem carregar o coder:

```bash
curl -s http://127.0.0.1:8080/api/model-params | python3 - <<'PY'
import json,sys
v=json.load(sys.stdin)
c=v["models"]["coder"]
print(c["supports"], c["values"]["ctx"], c["ctx_source"], c["limits"])
print(v["baseline"]["models"]["coder"], v["baseline"]["profiles"].get("coder"))
PY
# esperado: ctx True 131072 kind=profile --max-context; baseline 131072 e sha/mtime
```

Para testar o caminho de escrita sem trocar o valor efetivo, use o dashboard:
`-` e Aplicar em 131072, confira o backup em
`profiles/coder.json.bak-modelparams-*`, depois `Resetar` e confirme 131072 de
novo. O coder so usa o valor no proximo load.

## Rollback desta mudanca

Backups feitos antes de editar (tag `ctxcoder-20261119-160437`):
`orq/model_params.py.bak-ctxcoder-*`, `orq/model_params_api.py.bak-ctxcoder-*`,
`scheduler.py.bak-ctxcoder-*`, `orq/web/{app.js,index.html,app.css}.bak-ctxcoder-*`,
`tests/test_model_params.py.bak-ctxcoder-*`,
`tests/test_scheduler.py.bak-ctxcoder-*`,
`docs/dashboard-model-params.md.bak-ctxcoder-*`,
`docs/continuacao.md.bak-ctxcoder-*`,
`data/model_params_baseline.json.bak-ctxcoder-*`,
`profiles/coder.json.bak-ctxcoder-*` e `config.yaml.bak-ctxcoder-*`.

Para voltar o profile ao valor anterior sem o dashboard:

```bash
cd /home/user/strata/orquestrator
cp -a profiles/coder.json.bak-ctxcoder-20261119-160437 profiles/coder.json
# baseline: cp -a data/model_params_baseline.json.bak-ctxcoder-20261119-160437 data/model_params_baseline.json
# codigo: copie os arquivos .bak-ctxcoder-* de volta e reinicie o servico num momento seguro
```

## Testes

- `python3 -m pytest -q tests/` -> **140 passed** (138 s, sem GPU real; backends
  falsos). Inclui 52 unitarios em `tests/test_model_params.py` e
  `test_model_params_api_coder_profile_ctx` em `tests/test_scheduler.py`.
- `node --check orq/web/app.js` -> ok.
- Smoke do dashboard: HTML/JS/CSS 200 e a tabela de parametros presente; o
  servico em 8080 continua com a API antiga ate o restart.
