#!/usr/bin/env bash
# Checks the repo and, if installed, the engines. Changes nothing and never starts a scheduler.
#
#   verify.sh              --config, --manifest and --engines
#   verify.sh --config     config.yaml passes `scheduler.py --check`, and opencode.json lists the same models
#   verify.sh --manifest   every path in the engine configs comes from the manifest or from an engine
#   verify.sh --engines    the cloned engines have the pinned source trees
#   verify.sh --hash       sha256 of the downloaded models (reads everything from the SSD: do it on an idle machine)
set -uo pipefail

REPO="$(cd "$(dirname "$(readlink -f "$0")")/.." && pwd)"
PY="$HOME/anaconda3/bin/python3"; [[ -x $PY ]] || PY=python3
WT="$HOME/strata/wt"
fail=0
ok()  { printf '  ok    %s\n' "$*"; }
bad() { printf '  FAIL  %s\n' "$*"; fail=1; }
ARGS=("$@")
sel() {
  if [[ ${#ARGS[@]} -eq 0 ]]; then [[ $1 != hash ]]; return; fi
  local a; for a in "${ARGS[@]}"; do [[ $a == "--$1" ]] && return 0; done; return 1
}

if sel config; then
  echo "== config"
  out=$(cd "$REPO/orquestrator" && PYTHONDONTWRITEBYTECODE=1 HOME="$(mktemp -d)" "$PY" scheduler.py --config config.yaml --check 2>&1) \
    && ok "scheduler.py --check" || { bad "scheduler.py --check"; tail -5 <<<"$out"; }
  "$PY" -I - "$REPO" <<'PY' && ok "opencode.json lists the scheduler's models" || bad "opencode.json and config.yaml differ"
import json, sys, yaml
r = sys.argv[1]
a = json.load(open(f"{r}/opencode/opencode.json"))["provider"]["local"]["models"]
b = yaml.safe_load(open(f"{r}/orquestrator/config.yaml"))["models"]
sys.exit(sorted(a) != sorted(b))
PY
fi

if sel manifest; then
  echo "== manifest"
  "$PY" -I - "$REPO" <<'PY' && ok "every engine config path has a source" || bad "paths with no source (above)"
import json, pathlib, re, sys, yaml
repo = pathlib.Path(sys.argv[1])
m = yaml.safe_load((repo / "manifest/models.yaml").read_text())
known = {d[k] for d in m["downloads"] for k in ("dest", "also_at") if k in d}
known |= {d["path"] for d in m["derived"]} | {d["dest"] for d in m["small"]} | set(m["in_engine_git"]) | set(m["runtime_dirs"])
known |= {str(pathlib.PurePosixPath(p).parent) + "/." for p in known}      # model folders are fine as folders only
engine = re.compile(r"/strata/wt/[^/]+(/build-[a-z]+/.*)?$|/strata/wt/Maya-data/models$|/strata/models$|/strata/wt/maya-project/[^/]+\.log$")
lost = []
def walk(o, name):
    if isinstance(o, dict): [walk(v, name) for v in o.values()]
    elif isinstance(o, list): [walk(v, name) for v in o]
    elif isinstance(o, str) and o.startswith("/") and not o.startswith("/usr/") and not engine.search(o):
        p = pathlib.PurePosixPath(o)
        if not known & {o, o + "/.", *map(str, p.parents)}:                # declared, or inside something declared
            lost.append(f"  {name}: {o}")
for cfg in sorted((repo / "engine-configs").rglob("*.json")):
    walk(json.loads(cfg.read_text()), cfg.name)
if lost: print("\n".join(lost))
sys.exit(bool(lost))
PY
fi

if sel engines; then
  echo "== engines"
  while read -r dir tree; do
    [[ -e $WT/$dir/.git ]] || { echo "  -     $dir: not installed"; continue; }
    [[ $(git -C "$WT/$dir" rev-parse 'HEAD^{tree}') == "$tree" ]] && ok "$dir: source tree" || bad "$dir: not at the pinned source"
  done <<'TREES'
frittata-delta ae214277866af4065feea92ee8aa23e2486af437
strata-qwen4-perf 7558d54b3d2366d85ce7f6ba0ac91939318a1a98
maya-project 24bc4f0f365e2c4b67b0147143ee89c1d2f1f5c1e43a79e05a542a796ff1beb4
maya-nemochonk-tp b29cad38d2dd507461e37f710c464f9b2525577be34a67cdf762404fd30d8b19
TREES
fi

if sel hash; then
  echo "== model files"
  while IFS=$'\t' read -r sha dest; do
    [[ -e $dest ]] || { echo "  -     $dest: missing (fine if you deleted it after converting)"; continue; }
    [[ $(sha256sum "$dest" | cut -d' ' -f1) == "$sha" ]] && ok "$dest" || bad "$dest"
  done < <("$PY" -I -c 'import sys,yaml
for d in yaml.safe_load(open(sys.argv[1]))["downloads"]: print(d["sha256"], d["dest"], sep="\t")' "$REPO/manifest/models.yaml")
fi

echo; [[ $fail -eq 0 ]] && echo "verify: all good" || echo "verify: something failed"
exit $fail
