# Qwen4-35B-A3B-Cyber · Q4_K_M · Strata trunk40/pack

Artefatos do orquestrator para o tier Q4_K_M do Cyber, com o perfil de 1 slot / 262K
do Q4_K_XL de produção:

| arquivo | tamanho | sha256 |
|---|---:|---|
| `qwen4-35b-a3b-cyber-q4-k-m-trunk40.gguf` | 21.371.559.776 B | `719ff302379b74270348af16ea90fa908509757d66b516022f2bd66fbb6d2367` |
| `pack-cyber-q4-k-m/dense.bin` | 776.098.304 B | (pack de 901 tensores, 253 servidos nativamente) |
| PLE | reaproveitado | shard 2 oficial IQ4_NL (`419b9385...`), amostras idênticas |

## Origem

- Repositório: `sergiogmn/Qwen4-35B-A3B-Cyber-GGUF`
- Revisão: `a9f200d7d361c32648c305201b919bf5f826dd95` (2026-12-11)
- Tier: `Qwen4-35B-A3B-Cyber-Q4_K_M.gguf`, 32.891.809.632 B,
  SHA-256 `ec9f7bb8f191c4e89771199f17a8f32d0472d8fcd2707f4c9daffeab073e6d4a`
  (baixado, convertido e apagado; hashes em `SHA256SUMS`)
- Edição Cyber: 84 tensores em L8–L35 (escritores densos + `down_proj` dos experts);
  o resto é o Qwen4 base. Experts Q4_K (type 12), densos Q8_0/BF16, PLE IQ4_NL.
- Sem `blk.40` (MTP): roda com `--spec 2` lookup, como o Q4_K_XL de produção.

## Pipeline (worktree `wt/strata-qwen4-perf`, branch `qwen4-perf` @ `746b049e6`)

```sh
python3 terminal/tools/qwen4_split_gguf.py \
    --gguf Qwen4-35B-A3B-Cyber-Q4_K_M.gguf \
    --out  qwen4-35b-a3b-cyber-q4-k-m-trunk40.gguf

python3 terminal/tools/iq_pack.py \
    --gguf qwen4-35b-a3b-cyber-q4-k-m-trunk40.gguf \
    --out pack-cyber-q4-k-m --compat-bf16
```

Verificações:

- PLE do Q4_K_M: amostras de 1 MiB no início/meio/fim byte-idênticas ao shard 2
  oficial IQ4_NL → o `--ple-gguf` aponta para o arquivo de 11,5 GB já existente.
- `native_experts.txt`: 40 camadas, todas `12/12` (Q4_K gate/up/down); total 18,1 GB.
- Trunk: 1.021 tensores, 320 splits, `block_count` 40 (fonte já sem MTP).
- **Chat template**: o GGUF do Cyber usa uma variante que lê a variável `effort`
  (prefill de `<think>`), que o frontend do Strata não fornece. O pack final usa o
  `chat_template.jinja` do pack Q4 oficial (tokenizer/vocab idênticos), que é o
  testado com esse server.

Config do engine (produção): `wt/strata-qwen4-perf/qwen4-cyber-q4-262k-int8-1s-perf.json`
(`build-prod`, 1 slot, 262K, `--kv int8 --kv-resident 32768`, MTP `rt-slim`, split auto,
env perf do Q2). O perfil antigo ficou em `wt/strata-qwen4/qwen4-cyber-q4-262k-int8-1s.json`
(sem MTP, KV inteiro na VRAM, build-q4lite; 60,2 tok/s de baseline).

## Medições (11/12, 1500 MHz)

- perfil Q4 antigo (build-q4lite, sem MTP): **60,2 tok/s** (509 tok em 8,45 s, prompt curto).
- receita perf (build-prod, MTP, KV resident, split auto): **82-86 tok/s** no curto
  (509 tok em ~6,2 s; linhas do engine 81,6-86,3 tok/s), drafts MTP aceitos 53-57%.
  O ganho é +35-40% sobre o perfil antigo; o teto do Q4 de 1 slot fica nessa faixa
  (o Q2_K_XL chega a ~110 porque tem 15,6 GB de corpo contra 21,4 GB deste).
- a 100K de contexto: prefill 3.274 tok/s, decode **75,5 tok/s** (29 tok, 11/17
  drafts MTP aceitos).
- cold load 52-54 s; VRAM 11,2/11,1 GiB; RAM disponível ~9 GiB.
- chat (perfil antigo): `29*37` 0,71 s (off); thinking `high` 3,93 s / 460 chars;
  tool call 1/1 em 1,09 s; alias ok; 2 requests com 1 slot enfileiram (0,81/1,78 s).
