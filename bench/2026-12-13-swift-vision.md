# Swift Q4_K_XL: visão, `vision.max_tokens` 300 contra 1024 (13/12/2026)

`strata-vision` na CPU (28 threads), mmproj-BF16 do repo do Swift.

## Leitura de texto pelo orquestrador

Imagem 1920×1080 gerada com PIL: 20 linhas `Order NN   code XXXXXX   status: shipped` em DejaVu Sans 14 px, duas colunas.
Pedido em inglês ("Transcribe the 6-character code of every order..."), `temperature` 0, `reasoning_effort` none.
Conta um acerto só o código inteiro igual.

| `max_tokens` | imagem (semente) | códigos certos | prompt_tokens | tempo do pedido |
|---|---|---|---|---|
| 300 | 7 | 3/20 | 328 | 6,5 s (modelo já carregado) |
| 1024 | 7 | 20/20 | 1060 | 107,1 s (inclui descarga e load) |
| 1024 | 11 | 20/20 | 1060 | 10,4 s (modelo já carregado) |

## Encoder sozinho

Um print 1920×1080, o modelo carregado e ocioso, 2 codificações por limite, `MemoryMax=2500M`.

| `max_tokens` | tokens (nx × ny) | ms | pico de RSS |
|---|---|---|---|
| 300 | 276 (23 × 12) | 3012 / 2889 | 956 MiB |
| 1024 | 1008 (42 × 24) | 12925 / 13389 | 1140 MiB |
| 2048 | 2040 (60 × 34) | 45989 / 43389 | 1300 MiB |

A 2048 a leitura não foi testada.
