# RAM do coder e troca de modelos (20/11/2026)

## O problema

O PC travou algumas vezes com o coder no ar e só voltou no reset. Os logs de 19/11 mostram:

- **21:27:** o coder atendia um agente e o journald ficou 3 min sem responder (watchdog). É *thrashing*: o kernel fica trocando páginas e não chama o OOM killer.
- **15:24:** o OOM killer chegou a agir e matou o `strata-host` (anon 18,7 GB + shmem 1,8 GB). Junto, o systemd derrubou o agendador inteiro, porque o padrão `OOMPolicy=stop` para a unit quando um processo dela é morto por OOM.

**Por quê.** No load, o `strata` fixava (page-locked) ~15,4 GiB de experts na RAM (desde 20/11 essa cópia é paginável, ver item 5):

| parte | tamanho |
|---|---|
| experts no total | 23,4 GiB |
| experts na VRAM | 13,7 GiB |
| cópia da RAM | 15,4 GiB |
| ↳ duplicata para o prefill "emprestar" slots da VRAM | 5,6 GiB |
| KV de 128K (já streamado) | 0,77 GiB |

O total é ~20 GB que não vão para o swap. O dimensionamento olha a RAM livre só no load e deixa os 8 GiB de `--ram-keep-gib 8`. Depois disso, o que crescer (build, navegador, Docker, Playwright) empurra o desktop para o swap.

**Hardware relevante:**
- 31 GiB de RAM (2×16 GB RDIMM; só 2 dos 4 canais em uso na HUANANZHI X99-F8).
- O NVMe (XPG S70 Blade, PCIe 4.0) está no M.2 do chipset, em **PCIe 2.0 x4 (5 GT/s)**. Ele lê 0,96 GB/s numa thread e 1,57 GB/s com 4. As duas portas PCIe 3.0 x4 da CPU (`00:01.0` e `00:01.1`) estão vazias.

## O que foi feito

> **Atualização 29/11/2026: RAM baixa não descarrega mais o modelo.** A descarga (do agendador e do
> earlyoom) matava as conversas guardadas em RAM pelo engine (IK2_PARK), o cache. Agora:
> - a guarda só observa: `mem_warn` e `status.memory`; o nível `critical` não mata nada;
> - os backends não recebem mais `oom_score_adj=900` (padrão `None`);
> - o earlyoom evita os motores (`--avoid maya|strata|llama`, sem `--prefer`). Com RAM a 4%, ele mata
>   outro processo, não o modelo.
>
> Continua valendo o `engine_lost`: se algo matar só o motor, o agendador derruba o resto e sobe de novo
> no próximo pedido. O texto abaixo descreve o comportamento original de 20/11.

### 1. Guarda de memória no agendador (`memory_guard` no config.yaml)
- A cada 1 s, o agendador lê `/proc/meminfo` (MemAvailable) e `/proc/pressure/memory` (PSI full avg10).
- **Abaixo de `warn_gib` (3,5 GiB):** evento `mem_warn`, e o card "RAM" do dashboard mostra "⚠ RAM baixa".
- **Abaixo de `critical_gib` (2 GiB) por `critical_for_s` (3 s), ou PSI full ≥ 10 com RAM < 3,5 GiB:**
  - Se o modelo no ar tem `ram_guard: true` (os quatro coders), ele é **descarregado na hora**, mesmo com pedido em voo ou carregando.
  - O pedido em voo recebe a mensagem "coder descarregado pela guarda de memoria: RAM livre X GiB…", em vez de um stream cortado.
  - Evento: `ram_kill`.
- **Próximos loads do coder** usam o `profile_lowram` (`profiles/*-lowram.json`, com `--ram-keep-gib 14`): menos experts na RAM, mais leitura do NVMe, mais lento e sem travar.
  - Vale por `lowram_hold_s` (30 min) depois de uma descarga.
  - Vale também quando a RAM livre no load já está abaixo de `lowram_below_gib` (16 GiB).
- **earlyoom ou kernel matam só o motor (`strata-host`):** a guarda percebe o filho sumido (`engine_lost`), derruba o resto e trata como descarga por RAM.
- O `/status` traz `memory`: `available_gib`, `level`, `loaded_profile`, `low_ram_s_left` e `last_ram_kill`.

### 2. Rede de baixo
- **`oom_score_adj=900`** em todo backend (wrapper `sh` no spawn; o valor é herdado pelos filhos): o OOM killer do kernel escolhe o modelo, não o desktop.
- **`OOMPolicy=continue`** em `orquestrator.service`: se o kernel matar o modelo, o agendador continua no ar e recarrega no próximo pedido.
- **earlyoom** (instalado e ativo desde 20/11). Mata processos de modelo quando a MemAvailable fica ≤ 4% (~1,25 GiB), abaixo da guarda:

  ```bash
  sudo apt install -y earlyoom
  sudo cp ~/strata/orquestrator/tools/earlyoom.default /etc/default/earlyoom
  sudo systemctl enable --now earlyoom && sudo systemctl restart earlyoom
  journalctl -u earlyoom -n 5    # deve listar o avoid (desde 29/11 sem prefer)
  ```

### 3. Visão separada
- `coder` e `coder-v2` **não** têm visão: sem o processo `strata-vision` na CPU.
- `coder-img` (porta 18108) e `coder-img-v2` (18109) são o mesmo modelo com visão.
- Trocar entre `coder` e `coder-img` é um load completo.
- No Open WebUI, o modelo `coder-vision` agora tem base `coder-img`. Backup em `~/strata/backups/open-webui/models-export-before-coder-img-*.json`.

