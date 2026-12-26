#!/usr/bin/env bash
# Clones the engine forks at pinned commits, checks their source tree and builds them where the configs expect them.
#
#   build-engines.sh [--src-only] [frittata|strata-vision|maya-ik2-park|maya-nemochonk-tp]...   (no name: all)
#
#   --src-only   clone, check and create the Python environments, but do not compile
#
# Needs CUDA 12.2 in /usr/local/cuda-12.2 (NVCC=... for another), Ninja and CMake 3.24 or newer: Ubuntu 22.04's is
# too old, so it uses the one next to PYTHON if there is one (CMAKE=... for another). Do not run it with a model loaded:
# each build runs under a memory limit, but the machine has 31 GB. Environment: PYTHON (for the Maya venvs, default
# ~/anaconda3/bin/python3), ENGINES_FROM (where to clone from, default https://github.com/Andre-Sacilotti).
set -euo pipefail

REPO="$(cd "$(dirname "$(readlink -f "$0")")/.." && pwd)"
WT="$HOME/strata/wt"
FROM="${ENGINES_FROM:-https://github.com/Andre-Sacilotti}"
NVCC="${NVCC:-/usr/local/cuda-12.2/bin/nvcc}"
PYTHON="${PYTHON:-$HOME/anaconda3/bin/python3}"
CMAKE="${CMAKE:-$(dirname "$PYTHON")/cmake}"; [[ -x $CMAKE ]] || CMAKE=cmake
LLAMA_CPP_COMMIT=3cf03257f219afbe7334045ff7c6a06ac68c627d   # the commit Maya's own setup pins, for maya-vision
CUDA=(-DCMAKE_BUILD_TYPE=Release -DCMAKE_CUDA_ARCHITECTURES=86 -DCMAKE_CUDA_COMPILER="$NVCC")

SRC_ONLY=0; NAMES=()
for a in "$@"; do
  case "$a" in
    --src-only) SRC_ONLY=1 ;;
    -h|--help) sed -n '2,11p' "$0"; exit 0 ;;
    frittata|strata-vision|maya-ik2-park|maya-nemochonk-tp) NAMES+=("$a") ;;
    *) echo "unknown argument: $a" >&2; exit 2 ;;
  esac
