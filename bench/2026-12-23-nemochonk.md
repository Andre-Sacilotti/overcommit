# NemoChonk-Nano-95B-A7B-Preview (Maya-S-IQ2_M): engine maya-nemochonk TP híbrido (23/12/2026)

Modelo `peasantsmith/NemoChonk-Nano-95B-A7B-Preview-Maya-GGUF`, revisão `111ec930` (GGUF Maya-S IQ2_M de 38,6 GB),
mmproj BF16 de 3,3 GB (revisão `f8440a01`, mesmo sha256 em `111ec930`), tokenizer extraído para
`models/maya-nemochonk/tokenizer`. Engine `maya-nemochonk-tp` (branch `nemochonk-tp` @ `6bcb275d`, worktree
`wt/maya-nemochonk-tp`), 2× RTX 3060 com o teto de 1500 MHz, desktop/opencode abertos. O binário de produção é
`build-prod/maya-nemochonk`, sha256 `b5d7ca497d083ba684e850b3132f88166aa11f5e75963a0886961336712557ae`.

Configuração: `--max-context 400000 --kv q8 --kv-streaming auto --parallel 1 --cpu-threads 14 --drafting lookup`,
`MAYA_NC_TP=1 MAYA_NC_TP_HYBRID=1`, `MAYA_NC_CPU_FLOW=0`, `MAYA_NC_IQ_CPU_TIER=avx2`, `MAYA_NC_CPU_SPIN_US=10000`,
`MAYA_NC_HYB_RAM_HOT_MB=11000`, `MAYA_NC_HYB_AR_OVERLAP=1`, `MAYA_NC_HYB_AR_3STAGE=0`,
`MAYA_NC_HYB_MAPPED_ROUTED=1`, `MAYA_NC_PERIODIC_DRAFT=2`, `MAYA_NC_PROFILE_READONLY=1`, perfil de experts
`data/nemochonk-smallT-profile.txt`, saída roteada mapeada. A partida típica mostra `hybrid experts: 6160 VRAM, 8176
CPU (14T/1N AVX2+FMA)`, `HYBRAMHOT experts=5214 bytes=11532632064` (RAM-hot de 11 GiB) e `kv: q8/stream 32768`.

## ABBA: lane CPU otimizada contra o binário anterior

Duas rodadas de cada binário, em processos separados (old, new, new, old), entre 00:37 e 00:40. Cada processo faz um
pedido de aquecimento de 16 tokens greedy e depois duas gerações candidatas de 64 tokens com o mesmo prompt em inglês
de 1024 tokens (`temperature=0 cold=1 seed=123 spec=8 spec_n_min=7 suffix_draft=2 lookup_trust=1 logit_bias=2:-inf`).
O "new" desta tabela é o binário com a lane CPU otimizada **antes** da remoção dos botões temporários de debug; o
binário congelado depois da limpeza foi conferido à parte (seção seguinte). Paridade greedy exata com a referência
`/tmp/opencode/nc-mapped1-out.json` em todas as gerações candidatas (8 no total, 4 por binário); draft lookup 27/32
aceitos, 14 rodadas.

| rodada | binário | pronto (s) | 1º candidato a frio (ms / tok/s) | regime (ms / tok/s) |
|---|---|---:|---|---|
| old1 | anterior | 62,28 | 900,9 / 71,04 | 723,5 / 88,46 |
| new1 | lane CPU nova | 57,13 | 918,0 / 69,72 | 688,4 / 92,97 |
| new2 | lane CPU nova | 62,14 | 925,5 / 69,15 | 690,0 / 92,75 |
| old2 | anterior | 58,75 | 983,3 / 65,09 | 720,3 / 88,85 |

