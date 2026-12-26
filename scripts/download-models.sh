#!/usr/bin/env bash
# Baixa os arquivos de manifest/models.yaml (seção downloads) na revisão fixada e confere tamanho e sha256.
# Pula o que já existe com o tamanho certo. Precisa de ~190 GB livres (o GGUF de origem do Cyber
# pode ser apagado depois do derive-artifacts.sh).
#
#   download-models.sh            todos
#   download-models.sh inkling    só os que têm "inkling" no destino (filtro por substring, sem maiúsculas)
#
# Usa curl contra https://huggingface.co/<repo>/resolve/<revisão>/<arquivo>; se o repo pedir login, exporte HF_TOKEN.
set -euo pipefail

REPO="$(cd "$(dirname "$(readlink -f "$0")")/.." && pwd)"
PY=/home/user/anaconda3/bin/python3
FILTER="${1:-}"

"$PY" -I - "$REPO/manifest/models.yaml" <<'EOF' |
import yaml, sys
for d in yaml.safe_load(open(sys.argv[1]))["downloads"]:
    print("\t".join([d["repo"], d["revision"], d["file"], str(d["size"]), d["sha256"], d["dest"], d.get("also_at", "")]))
EOF
while IFS=$'\t' read -r repo rev file size sha dest also; do
  [[ -z $FILTER || ${dest,,} == *"${FILTER,,}"* ]] || continue
  if [[ -f $dest && $(stat -c %s "$dest") == "$size" ]]; then
    echo "já existe: $dest"
  else
    mkdir -p "$(dirname "$dest")"
    echo "baixando $repo@${rev:0:8} $file"
    auth=(); [[ -n ${HF_TOKEN:-} ]] && auth=(-H "Authorization: Bearer $HF_TOKEN")
    curl -fL --progress-bar --retry 5 -C - "${auth[@]}" -o "$dest.part" "https://huggingface.co/$repo/resolve/$rev/$file"
    got=$(sha256sum "$dest.part" | cut -d' ' -f1)
    [[ $got == "$sha" ]] || { echo "sha256 não bate em $dest.part: $got (esperado $sha)" >&2; exit 1; }
    mv "$dest.part" "$dest"
  fi
  if [[ -n $also && ! -e $also ]]; then mkdir -p "$(dirname "$also")"; ln "$dest" "$also"; fi
done
