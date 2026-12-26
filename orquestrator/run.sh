#!/usr/bin/env bash
# =============================================================================
# run.sh — sobe o agendador de modelos locais (orquestrator) em 127.0.0.1:8080
#
# Um unico modelo na GPU por vez: orchestrator / coder / researcher / planner.
# O agendador sobe e derruba os backends (strata serve, rustingstrata, llama serve)
# conforme o campo `model` dos pedidos. Politica e comandos: config.yaml.
#
# Uso:
#   ./run.sh                    # foreground; Ctrl+C derruba o backend e sai
#   ./run.sh --check            # valida a config e mostra os comandos, sem subir
#   PORT=8090 ./run.sh          # outra porta
#   CONFIG=/outro.yaml ./run.sh
#   nohup ./run.sh >/tmp/orquestrator.log 2>&1 &    # em background
#
# Estado: ~/.local/state/orquestrator/{events.jsonl,logs/<modelo>.log,backend.json}
#   curl -s localhost:8080/status | jq .            # modelo atual, filas, ultimas trocas
#   curl -s -XPOST localhost:8080/admin/load/coder  # pre-carrega um modelo
#   curl -s -XPOST localhost:8080/admin/stop        # descarrega (quando ocioso)
# =============================================================================
set -uo pipefail

here="$(cd "$(dirname "$(readlink -f "$0")")" && pwd)"
CONFIG="${CONFIG:-$here/config.yaml}"
PORT="${PORT:-}"

die() { printf 'erro: %s\n' "$*" >&2; exit 1; }

case "${1:-}" in
  -h|--help) awk 'NR>1 && /^#/ { sub(/^# ?/, ""); print; next } NR>1 { exit }' "$0"; exit 0 ;;
esac

[[ -f "$CONFIG" ]] || die "config nao encontrada: $CONFIG"
py="$(command -v python3)" || die "python3 nao encontrado"

if [[ "${1:-}" == "--check" || "${1:-}" == "-n" ]]; then
  exec "$py" "$here/scheduler.py" --config "$CONFIG" --check
fi

listen_port="${PORT:-$("$py" -c "import yaml,sys;print((yaml.safe_load(open(sys.argv[1])).get('listen') or {}).get('port',8080))" "$CONFIG")}"
if command -v ss >/dev/null 2>&1 && ss -ltn "sport = :$listen_port" 2>/dev/null | grep -q LISTEN; then
  die "a porta $listen_port ja esta em uso (outro strata/llama serve em :8080? pare-o antes)"
fi
if pgrep -f 'components/engine/.*/strata --serve' >/dev/null 2>&1; then
  printf 'aviso: ja existe um engine do Strata rodando e segurando VRAM:\n' >&2
  pgrep -af 'components/engine/.*/strata --serve' >&2
fi

printf 'config : %s\nURL    : http://127.0.0.1:%s   (OpenAI: /v1)\nCtrl+C para parar.\n\n' "$CONFIG" "$listen_port"
exec "$py" "$here/scheduler.py" --config "$CONFIG" ${PORT:+--port "$PORT"}