done
[[ ${#NAMES[@]} -gt 0 ]] || NAMES=(frittata strata-vision maya-ik2-park maya-nemochonk-tp)

if [[ $SRC_ONLY == 0 ]]; then
  v=$("$CMAKE" --version | awk 'NR==1{print $3}')
  [[ $(printf '%s\n' 3.24 "$v" | sort -V | head -1) == 3.24 ]] || { echo "CMake $v is too old: 3.24 or newer (install.sh --deps)" >&2; exit 1; }
fi

say() { printf '\n== %s\n' "$*"; }
limited() { local mem=$1; shift; systemd-run --user --scope -q -p MemoryMax="$mem" -p MemorySwapMax=0 "$@"; }

checkout() {  # repo dest commit tree
  local repo=$1 dest=$2 commit=$3 tree=$4 got
  if [[ ! -e $dest/.git ]]; then      # not `git clone`: the folder may already hold downloaded models
    local format=sha1; [[ ${#commit} -eq 64 ]] && format=sha256
    git init -q -b main --object-format="$format" "$dest"
    git -C "$dest" remote add origin "$FROM/$repo"
  fi
  if [[ $(git -C "$dest" rev-parse -q --verify HEAD) != "$commit" ]]; then
    git -C "$dest" cat-file -e "$commit^{commit}" 2>/dev/null || git -C "$dest" fetch -q origin
    git -C "$dest" -c advice.detachedHead=false checkout -q "$commit"
  fi
  got=$(git -C "$dest" rev-parse 'HEAD^{tree}')
  [[ $got == "$tree" ]] || { echo "$repo: source tree $got, expected $tree" >&2; exit 1; }
  echo "$repo @ ${commit:0:9}: source tree ok"
}

venv() {  # dest
  [[ -x $1/.venv/bin/python ]] || "$PYTHON" -m venv "$1/.venv"
  "$1/.venv/bin/pip" install -q -r "$REPO/python/maya-venv-requirements.txt"
}

for name in "${NAMES[@]}"; do
  say "$name"
  case "$name" in
  frittata)            # the four Qwen4 models
    D="$WT/frittata-delta"
    checkout frittata "$D" f1ddcf65ac8c51d69397c1ec80ca73a73c61b6af ae214277866af4065feea92ee8aa23e2486af437
    [[ $SRC_ONLY == 1 ]] && continue
    "$CMAKE" -S "$D/engine" -B "$D/build" -G Ninja "${CUDA[@]}" -DSTRATA_ENABLE_CUDA=ON -DSTRATA_NATIVE_EXPERTS=ON \
      -DSTRATA_GEOMETRY=q4_lite -DSTRATA_BUILD_TESTS=OFF
    limited 9G ninja -C "$D/build" -j 3 strata     # -j 6 under 3.5 GB runs out of memory
    install -D "$D/build/strata" "$D/build-prod/strata"
    ;;
  strata-vision)       # the CPU image reader of the Qwen4 models and the GGUF tools: an earlier commit of FRITTATA
    D="$WT/strata-qwen4-perf"
    checkout frittata "$D" 019e170a7fb3fe5e05c0913419a1443cbaa7ad43 7558d54b3d2366d85ce7f6ba0ac91939318a1a98
    [[ $SRC_ONLY == 1 ]] && continue
    "$CMAKE" -S "$D/terminal/tools/vision" -B "$D/build-vision" -G Ninja -DCMAKE_BUILD_TYPE=Release -DSTRATA_PORTABLE=OFF
    limited 3500M ninja -C "$D/build-vision" -j 8 strata-vision
    ;;
  maya-ik2-park)       # Inkling-2-Mini
    D="$WT/maya-project"
    checkout maya-ik2-park "$D" 1d4e3027e647a93aa2fa908591f00345c1e9644b8c97b74db6cd8ff99d34927c \
      24bc4f0f365e2c4b67b0147143ee89c1d2f1f5c1e43a79e05a542a796ff1beb4
    if [[ ! -f $D/third_party/llama.cpp/ggml/CMakeLists.txt ]]; then
      tmp="$(mktemp -d)"
      curl -fsSL "https://github.com/ggml-org/llama.cpp/archive/$LLAMA_CPP_COMMIT.zip" -o "$tmp/llama.zip"
      unzip -q "$tmp/llama.zip" -d "$tmp"
      rm -rf "$D/third_party/llama.cpp"
      mv "$tmp/llama.cpp-$LLAMA_CPP_COMMIT" "$D/third_party/llama.cpp"
      rm -rf "$tmp"
    fi
    venv "$D"
    [[ $SRC_ONLY == 1 ]] && continue
    "$CMAKE" -S "$D" -B "$D/build-park" -G Ninja "${CUDA[@]}" -DMAYA_ENABLE_CUDA=ON -DMAYA_BUILD_TESTS=OFF
    limited 3500M ninja -C "$D/build-park" -j 6 maya-ik2
    "$CMAKE" -S "$D/tools/vision" -B "$D/build-vision" -G Ninja "${CUDA[@]}" -DMAYA_VISION_CUDA=ON \
      -DLLAMA_DIR="$D/third_party/llama.cpp"
    limited 3500M ninja -C "$D/build-vision" -j 6 maya-vision
    ;;
  maya-nemochonk-tp)       # NemoChonk-Nano-95B-A7B
    D="$WT/maya-nemochonk-tp"
    checkout maya-nemochonk-tp "$D" a8b5b2d88a49959e4528883ea2f80e60a8e7a04e71ac5ce8abb26df8a77b71a8 \
      b29cad38d2dd507461e37f710c464f9b2525577be34a67cdf762404fd30d8b19
    venv "$D"
    [[ $SRC_ONLY == 1 ]] && continue
    "$CMAKE" -S "$D" -B "$D/build-tp" -G Ninja "${CUDA[@]}" -DMAYA_ENABLE_CUDA=ON -DMAYA_NEMOCHONK_ONLY=ON -DMAYA_BUILD_TESTS=OFF
    limited 9G ninja -C "$D/build-tp" -j 2 maya-nemochonk
    install -D "$D/build-tp/maya-nemochonk" "$WT/maya-nemochonk-slots/build-prod/maya-nemochonk"   # the config's "exe"
    ;;
  esac
done
