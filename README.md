# overcommit

**Six local LLMs, up to 95B, behind one OpenAI-compatible endpoint on two RTX 3060s.**

![GPUs](https://img.shields.io/badge/GPU-2×_RTX_3060_12GB-76B900?logo=nvidia&logoColor=white)
![CUDA](https://img.shields.io/badge/CUDA-12.2-76B900)
![OS](https://img.shields.io/badge/Ubuntu-22.04-E95420?logo=ubuntu&logoColor=white)
![License](https://img.shields.io/badge/license-MIT-blue)

This is my complete local-LLM setup in one repo: the scheduler that swaps models on and off the GPUs, its dashboard,
the engine and client configs, and the scripts that rebuild it all from pinned sources. I use it every day for coding
agents.

It is tuned for one machine and is not a general-purpose product. If you have similar cards you can reproduce it. If
not, the scheduler and the [engine forks](#engines) may still be useful on their own.

```mermaid
flowchart LR
    A["opencode, or any<br/>OpenAI client"] -->|":8080/v1"| B["orquestrator<br/>queue, swaps, telemetry"]
    A -.->|"loads"| P["persistent-reasoning plugin<br/>/persistent: UTC deadline, clock, notes"]
    P -->|"mirror /api/persistent"| B
    D["dashboard<br/>incl. Persistent tab"] --- B
    B -->|"one model at a time"| E["FRITTATA<br/>4 × Qwen4-35B-A3B"]
    B --> F["maya-ik2-park<br/>Inkling 2 Mini"]
    B --> G["maya-nemochonk-tp<br/>NemoChonk 95B"]
    E & F & G --> H[("2 × RTX 3060<br/>RAM + NVMe")]
```

## Models

| model | engine | context | decode, short prompt | decode, long prompt | prefill |
|---|---|---:|---:|---:|---:|
| Qwen4-35B-A3B `UD-Q4_K_XL` | FRITTATA | 262K | **107 tok/s** | 90 at 100K | 3,091 at 100K |
| Qwen4-35B-A3B `UD-Q2_K_XL`, two slots | FRITTATA | 262K | 103, or 167 in total with two sessions | 86 at 100K | 2,690 at 100K |
| Qwen4-35B-A3B-Cyber `Q4_K_M` | FRITTATA | 262K | 82–89 | 76–87 at 100K | 2,712–3,274 at 100K |
| Swift-Qwen4-35B-A3B `Q4_K_XL` | FRITTATA | 262K | – | 75–79 at 26K | 2,738 at 26K |
| Inkling-2-Mini `UD-Q4_K_XL` | maya-ik2-park | 262K | 90 | ~65 at 100K | – |
| NemoChonk-Nano-95B-A7B-Preview `Maya-S IQ2_M` | maya-nemochonk-tp | 400K | 93 | – | ~680 at 1K |

All in tok/s, with the GPUs capped at 1500 MHz. A dash means not measured. These are benchmarks, often on a quiet
machine and not all with the same prompts, so compare rows with care. Dates, methods and sources are in
[`manifest/bench.yaml`](manifest/bench.yaml) and [`bench/`](bench).

All six read images.

## Engines

Each engine is a fork with its own repo. They are pinned by commit in
[`manifest/engines.yaml`](manifest/engines.yaml).

| repo | fork of | what it adds |
|---|---|---|
| [frittata](https://github.com/Andre-Sacilotti/frittata) | [Strata](https://github.com/Niko1221/Strata) | faster decode kernels, a DFlash2 drafter for Qwen4, conversations on the SSD with two GPUs |
| [maya-ik2-park](https://github.com/Andre-Sacilotti/maya-ik2-park) | [Project Maya](https://github.com/mw00/project-maya) | two-GPU decode without P2P, idle conversations parked in RAM and on the SSD |
| [maya-nemochonk-tp](https://github.com/Andre-Sacilotti/maya-nemochonk-tp) | [Project Maya](https://github.com/mw00/project-maya) | hybrid GPU and CPU split for a 95B MoE, parked conversations on the SSD |

## The scheduler

`orquestrator/` is a FastAPI service on `127.0.0.1:8080`. The GPUs hold one model at a time, and it decides which.

- **Swaps on demand.** Ask for a model by name and it unloads the current one, waits for the VRAM to clear and loads
  the next. Streaming clients get keep-alive comments while they wait.
- **Few swaps.** The loaded model keeps the GPUs while it is busy. If another one is waiting, it gives way after 20
  idle seconds, or at the first idle moment after 10 minutes.
- **Agent-aware.** It passes opencode's session ids to the engines, so an agent and its subagents can take turns
  without re-reading their prompts. It also repairs tool calls that leak into the text.
- **Careful with the machine.** It watches RAM, never kills a loaded model to free memory, and caps the GPU clock while
  a model runs. On Inkling 2 Mini the cap costs about 8% of decode speed and saves about 35% of the energy.
- **A dashboard** at `/dashboard` ([screenshot](#dashboard)): what is on the GPU, the queue, time to first token, cache hits, swaps, energy, logs
  and a parameter editor. It shows request metrics, not the content of conversations, except the **Persistent** tab:
  that tab mirrors the runs started with `/persistent` in opencode (deadline countdown, objective, notes journal and
  intermediate results pushed by the plugin). No build step, no CDN.

```sh
curl 127.0.0.1:8080/v1/models
curl 127.0.0.1:8080/status
curl -X POST 127.0.0.1:8080/admin/stop      # unload, after the running requests finish
```

> [!WARNING]
> There is no authentication, and the scheduler's tool API can write files and run scripts. Keep it on `127.0.0.1`.
> Conversations saved on the SSD are not encrypted.

## opencode plugins

`opencode/opencode.json` loads the local opencode plugins that ship in this repo:

- **oc-context** (`opencode/plugins/oc-context`): context usage and live prefill in the TUI.
- **prefix-probe** (`opencode/plugins/prefix-probe`): logs request prefix hashes for cache debugging and keeps the
  prefix stable across compaction.
- **subagent-serial** (`orquestrator/opencode/plugins/subagent-serial`): in a session with local subagents, only one
  of them talks to the model at a time; the parent keeps working while the children wait in line.
- **persistent-reasoning** (`orquestrator/opencode/plugins/persistent-reasoning`): `/persistent [duration] <objective>`
  puts that session in a deadline mode (default 24 h) with a UTC clock, a notes journal, automatic continuation until
  `persistent_done` or the deadline, and a mirror in the dashboard's Persistent tab. Sessions that never run the
  command are left untouched.

The repo also carries `oc-orq-stats`, `asset-gen` and `retry-extend.ts`. `install.sh --configs` copies the plugins that
live under `~/.config/opencode/plugins/` (`oc-context`, `prefix-probe`, `retry-extend.ts`); the others are loaded by
path from the repo. Usage and internals of the persistent mode are in
[`orquestrator/docs/persistent-reasoning.md`](orquestrator/docs/persistent-reasoning.md).

## Reproduce it

You need:

- two 12 GB NVIDIA GPUs of the RTX 30 series, and 32 GB of RAM;
- about 280 GB of free disk while converting. Some source files can be deleted afterwards;
- Git 2.29 or newer, since three of these repos use SHA-256 object ids;
- Ubuntu 22.04, the NVIDIA driver and the CUDA 12.2 toolkit in `/usr/local/cuda-12.2`;
- Anaconda or Miniconda in `~/anaconda3`.

Clone it to `~/overcommit`. The configs point there:

```sh
git clone https://github.com/Andre-Sacilotti/overcommit ~/overcommit
cd ~/overcommit

scripts/install.sh --check       # what is missing
scripts/install.sh --deps        # apt and pip packages
scripts/install.sh --localize    # writes your $HOME into the configs
scripts/install.sh --engines     # clones the engines, checks their source and compiles them
scripts/install.sh --models      # downloads ~190 GB from Hugging Face and converts it
scripts/install.sh --configs     # engine configs and opencode
scripts/install.sh --system      # systemd unit, earlyoom, GPU clock cap

systemctl --user start orquestrator
scripts/verify.sh
```

Then open <http://127.0.0.1:8080/dashboard>.

To get a single model, use filters. For Qwen4 `UD-Q4_K_XL` (a 38 GB download), after `--localize`:

```sh
scripts/build-engines.sh frittata strata-vision
scripts/download-models.sh qwen4-35b-a3b-ud-q4    # any part of the destination path
scripts/download-models.sh mmproj-f16
scripts/download-models.sh dflash2
scripts/derive-artifacts.sh small q4 dflash2
```

What to expect:

- **Downloads are exact.** Every file is pinned to a Hugging Face revision and checked by sha256.
- **Engine sources are exact.** The build stops if the source tree is not the one that runs here. The compiled binary
  can still differ in its bytes.
- **One file may differ.** The NVFP4 overlay for Inkling 2 Mini was made before I recorded its settings. The script
  tells you if yours is not identical.
- **Not tested end to end on a second machine.** The paths, the engine sources, the configs and the scheduler's test
  suite were checked in a clean directory. The full download, conversion and compilation on a new PC is still to be
  done.

## Reference machine

| | |
|---|---|
| GPUs | 2 × RTX 3060 12 GB, no P2P, capped at 1500 MHz |
| CPU | Intel Xeon E5-2680 v4, 14 cores, 28 threads |
| RAM | 31 GB |
| Disk | NVMe in a PCIe 2.0 x4 slot, about 1.45 GB/s |
| Software | Ubuntu 22.04.5, CUDA 12.2, NVIDIA driver 620.73.04 (580.196.07 for benchmarks before 2026-12-19) |

Layer splits, cache sizes and kernel switches were chosen on this machine. On other cards, measure again.

## What is in the repo

```
orquestrator/     the scheduler, its dashboard (orq/web), tests, docs and opencode plugins
engine-configs/   one JSON per model: engine, weights, context, cache, drafter, tuned switches
manifest/         pinned downloads, conversion recipes, engine commits and benchmark numbers
bench/            dated measurements with their raw data
opencode/         client config and local opencode plugins
scripts/          install, build, download, convert, benchmark, verify
system/           systemd unit and earlyoom config
python/           dependency lists
```

The dashboard, the code comments and most of the docs are in Brazilian Portuguese.

To run the scheduler's tests, which need no GPU:

```sh
cd orquestrator && python3 -m pytest -q tests/ --ignore=tests/live_cache
```

Voice, image and 3D asset generation are wired into the scheduler, but this repo does not install them.

## Credits and license

The engines stand on the work of Niko1221 and the [Strata](https://github.com/Niko1221/Strata) contributors, and of
Peasant Smith and the [Project Maya](https://github.com/mw00/project-maya) contributors:

> Mistral 5 Nano engine by Peasant Smith / Project Maya - https://github.com/mw00/project-maya

The models come from Qwen, Thinking Machines, Mistral AI, UkisAI and sergiogmn, with quantizations by Unsloth, Peasant
Smith and others, and a drafter by RadixArk. Each keeps its own license, and none is stored here.

This repo is [MIT](LICENSE). It includes the [Barlow](licenses/Barlow-OFL.txt) font (SIL OFL 1.1), the
[oc-context](licenses/oc-context-LICENSE.txt) plugin (MIT, modified) and code adapted from
[forge](licenses/forge-LICENSE.txt) (MIT).

## Dashboard

The front page, with **simulated data**. The interface is in Brazilian Portuguese.

![The dashboard's front page: the loaded model and its figures, a heatmap of tokens per hour over seven days, the three most used models, recent requests split into queue, prefill and decode, GPU memory and load, and the parked conversations](docs/dashboard.png)

From top to bottom: what is on the GPUs now, tokens per hour over the last week, the most used models, recent requests
split into queue, prefill and decode, GPU memory and load around a model swap, and the conversations parked in RAM and on
the SSD.
