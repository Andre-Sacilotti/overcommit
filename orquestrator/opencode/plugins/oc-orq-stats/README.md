# oc-orq-stats

Bloco "Orquestrador" na sidebar da TUI do opencode 2.3.0: modelo carregado, **cache hit rate** e **tok/s**.
Só leitura: faz `GET` no orquestrador e desenha; o único clique é no título, para recolher/expandir.

Quadro real capturado da TUI (37 colunas, orquestrador ao vivo):

```
▼ Orquestrador               ● em uso
coder-img                últ. 118 ped
cache   ████████████████▎░░       85%
último  ███████████████████      100%
decode  ▆▂█▂▆▅▄▂▄▂▂▂▂▃▂▂▁▂▁  42,9 t/s
prefill ▁▃▂█▂▂▂▂▄▄▆▆▄█▁▂▁▂▁   107 t/s
```

Recolhido (uma linha de resumo no lugar do corpo):

```
▶ Orquestrador               ● ocioso
coder-img 86% 46,1 t/s
```

| linha | o que é |
|---|---|
| título | estado do orquestrador: `● ocioso 14s`, `● em uso` (`×N` com vários pedidos), `◐ carregando`, `◑ descarregando`, `○ descarregado`, `⊘ offline`; `fila N` quando há pedidos esperando |
| modelo | o modelo carregado agora (se não há, o do último pedido, com `(último)`) e quantos pedidos entraram na conta |
| `cache` | cache hit rate dos pedidos recentes desse modelo: tokens lidos do cache ÷ tokens de prompt (a mesma conta do dashboard) |
| `último` | cache hit do último pedido |
| `decode` | tok/s de geração; o gráfico são os últimos pedidos (mais novo à direita) e o número é o do último |
| `prefill` | tok/s de leitura do prompt, igual ao `decode` |

Cores do cache: verde a partir de 80%, âmbar a partir de 50%, vermelho abaixo disso.

## Instalar

Edite `~/.config/opencode/cli.json` e acrescente **uma entrada** ao array `plugins` (o resto do arquivo não muda):

```json
"plugins": [
  "-opencode.sidebar.context",
  { "package": "/home/user/strata/orquestrator/opencode/plugins/oc-orq-stats", "options": { "interval": 4 } }
]
```

Reabra a TUI. Detalhes (herdados do `oc-hub-stats`, mesma API de plugin do opencode 2.3.0):

- O formato `{package, options}` **só entrega as opções ao plugin no `cli.json`**. No `opencode.json > plugins` o
  caminho é aceito mas as `options` são descartadas; nesse caso use as variáveis de ambiente.
- Não copie a pasta para `~/.config/opencode/plugins/`: o opencode carrega tudo que está lá sozinho e o bloco
  apareceria duas vezes.
- O bloco entra no fim da sidebar (`append: "sidebar.content"`). Para o topo, troque `append` por `prepend` no final de `tui.tsx`.
- Com `session.sidebar: "auto"` a sidebar só aparece com o terminal largo (~130 colunas ou mais). O bloco é desenhado
  para ~37 colunas e encolhe até 22.

## Opções

| opção (`options`) | variável de ambiente | padrão | |
|---|---|---|---|
| `url` | `ORQ_URL` | `http://127.0.0.1:8080` | base do orquestrador; a opção ganha da variável |
| `interval` | `ORQ_STATS_INTERVAL` | `4` | segundos entre ciclos (2 a 60) |
| `details` | `ORQ_STATS_DETAILS` | `false` | `true` acrescenta `dist` (histograma do decode), tokens (entrada/cache/saída) e `ttft · N falhas` |
| `summary` | `ORQ_STATS_SUMMARY` | `false` | `true` usa os totais da janela do servidor (`/api/summary`) em vez dos pedidos recentes |
| `window` | `ORQ_STATS_WINDOW` | `1h` | janela do resumo (`15m`, `1h`, `24h`, `7d`, `all`); só com `summary: true` |
| `offline` | `ORQ_STATS_OFFLINE` | `"show"` | `"hide"` esconde o bloco todo enquanto o orquestrador não responde |
| `requests` | | `150` | quantos pedidos recentes ler (todos os modelos; 20 a 500) |
| `points` | | `24` | máximo de pontos nos gráficos |
| `timeout` | | `1500` | ms por requisição (300 a 10000) |

## Como funciona

- **Polling barato.** Só enquanto algum bloco está montado (um único poller, mesmo com várias sessões abertas),
  um ciclo por vez (o próximo só é agendado quando o anterior termina), timeout por requisição. A cada ciclo:
  `GET /status` e `GET /api/requests?limit=150` (~30 KB, uns 10 ms). Nunca há POST/PUT/DELETE.
- **Orquestrador fora do ar.** O bloco mostra `⊘ offline` e o intervalo dobra (8, 16 s, teto 20 s); volta sozinho.
- **`/api/summary` desligado por padrão.** Ele calcula energia e custos no servidor e leva ~2 s a frio, acima do
  timeout padrão; para uma sidebar sempre aberta isso é carga à toa. Com `summary: true` ele é pedido a cada 15 s
  (o servidor guarda em cache por 15 s), com timeout próprio de 8 s.
- **Conta do cache.** `soma(cache_read_tokens) ÷ soma(prompt_tokens)` dos pedidos do modelo; pedidos com erro ou
  cancelados (sem tokens) não entram. É a mesma fórmula de `orq/store.py` (`cache_hit_rate`).
- **Carga em andamento.** Em `starting`/`stopping` aparece uma barra com o tempo decorrido contra o tempo típico de
  carga do modelo (último `ready_after_s` de `recent_swaps`), lida de `/api/timeline`.
- **Cores**: só tokens do tema do opencode, lidos a cada pintura (acompanha tema claro/escuro); os hexadecimais em
  `tui.tsx` são só fallback.
- **Recolhido**: clique no título (`▼`/`▶`). O opencode guarda o estado (`context.storage`).

## Limitações

- O número de `decode`/`prefill` é o do **último pedido concluído**, não uma taxa ao vivo: durante uma geração longa
  ele só muda quando ela termina (o `orq` só grava a linha do pedido no fim).
- Mostra o orquestrador inteiro, não só a sessão: pedidos de outros clientes (omp, chats, títulos) entram na conta.
  Só pedidos do modelo carregado contam para `cache`/`decode`.
- Se os últimos 150 pedidos forem todos de outro modelo, o bloco diz "sem pedidos recentes deste modelo"
  (aumente `requests` ou use `summary: true`).
- Verificado só no opencode 2.3.0 (a API de plugins de TUI do v2 não é documentada; o `tui.tsx` segue o
  `oc-hub-stats`).

## Testes

```bash
cd /home/user/strata/orquestrator/opencode/plugins/oc-orq-stats
node --test test/core.test.mjs     # 16 testes: opções, visão, larguras, poller (fetch e timers falsos)
```

As fixtures em `test/fixtures/` foram capturadas do orquestrador real (`/status`, `/api/requests?limit=60`,
`/api/summary?window=1h`). A TUI foi verificada num sandbox (HOME e XDG próprios, `opencode --standalone` e um
backend OpenAI falso para criar a sessão) com tmux a 150 colunas: bloco, clique para recolher, cores do tema,
`⊘ offline` e `offline: "hide"`.