### 4. Troca mais rápida
- **Readiness:** checado a cada 0,1 s (era 1 s). A VRAM livre é checada a cada 0,2 s.
- **Pré-leitura no load** (`prefetch: true`): 4 threads leem os arquivos do modelo à frente do motor (1,57 GB/s contra ~0,9 do loader do llama).
  - Nos llama, os GGUFs do cmd.
  - Nos coders, `prefetch_paths` (`dense.bin` + `experts.bin` do pack).
- **Prewarm** (`prefetch.prewarm`):
  - Com um worker no ar, lê para o cache o `orchestrator`, que é o provável próximo.
  - Com o orchestrator no ar, lê o último worker.
  - Em ambos os casos, tira do cache o GGUF do modelo atual (já está na VRAM).
  - Respeita `MemAvailable - reserve_gib` (4 GiB).
  - **O coder nunca é pré-aquecido** (`prewarm: false`). Medido: load de 50,8 s em vez de 42,2 s e decode de 43,9 em vez de 48,2 tok/s, porque o page cache cheio compete com a cópia residente.
  - **Com o coder no ar nada é pré-aquecido** (`ram_guard`). Sobram só ~4,5 GiB, e ler outro modelo expulsaria do cache o `experts.bin` que ele ainda lê.

### 5. Coder: motor direto e experts pagináveis
- **`"exe"` nos perfis coder\*.json** aponta direto para o binário do motor (hoje `0.1.60`).
  - Sem isso, o `strata serve` gastava ~9 s por load calculando o SHA-256 de todos os pacotes instalados (0.1.59 e 0.1.60, ~2 GB).
  - Custo 1: depois de uma atualização do strata, o coder continua no motor antigo até você rodar `tools/coder-engine.py --apply`. Sem argumentos, a ferramenta só mostra o estado; com `--unpin`, volta ao comportamento original.
  - Custo 2: deixa de checar a integridade dos arquivos do motor.
- **`--mmap-experts --resident-cpu-experts`** em vez de `--resident-experts`: a mesma cópia de 14 GiB na RAM, mas **paginável** em vez de page-locked.
  - O load ficou ~6 s mais curto: não há mais as etapas de fixar memória nem a espera para o kernel liberar cache.
  - O decode ficou igual (47–48 tok/s nos dois modos).
  - Sob pressão, o kernel pode mandar experts para o swap (o coder fica mais lento) em vez de jogar o desktop inteiro para o swap.
  - Backups dos perfis antigos: `profiles/*.bak-unpinned-20261120-194308`.

## Medidas (20/11, `tools/bench-load.py` e trocas reais pelo agendador)

**Load do coder** (do spawn até pronto; decode de 300 tokens):

| variante | pronto | decode |
|---|---|---|
| antes (com visão, `--resident-experts`) | 57–68 s | ~48 tok/s |
| sem visão | 53,4 s | 47,2 |
| + motor direto (`exe`) | 49,6 s | 48,1 |
| + pré-leitura do pack | 46,7 s | 48,2 |
| + experts pagináveis (atual) | 38,8–42,2 s | 46,4–48,2 |
| atual + prewarm (rejeitado) | 50,8 s | 43,9 |

Onde vão os ~40 s atuais:
- ~1,5 s até o motor começar.
- ~9 s lendo pesos.
- ~8 s enchendo o cache de experts da VRAM.
- ~18 s copiando 14 GiB para a RAM, a ~0,8 GB/s. Isso fica dentro do motor e é igual com o arquivo já no cache.
- ~4 s de cache de conversa e readiness.

**Trocas reais pelo agendador** (stop + start, pedidos de verdade):

| troca | antes (`swaps`, 19–20/11) | agora |
|---|---|---|
| orchestrator → coder | 68 s | **42 s** |
| coder → orchestrator | 30 s | **19–22 s** (o coder ocupa a RAM, então o Sage sobe frio, só com a pré-leitura) |
| orchestrator → planner | 15 s | **6 s** com prewarm, 11–12 s sem |
| planner → orchestrator | 28 s | **9–10 s** (prewarm de ~19 dos 20 GiB do Sage) |

O prewarm leva ~9 s depois do modelo ficar pronto. Uma troca antes disso pega o arquivo pela metade e a pré-leitura do load completa o resto.

**Bancada do Sage:**
- Frio: 25,3 s.
- Frio com pré-leitura: 18,5 s.
- Pré-aquecido: 8,1 s.

**Planner:**
- Frio com pré-leitura: 12 s.
- Pré-aquecido: 5,6 s.

**Por que não dá para chegar a < 4 s aqui:**
- Llama: o piso é o upload para a VRAM (~5–8 s com tudo no cache).
- Sage depois do coder: o piso é ler 20 GiB do NVMe a 1,57 GB/s (~13 s).
- Coder: o piso é a cópia de 14 GiB que o motor faz.
- O `cuda-checkpoint` (estacionar o modelo na RAM) foi descartado: o coder não cabe.

**O que ainda ajudaria sem comprar nada:**
- Mover o NVMe para um slot ligado à CPU (PCIe 3.0 x4, ~3,5 GB/s), se a placa tiver um M.2 ou um slot x4 com adaptador.
- Isso deve quase dobrar a leitura fria. coder → orchestrator cairia para ~10–12 s.
