#!/usr/bin/env bash
# Gera os artefatos derivados de manifest/models.yaml (seção derived) a partir dos downloads.
# Precisa dos engines já montados (scripts/build-engines.sh --src-only basta: as ferramentas são Python).
# Pula o que já existe. Rode com a máquina ociosa: lê e escreve dezenas de GB no SSD.
#
#   derive-artifacts.sh [inkling|qwen4|q4|cyber|swift|dflash2|nemochonk|small]...   (sem argumento: tudo)
set -euo pipefail

REPO="$(cd "$(dirname "$(readlink -f "$0")")/.." && pwd)"
S=/home/user/strata
M=$S/models
MAYA=$S/wt/maya-project
STRATA=$S/wt/strata-qwen4-perf
FRITTATA=$S/wt/frittata-delta             # dflash2_pack.py (o qwen4-perf não tem)
NEMOCHONK=$S/wt/maya-nemochonk-tp         # tools/nemochonk_extract_tokenizer.py
PYM=$MAYA/.venv/bin/python               # numpy + gguf-py do maya
PYS=/home/user/anaconda3/bin/python3    # as ferramentas do Strata só precisam de numpy (o leitor de GGUF é delas)
ARGS=("$@")
sel() { [[ ${#ARGS[@]} -eq 0 ]] || [[ " ${ARGS[*]} " == *" $1 "* ]]; }
step() { printf '\n== %s\n' "$*"; }

if sel small; then
  step "artefatos pequenos (artifacts/small)"
  install -D -m 0644 "$REPO/artifacts/small/Qwen4-35B-A3B-GGUF/expert-profile-qwen4.bin" "$M/Qwen4-35B-A3B-GGUF/expert-profile-qwen4.bin"
  install -D -m 0644 "$REPO/artifacts/small/Inkling-2-Mini/maya-ik2/sources.json" "$MAYA/models/Inkling-2-Mini/maya-ik2/sources.json"
  mkdir -p "$HOME/.cache/maya-ik2-park" "$HOME/.cache/maya-nemochonk-slots" "$HOME/.local/state/orquestrator/logs"
fi

if sel inkling; then
  I=$MAYA/models/Inkling-2-Mini
  step "Inkling: tokenizer"
  [[ -f $I/maya-ik2/tokenizer/vocab.json ]] || (cd "$MAYA" && "$PYM" tools/strata_tokenizer.py \
      --gguf "$I/Inkling-2-Mini-UD-Q4_K_XL.gguf" --out "$I/maya-ik2" --chat-template tools/ik2/chat_template.jinja)
  step "Inkling: overlay NVFP4 das camadas 20-23"
  if [[ ! -f $I/ik2-nvfp4-20-23.gguf ]]; then
    (cd "$MAYA" && "$PYM" tools/ik2_nvfp4_overlay.py "$I/Inkling-2-Mini-UD-Q4_K_XL.gguf" "$I/ik2-nvfp4-20-23.gguf" \
        --layers 20,21,22,23 --search 2)
    got=$(sha256sum "$I/ik2-nvfp4-20-23.gguf" | cut -d' ' -f1)
    [[ $got == e5c8d17118334d6f1596a1c1a0b46dc1c166f7df322919f36f2381cc8d43a015 ]] && echo "overlay idêntico ao de produção" \
      || echo "AVISO: overlay gerado difere do de produção ($got). Meça o KL antes de usar (tools/ik2_kl.py)."
  fi
fi

trunk_pack() {  # shard1 trunk pack
  local src=$1 trunk=$2 pack=$3
  [[ -f $trunk ]] || (cd "$STRATA" && "$PYS" terminal/tools/qwen4_split_gguf.py --gguf "$src" --out "$trunk")
  [[ -f $pack/dense.bin ]] || (cd "$STRATA" && "$PYS" terminal/tools/iq_pack.py --gguf "$trunk" --out "$pack" --compat-bf16)
}

if sel qwen4; then
  Q=$M/Qwen4-35B-A3B-GGUF
  step "Qwen4 Q2_K_XL: trunk40 + pack"
  trunk_pack "$Q/UD-Q2_K_XL/Qwen4-35B-A3B-UD-Q2_K_XL-00001-of-00002.gguf" "$Q/qwen4-35b-a3b-trunk40-q2.gguf" "$Q/pack-trunk40-q2"
  step "Qwen4: drafter MTP (rt e rt-slim)"
  [[ -f $Q/mtp/rt/dense.bin ]] || (cd "$STRATA" && "$PYS" terminal/tools/mtp_qwen4_rt.py \
      --gguf "$Q/MTP/mtp-Qwen4-35B-A3B-Q8_0.gguf" --out "$Q/mtp/rt")
  if [[ ! -f $Q/mtp/rt-slim/dense.bin ]]; then
    # rt-slim = rt sem as cópias Q8_0 de token_embd/output (que vêm depois de todo o resto no dense.bin)
    mkdir -p "$Q/mtp/rt-slim"
    off=$(awk '$1=="token_embd.weight"{print $5}' "$Q/mtp/rt/dense.txt")
    head -c "$off" "$Q/mtp/rt/dense.bin" > "$Q/mtp/rt-slim/dense.bin"
    grep -vE '^(token_embd|output)\.weight ' "$Q/mtp/rt/dense.txt" > "$Q/mtp/rt-slim/dense.txt"
    cp "$Q/mtp/rt/experts.txt" "$Q/mtp/rt-slim/experts.txt"
    ln -sf ../rt/experts.bin "$Q/mtp/rt-slim/experts.bin"
  fi
  sha256sum "$Q/mtp/rt-slim/dense.bin"   # f492eb8e3f67cb365caeb6f0bb4129568a7026f673958bdb7d7fce11bd701298
fi

if sel q4; then
  Q=$M/Qwen4-35B-A3B-GGUF
  step "Qwen4 Q4_K_XL: trunk40 + pack"
  trunk_pack "$Q/UD-Q4_K_XL/Qwen4-35B-A3B-UD-Q4_K_XL-00001-of-00002.gguf" "$Q/qwen4-35b-a3b-trunk40-q4.gguf" "$Q/pack-trunk40-q4"
fi

if sel cyber; then
  C=$M/Qwen4-35B-A3B-Cyber-GGUF
  step "Cyber Q4_K_M: trunk40 + pack + template"
  trunk_pack "$C/src/Qwen4-35B-A3B-Cyber-Q4_K_M.gguf" "$C/qwen4-35b-a3b-cyber-q4-k-m-trunk40.gguf" "$C/pack-cyber-q4-k-m"
  # o template do GGUF do Cyber lê `effort`, que o server do Strata não passa: usa o do pack oficial
  cp "$M/Qwen4-35B-A3B-GGUF/pack-trunk40-q2/tokenizer/chat_template.jinja" "$C/pack-cyber-q4-k-m/tokenizer/chat_template.jinja"
  install -m 0644 "$REPO/artifacts/small/PROVENANCE-Cyber-Q4_K_M.md" "$C/PROVENANCE.md"
  echo "o GGUF de origem em $C/src pode ser apagado agora"
fi

if sel swift; then
  W=$M/Swift-Qwen4-35B-A3B-GGUF
  step "Swift Q4_K_XL: trunk40 + pack"
  trunk_pack "$W/src/Swift-Qwen4-35B-A3B-Q4_K_XL-00001-of-00002.gguf" "$W/swift-qwen4-35b-a3b-q4-k-xl-trunk40.gguf" "$W/pack-swift-q4-k-xl"
  echo "o GGUF de origem em $W/src pode ser apagado agora"
fi

if sel nemochonk; then
  step "NemoChonk: tokenizer e chat template"
  [[ -f $M/maya-nemochonk/tokenizer/vocab.json ]] || (cd "$NEMOCHONK" && "$NEMOCHONK/.venv/bin/python" \
      tools/nemochonk_extract_tokenizer.py "$M/NemoChonk-Nano-95B-A7B-Preview-Maya-S-IQ2_M.gguf" "$M/maya-nemochonk/tokenizer")
fi

if sel dflash2; then
  D=$M/Qwen4-35B-A3B-Dflash2
  step "DFlash2 do Qwen4 Q4_K_XL: pack Q8_0"
  mkdir -p "$D/pack"
  [[ -f $D/pack/qwen4-df2-q8.pack ]] || (cd "$FRITTATA" && "$PYS" terminal/tools/dflash2_pack.py \
    "$D/model.safetensors" "$D/config.json" "$D/pack/qwen4-df2-q8.pack")
  echo "sha256 esperado: f168caf3e37613a2ac9c2e35fef6ff39ced9df0edd8aa6cdc226fc93a8e7420b"
fi
