# NemoChonk: trava do pool de threads e conversas guardadas em RAM e SSD (25/12/2026)

Engine `maya-nemochonk`, branch `nemochonk-slots` @ `5338d376` (os dois commits sobre `6bcb275d`), binário
`wt/maya-nemochonk-slots/build-prod/maya-nemochonk`, sha256
`5a324ceef67bb0aa6d3f70c8aa7cd290e048df16ade8626a62ef439a863235d6`. A parte de GPU é a `libnc_gpu.a` do build de 23/12;
só `nc_main`, `nc_serve`, `nc_convo` e `nc_threads` foram recompilados. Máquina compartilhada (load average 18-26).

## O problema

- Principal e subagente do opencode alternavam em um slot e cada troca relia o prompt inteiro: todos os pedidos saíam
  com `0 reused` (9.933, 1.748, 15.348 e 22.564 tokens; o de 15.348 levou 85,4 s).
- O engine travou duas vezes: em 111 tokens de decode (por mais de 8 min, até o reinício) e em 22.528 de 22.564 tokens
  de prefill. Na segunda, `perf` deu 100% das amostras em `nc::thread_pool::wait()`, com os trabalhadores no futex.
- Prefill de ~180 tok/s contra ~680 do bench: com ~4 GiB disponíveis, os ~6,5 GB de experts fora do RAM-hot não cabem
  no page cache e são relidos do NVMe (10,2 GB lidos e ~97 mil major faults em 28 s). **Isto continua.**

## Trava do pool

`nc_test_thread_pool`, 14 threads, spin de 50 us, 6 s: o código do `6bcb275d` travou em 3 de 3 rodadas, após 10, 452 e
700 lotes. O corrigido passou em 3 de 3 (1,59 a 1,77 milhão de lotes) e com spin 0, spin 10000 us e 28 threads (0,97 a
1,40 milhão em 5 s). O TSan acusa corridas do mesmo tipo no pool do upstream e no corrigido (leitura dos campos do lote
antes de conferir o ticket).

## Conversas guardadas, direto no engine

4 conversas de 3,7K a 4,1K tokens, temperatura 0, `reasoning_effort` low.

| Medida | Resultado |
|---|---|
| Leitura fria do prompt | 31,4 a 43,3 s (94 a 120 tok/s) |
| Turno seguinte, voltando do SSD (lê 20 tokens) | 1,02 a 1,30 s de prompt |
| Mesmo pedido, voltando do SSD (lê 1 token) | 0,86 a 1,29 s de prompt |
| Tamanho guardado | 110 a 203 MiB por conversa |

Paridade, comparando resposta, raciocínio e logprobs (top 3) dos tokens da resposta:

- mesmo pedido com a conversa ativa e depois de guardada: igual em 8 de 8 pelo SSD e em 8 de 8 pela RAM;
- dois turnos seguidos de uma conversa, em dois engines separados, um com ela sempre ativa e outro com ela indo ao SSD
  antes de cada turno: iguais, diferença máxima de logprob 0,000000.

Ler o prompt inteiro de uma vez pode mudar uma palavra em relação a continuar a conversa (uma das 4 trocou "provide" por
"share"). A conversa que nunca foi guardada também dá "provide": é efeito da divisão do prompt, não do cache.

## Pelo orquestrador (porta 8080), config de produção

Duas conversas de ~2K tokens alternando; as respostas saíram certas. Tempo total do pedido:

| Conversa | 1ª vez | 2ª vez | 3ª vez |
|---|---|---|---|
| principal | 100,3 s (com a carga do modelo) | 1,0 s | 1,0 s |
| subagente | 13,3 s | 1,8 s | 1,6 s |

## O que não foi medido

Conversas longas (dezenas de milhares de tokens), uma sessão real do opencode, o efeito no decode em máquina ociosa e um
build completo do `5338d376`.
