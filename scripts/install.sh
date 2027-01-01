#!/usr/bin/env bash
# Rebuilds the whole setup on a new machine (Ubuntu 22.04). Every step is idempotent and runs only if asked for.
#
#   install.sh --check      prerequisites (driver, CUDA 12.2, Python, tools)
#   install.sh --deps       apt and pip packages (asks for sudo)
#   install.sh --localize   writes your $HOME into the configs (scripts/localize.sh)
#   install.sh --engines    clones and compiles the engines (scripts/build-engines.sh)
#   install.sh --models     downloads ~190 GB and converts them (~280 GB in total) (download-models.sh, derive-artifacts.sh)
#   install.sh --configs    engine configs and opencode, in the places they are read from
#   install.sh --system     systemd user unit, earlyoom, GPU clock cap (asks for sudo)
#   install.sh --all        all of the above, in that order
#
# --configs and --system keep a different existing file as *.bak-overcommit-<date>, and refuse to run while the
# scheduler is up unless you pass --force. The repo has to be in ~/overcommit.
set -euo pipefail

REPO="$(cd "$(dirname "$(readlink -f "$0")")/.." && pwd)"
S="$HOME/strata"
PY="$HOME/anaconda3/bin/python3"
STAMP=$(date +%Y%m%d-%H%M%S)
FORCE=0; STEPS=()
usage() { sed -n '2,15p' "$0"; }
for a in "$@"; do
  case "$a" in
    --force) FORCE=1 ;;
    --all) STEPS+=(check deps localize engines models configs system) ;;
    --check|--deps|--localize|--engines|--models|--configs|--system) STEPS+=("${a#--}") ;;
    -h|--help) usage; exit 0 ;;
    *) echo "unknown option: $a" >&2; exit 2 ;;
  esac
done
[[ ${#STEPS[@]} -gt 0 ]] || { usage; exit 0; }

say() { printf '\n== %s\n' "$*"; }
need() { command -v "$1" >/dev/null 2>&1 || { echo "  missing: $1 ($2)"; missing=1; }; }

localized() {
  [[ $HOME == /home/user ]] || ! grep -q '/home/user/' "$REPO/orquestrator/config.yaml" \
    || { echo "the configs still have the placeholder home: run install.sh --localize first" >&2; exit 1; }
}

guard_live() {
  if systemctl --user is-active -q orquestrator 2>/dev/null && [[ $FORCE == 0 ]]; then
    echo "the scheduler is running, and this would overwrite its setup. Use --force if you mean it." >&2
    exit 1
  fi
}

place() {  # source destination [mode]
  local src=$1 dst=$2 mode=${3:-0644}
  if [[ -e $dst ]] && cmp -s "$src" "$dst"; then echo "  unchanged: $dst"; return; fi
  if [[ -e $dst ]]; then cp -p "$dst" "$dst.bak-overcommit-$STAMP"; echo "  old file kept: $dst.bak-overcommit-$STAMP"; fi
  install -D -m "$mode" "$src" "$dst"; echo "  installed: $dst"
}

for step in "${STEPS[@]}"; do
  case "$step" in
  check)
    say "prerequisites"
    missing=0
    grep -q 'VERSION_ID="22.04"' /etc/os-release || echo "  note: only tested on Ubuntu 22.04"
    [[ $REPO == "$HOME/overcommit" ]] || { echo "  move the repo to ~/overcommit (the unit and the configs point there)"; missing=1; }
    need nvidia-smi "NVIDIA driver; 580.196.07 and 620.73.04 were used"
    [[ -x /usr/local/cuda-12.2/bin/nvcc ]] || { echo "  missing: /usr/local/cuda-12.2 (CUDA toolkit 12.2, NVIDIA's runfile)"; missing=1; }
    [[ -x $PY ]] || { echo "  missing: Anaconda or Miniconda in ~/anaconda3 (reference: Python 3.11.5)"; missing=1; }
    for t in git curl unzip rsync sqlite3 ninja gcc g++; do need "$t" "apt, --deps"; done
    [[ -x ${PY%/*}/cmake ]] || { echo "  missing: cmake in ~/anaconda3 (--deps)"; missing=1; }
    command -v nvidia-smi >/dev/null && nvidia-smi --query-gpu=index,name,driver_version,memory.total --format=csv,noheader
    [[ $missing == 0 ]] && echo "  ok" || echo "  fix what is missing before going on"
    ;;
  deps)
    say "packages"
    sudo apt-get update
    sudo apt-get install -y build-essential git curl unzip rsync sqlite3 ninja-build earlyoom \
      python3-jinja2 python3-numpy python3-pil python3-pip
    /usr/bin/python3 -m pip install --user psutil==6.0.0          # FRITTATA's server (python/strata-server-system.txt)
    "$PY" -m pip install -r "$REPO/python/orquestrator-requirements.txt"
    [[ -x ${PY%/*}/cmake ]] || "$PY" -m pip install cmake==3.31.1  # the engines need 3.24; Ubuntu 22.04 has 3.22
    ;;
  localize) say "paths"; "$REPO/scripts/localize.sh" ;;
  engines) say "engines"; "$REPO/scripts/build-engines.sh" ;;
  models)
    localized
    say "models"
    "$REPO/scripts/download-models.sh"
    "$REPO/scripts/derive-artifacts.sh"
    ;;
  configs)
    localized; guard_live
    say "engine configs"
    (cd "$REPO/engine-configs" && find . -name '*.json' -print0) | while IFS= read -r -d '' f; do
      place "$REPO/engine-configs/$f" "$S/${f#./}"
    done
    say "opencode"
    place "$REPO/opencode/opencode.json" "$HOME/.config/opencode/opencode.json" 0600
    mkdir -p "$HOME/.config/opencode/plugins"
    for p in oc-context prefix-probe; do
      rsync -a "$REPO/opencode/plugins/$p/" "$HOME/.config/opencode/plugins/$p/"
    done
    install -m 0644 "$REPO/opencode/plugins/retry-extend.ts" "$HOME/.config/opencode/plugins/retry-extend.ts"
    echo "  set ORQ_LOCAL_API_KEY in opencode's environment (any value: the scheduler does not check it)"
    ;;
  system)
    localized; guard_live
    say "systemd user unit"
    place "$REPO/system/orquestrator.service" "$HOME/.config/systemd/user/orquestrator.service"
    systemctl --user daemon-reload
    systemctl --user enable orquestrator
    echo "  enabled; start it with: systemctl --user start orquestrator"
    say "earlyoom and the GPU clock cap (sudo)"
    sudo install -m 0644 "$REPO/system/earlyoom.default" /etc/default/earlyoom
    sudo systemctl enable --now earlyoom
    sudo systemctl restart earlyoom
    sudo bash "$REPO/orquestrator/bin/install-gpu-clock.sh"
    ;;
  esac
done