Médias/faixas de regime: **new 688–690 ms / 92,8–93,0 tok/s** contra **old 720–723 ms / 88,5–88,9 tok/s**; o
primeiro candidato a frio do novo ficou em 918–925 ms (69,2–69,7 tok/s). Prompt de 1024 tokens: 1,50–1,51 s
(678–684 tok/s) no regime do new contra 1,78–1,87 s (548–575 tok/s) no old; o primeiro prompt (cache frio) levou
5,1–5,5 s (~185–202 tok/s). Diffs brutos (incluindo a sequência de tokens de cada rodada):
`bench/2026-12-23-nemochonk.json`.

## Verificação do binário congelado (pós-limpeza)

O binário de produção (com `--mmproj`, config `maya-nemochonk-maya-s.json`) foi rodado sob o wrapper de teto de
1500 MHz com a máquina compartilhada (load average ~10,4; Firefox e opencode abertos):

- partida com visão: `ready in 58.61 s`; mmproj: 30 camadas ViT, 3,11 GiB, sob demanda na GPU 0, 0 MiB residente;
- 3 gerações candidatas de 64 tokens, paridade greedy exata `True` em todas, prompt de 1K em 1,71–1,77 s
  (~579–598 tok/s);
- primeiro candidato a frio: 1005,3 ms / 63,66 tok/s; regime: **765,2–767,7 ms / 83,37–83,64 tok/s**;
- no mesmo momento, o binário salvo antes da limpeza deu 792,9 ms / 80,72 tok/s (paridade `True`) e o binário final
  sem mmproj deu 760,0 ms / 84,21 tok/s (paridade `True`), confirmando que a limpeza não piorou o caminho quente.

A diferença entre os ~688–690 ms do ABBA e os ~765–768 ms desta verificação é a carga da máquina no momento
(load average 10,4 contra a carga do ABBA), não o binário: no teste pareado sob a mesma carga o final foi mais rápido
que o pré-limpeza.

## Ponta a ponta pelo orquestrador (produção)

Com o serviço reiniciado com o `config.yaml` novo e o orquestrador ocioso, o modelo foi carregado pelo `/admin/load`
e respondeu por texto e por imagem (mesma policy de produção: `reasoning_effort` padrão high, aqui pedido com `low`):

- partida: `ready in 61.95 s` no engine e `start_s=64,8 s` no orquestrador; log `vision ... on-demand GPU 0, 0 MiB
  resident`, `thinking level when a request names none: high`, `images on` e sampling `temperature=1.0, top_p=1.0,
  min_p=0.005`;
- VRAM logo depois de pronta: 10.949 MiB na GPU0 e 10.475 MiB na GPU1 (10,7 / 10,2 GiB; a GPU0 inclui o desktop);
  `MemAvailable` 12 GiB com o desktop e o opencode abertos;
- texto (`temperature=0`, `reasoning_effort=low`, `max_tokens=256`): resposta `42`, 20 tokens em 4,22 s (60 chars de
  raciocínio, `finish_reason=stop`);
- visão (PNG 512×512 com quadrantes vermelho/verde/azul/amarelo, `reasoning_effort=low`, `max_tokens=512`): resposta
  `Top-left: red; top-right: green; bottom-left: blue; bottom-right: yellow.` em 11,07 s, 51 tokens, 425 tokens de
  prompt (13 reused); o encoder da torre gastou 6,27 s (532×532, 361 linhas de 3072);
- o orquestrador aplicou `orq-gpu-clock lock 1500` no `ready` (log `ClkMin 210, gpuClkMax 1500`) e `reset` no stop;
  depois de `POST /admin/stop` o modelo parou em 3,1 s e o status ficou `state: stopped`, `current: null`,
  `inflight: {}`, `waiting: []`, `gpu_lease: null`, `gpu_clock: {cap_mhz: 1500, holders: [], applied: false}`, com
  as GPUs em 456 MiB e 1 MiB.

## O que não foi medido

Contexto longo (acima do prompt de 1K), decode em temperatura 1, qualidade/KL contra outra implementação, um
benchmark de visão com várias imagens e o drafter DFlash2 treinado (ainda depende de OK e máquina ociosa). A paridade
greedy cobre os 64 tokens do prompt de referência.
