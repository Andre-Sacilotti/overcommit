#!/usr/bin/env bash
# Rewrites the placeholder home (/home/user) to your own $HOME in the tracked configs, scripts and docs.
#
# Engine configs and the scheduler config need absolute paths, so the repo ships with a placeholder. Run this once
# after cloning (install.sh does it for you). It changes tracked files: commit the result on a local branch if you
# want a clean tree.
set -euo pipefail

REPO="$(cd "$(dirname "$(readlink -f "$0")")/.." && pwd)"
PLACEHOLDER=/home/user
[[ $HOME != "$PLACEHOLDER" ]] || { echo "your home is already $PLACEHOLDER: nothing to do"; exit 0; }
[[ $HOME != *[\|\&\\\ ]* ]] || { echo "unsupported character in \$HOME: $HOME" >&2; exit 1; }

n=0
while IFS= read -r -d '' f; do
  sed -i "s|$PLACEHOLDER\b|$HOME|g" "$REPO/$f"
  n=$((n + 1))
done < <(git -C "$REPO" grep -Ilz "$PLACEHOLDER" -- . ':!scripts/localize.sh' ':!README.md')
echo "$n files now point to $HOME"
