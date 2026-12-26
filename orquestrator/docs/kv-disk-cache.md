# Cache de KV em disco (planner)

> **DESLIGADO em 23/11/2026** (desgaste do NVMe: ~127 GiB/h gravados com agentes ativos). O codigo fica inerte
> enquanto o modelo nao tiver o bloco `kv_disk_cache`. Para religar: restaurar o bloco em `config.yaml`
> (`config.yaml.kvdisk-enabled-20261123`) e reiniciar o orquestrador. A alternativa adotada foi serializar os
> subagentes **em modelos locais** no opencode (plugin `opencode/plugins/subagent-serial`: um por vez; desde
> 12/12/2026 o pai segue trabalhando enquanto eles esperam a vez; subagentes em modelos remotos seguem paralelos).

Código: `orq/kvcache.py`, ligado em `scheduler.py` (`kv_before`, `_kv_flush`). Testes: `tests/test_kvcache.py`.
Config: bloco `kv_disk_cache` do modelo em `config.yaml` (hoje só o `planner`).

## Por que existe

O planner (Inkling-2-Mini) roda com `-np 1`: um slot, uma conversa viva. Com o agente principal e 5 subagentes
intercalados, cada pedido de outra conversa descartava o KV da anterior e refazia o prefill (~150 s a 55K tokens,
~370 tok/s). O cache de prompts em RAM do llama-server (`--cache-ram`, 8 GiB) guarda ~3 conversas de ~3 GB (45 KB
por token); em rodizio de 6 o LRU nunca acerta. Medido em 23/11 (178 pedidos >= 8K): 53% de acerto geral, ~15% nos
ultimos, 149 min de prefill.

## Como funciona

O llama-server grava o slot (KV + checkpoints de contexto, necessarios porque o Inkling tem camadas SWA) com
`POST /slots/0?action=save|restore`, com `--slot-save-path` (injetado pelo agendador). Antes de cada pedido ao modelo
(`max_inflight: 1`, entao ja chegam um a um) o orquestrador:

1. tokeniza o prompt com `/apply-template` + `/tokenize` do proprio servidor (midia: nao rastreia);
2. acha o arquivo em disco com maior prefixo comum e, se o ganho de tokens compensa a leitura, **restaura**; antes,
   **grava** o slot atual se ele tem conteudo que nenhum arquivo cobre e que o pedido vai perder;
3. senao, se o pedido vai truncar o slot atual, grava-o antes.

Gravacao e preguicosa: continuar a mesma conversa nao toca o disco. Ao descarregar o backend (troca de modelo,
`/admin/stop`, shutdown) o slot atual e gravado (`_kv_flush`). Os arquivos sao autodescritivos (tokens no cabecalho),
entao o indice se reconstroi lendo cabecalhos, inclusive depois de reiniciar o orquestrador ou trocar de modelo.

- Arquivos: `<dir>/<chave>-<seq>-<core>.slot`. `core` = tokens do prompt (sem a resposta gerada). Um arquivo novo
  apaga os que ele cobre (turno anterior da mesma conversa, com folga `slack_tokens` por causa do fim do prompt que o
  template re-renderiza).
- Chave: hash de `-m/--mmproj/-ctk/-ctv/-c/-ub/-b/-np/-fa/--swa-full` + mtime do binario e dos GGUFs. Mudou algo:
  os arquivos da chave antiga sao apagados no proximo start.
- Orcamento: `max_gib` (LRU), `ttl_h`. Gravacao via `.tmp` + rename: o indice so ve arquivo completo.
- Nada pode falhar o pedido: erro vira evento `kv_cache_error` e o pedido segue sem cache. Um arquivo ilegivel
  fica como `ultimo-ilegivel.bad` (so 1) para diagnostico.
- `--cache-ram 0` no planner: o disco substitui o cache em RAM, e o orquestrador precisa ser o unico dono do conteudo
  do slot (libera ~8 GB de RAM; arquivos recem-gravados ficam no cache de paginas do kernel).

## Observar

- `GET /status` -> `kv_cache.planner`: files, gib, saves, restores, restored_tokens, errors, io_gib_s, cur_tokens.
- `events.jsonl`: `kv_cache_ready|save|restore|drop|error`. No `kv_cache_save`, `match` e a fracao do prompt que a
  tokenizacao do orquestrador reproduz do que o servidor gravou; deve ser ~1.0 (se cair, o `add_special` do
  `/tokenize` esta errado para o modelo e o cache nao acha nada).
- Prefill por pedido: `timings.prompt_n` (processado) vs `cache_n` no banco `requests`.

## Limites

- So texto: pedidos com imagem/audio nao sao rastreados e o llama-server nao grava slot com midia.
- Exige `max_inflight: 1` e `-np 1` (validado no `load_config`).
- Gravar custa ~size/io (medido 1,7 GiB/s em CPU/NVMe com modelo pequeno); o custo e decidido por
  `prefill_tps` e pela vazao medida (EMA).
- O numero magico do arquivo de slot e `ggsq` minusculo (`0x67677371`); nao usar `GGSQ`.
