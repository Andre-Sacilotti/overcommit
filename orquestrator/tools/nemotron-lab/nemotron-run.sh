#!/usr/bin/env bash
# NemotronLabs VoiceChat 11B (llama-voicechat --serve) + HTTP wrapper.
#
#   tools/nemotron-lab/nemotron-run.sh start|stop|restart|status|logs [N|-f] [--scheduler|--no-llm]
#
# Test port: 127.0.0.1:8996.  8997 is already used by tools/voice-lab's gateway
# on this box, so the default here is 8996; override with NEMOTRON_PORT.
#
# This script never touches the scheduler's chat LLM (no /admin/stop, no
# /admin/load) and never touches PersonaPlex/Voxtral/Kokoro.  --scheduler and
# --no-llm are explicit declarations of that ownership split; --scheduler also
# skips the free-VRAM preflight because the scheduler is expected to have
# released VRAM before starting this backend.
#
# Optional config: ~/.config/nemotron-lab.env (or NEMOTRON_ENV=...).
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
STATE_DIR="${XDG_STATE_HOME:-$HOME/.local/state}/orquestrator"
PID_FILE="${NEMOTRON_PID_FILE:-$STATE_DIR/nemotron.pid}"
LOG_DIR="${NEMOTRON_LOG_DIR:-$STATE_DIR/logs}"
ENV_FILE="${NEMOTRON_ENV:-$HOME/.config/nemotron-lab.env}"
PY="${NEMOTRON_PYTHON:-python3}"
SCHED_URL="${NEMOTRON_SCHED_URL:-http://127.0.0.1:8080}"

mkdir -p "$STATE_DIR" "$LOG_DIR" "$STATE_DIR/nemotron"
if [[ -f "$ENV_FILE" ]]; then
  set -a
  # shellcheck disable=SC1090
  . "$ENV_FILE"
  set +a
fi

HOST="${NEMOTRON_HOST:-127.0.0.1}"
PORT="${NEMOTRON_PORT:-8997}"
GPU="${NEMOTRON_GPU:-0}"
MIN_FREE_MIB="${NEMOTRON_MIN_FREE_MIB:-8000}"
START_TIMEOUT="${NEMOTRON_START_TIMEOUT:-900}"
STOP_TIMEOUT="${NEMOTRON_STOP_TIMEOUT:-30}"

BIN="${NEMOTRON_BIN:-$HOME/strata/services/llama-voicechat.cpp/build/bin/llama-voicechat}"
MODEL_DIR="${NEMOTRON_MODEL_DIR:-$HOME/strata/models/nemotron-voicechat-11b-gguf/llamacpp}"
MODEL="${NEMOTRON_MODEL:-$MODEL_DIR/nemotron_voicechat_11b-stt-llm-Q4_0.gguf}"
MMPROJ="${NEMOTRON_MMPROJ:-$MODEL_DIR/mmproj-voicechat-perception-Q4_0.gguf}"
TTS="${NEMOTRON_TTS:-$MODEL_DIR/voicechat-tts-Q4_0.gguf}"
SERVER_LOG="$LOG_DIR/nemotron-server.log"
CHILD_LOG="$LOG_DIR/nemotron-child.log"

usage() {
  cat <<EOF
uso: $0 {start|stop|restart|status|logs [N|-f]} [--scheduler|--no-llm]

  wrapper  http://${HOST}:${PORT}   (health /health, turn /v1/voice/turn)
  modelo   ${MODEL_DIR}
  binario  ${BIN}
  GPU      ${GPU} (device ${NEMOTRON_DEVICE:-CUDA0}, -ngl ${NEMOTRON_NGL:-99})

  --scheduler  modo agendador: nao toca no LLM do scheduler e pula o preflight
               de VRAM (o scheduler libera a GPU antes de subir este backend).
  --no-llm     nao chama /admin/stop nem /admin/load no scheduler (o dono do
               LLM e o scheduler).  Nao desliga o VoiceChat em si.
EOF
}

SCHED_MODE=0
POSITIONAL=()
for arg in "$@"; do
  case "$arg" in
    --scheduler) SCHED_MODE=1 ;;
    --no-llm)    SCHED_MODE=1 ;;
    -h|--help)   usage; exit 0 ;;
    *)           POSITIONAL+=("$arg") ;;
  esac
done
set -- ${POSITIONAL[@]+"${POSITIONAL[@]}"}
CMD="${1:-}"

port_listening() {
  ss -ltn 2>/dev/null | awk '{print $4}' | grep -q ":$1$"
}

port_pids() {
  ss -ltnp "sport = :$1" 2>/dev/null | grep -o 'pid=[0-9]*' | cut -d= -f2 | sort -u
}

health_body() {
  curl -fsS -m 3 "http://${HOST}:${PORT}/health" 2>/dev/null || true
}

health_ready() {
  health_body | "$PY" -c 'import json,sys
try:
    d=json.load(sys.stdin)
except Exception:
    print("no"); raise SystemExit(0)
print("yes" if d.get("ready") else ("loading" if d.get("ok") or d.get("pid") else "no"))' 2>/dev/null || echo no
}

pid_alive() {
  local f="$1"
  [[ -f "$f" ]] || return 1
  local p; p="$(cat "$f" 2>/dev/null || true)"
  [[ "$p" =~ ^[0-9]+$ ]] || return 1
  [[ -d "/proc/$p" ]] || return 1
  local st; st="$(ps -o stat= -p "$p" 2>/dev/null | tr -d ' ')"
  [[ -n "$st" && "$st" != Z* ]]
}

pid_has() {
  [[ "$(ps -o args= -p "$1" 2>/dev/null)" == *"$2"* ]]
}

gpu_free_mib() {
  nvidia-smi --query-gpu=memory.free --format=csv,noheader,nounits -i "$1" 2>/dev/null | tr -d ' ' || echo 0
}

gpu_used_mib() {
  nvidia-smi --query-gpu=memory.used --format=csv,noheader,nounits -i "$1" 2>/dev/null | tr -d ' ' || echo 0
}

log_tail() {
  local n="${1:-20}"
  echo "--- $SERVER_LOG ---" >&2; tail -n "$n" "$SERVER_LOG" 2>/dev/null >&2 || true
  echo "--- $CHILD_LOG ---" >&2; tail -n "$n" "$CHILD_LOG" 2>/dev/null >&2 || true
}

wait_ready() {
  local i st
  for i in $(seq 1 "$START_TIMEOUT"); do
    if pid_alive "$PID_FILE" && ! kill -0 "$(cat "$PID_FILE")" 2>/dev/null; then
      echo "ERRO: wrapper morreu durante o startup." >&2
      return 1
    fi
    st="$(health_ready)"
    if [[ "$st" == "yes" ]]; then
      echo "  pronto (${i}s)"
      return 0
    fi
    if (( i % 30 == 0 )); then
      echo "  carregando... ${i}s ($(gpu_used_mib "$GPU") MiB usados na GPU $GPU)"
    fi
    sleep 1
  done
  echo "ERRO: backend nao ficou pronto em ${START_TIMEOUT}s." >&2
  return 1
}

stop_pidfile() {
  local pid i
  if ! pid_alive "$PID_FILE"; then
    rm -f "$PID_FILE"
    return 0
  fi
  pid="$(cat "$PID_FILE")"
  if ! pid_has "$pid" "nemotron_server.py"; then
    echo "AVISO: $PID_FILE aponta para pid $pid, que nao parece ser nemotron_server.py; removendo sem matar." >&2
    rm -f "$PID_FILE"
    return 0
  fi
  echo "Parando nemotron (wrapper pid $pid)..."
  kill -TERM "$pid" 2>/dev/null || true
  for i in $(seq 1 "$((STOP_TIMEOUT * 2))"); do
    kill -0 "$pid" 2>/dev/null || break
    sleep 0.5
  done
  if kill -0 "$pid" 2>/dev/null; then
    echo "  nao encerrou em ${STOP_TIMEOUT}s; SIGKILL" >&2
    kill -9 "$pid" 2>/dev/null || true
  fi
  rm -f "$PID_FILE"
}

orphan_pids() {
  local p
  for p in $(port_pids "$PORT"); do
    pid_has "$p" "nemotron_server.py" && echo "$p"
    pid_has "$p" "llama-voicechat" && echo "$p"
  done
  # child orphaned by a SIGKILLed wrapper: only this model's path, never a
  # different llama-voicechat the user may be running.
  pgrep -f "llama-voicechat.*nemotron-voicechat-11b-gguf" 2>/dev/null || true
}

cmd_start() {
  if pid_alive "$PID_FILE"; then
    echo "nemotron ja esta rodando (pid $(cat "$PID_FILE"), porta $PORT, health=$(health_ready)); nao vou reiniciar."
    return 0
  fi
  if port_listening "$PORT"; then
    if [[ -n "$(orphan_pids)" ]]; then
      echo "Limpando processo proprio sem health na porta $PORT..."
      for p in $(orphan_pids); do kill "$p" 2>/dev/null || true; done
      sleep 2
    else
      echo "ERRO: porta $PORT ocupada por outro processo (nao vou mexer)." >&2
      ss -ltnp "sport = :$PORT" >&2 || true
      return 1
    fi
  fi

  [[ -x "$BIN" ]] || { echo "ERRO: binario nao encontrado: $BIN (rode o build CUDA)" >&2; return 1; }
  for f in "$MODEL" "$MMPROJ" "$TTS" "${MODEL%.gguf}-function-head.gguf"; do
    [[ -f "$f" ]] || { echo "ERRO: arquivo do modelo ausente: $f" >&2; return 1; }
  done

  local free
  free="$(gpu_free_mib "$GPU")"
  if [[ "$SCHED_MODE" == "1" ]]; then
    echo "Modo scheduler: sem preflight de VRAM (GPU $GPU livre: ${free} MiB)."
  elif (( free < MIN_FREE_MIB )); then
    echo "AVISO: GPU $GPU tem ${free} MiB livres (< ${MIN_FREE_MIB} MiB)." >&2
    echo "       Vou subir com offload parcial (-ngl ${NEMOTRON_NGL:-99}); reduza NEMOTRON_NGL se der OOM." >&2
  else
    echo "GPU $GPU livre: ${free} MiB."
  fi
  echo "RAM disponivel: $(awk '/MemAvailable/{printf "%d MiB", $2/1024}' /proc/meminfo)"

  echo "Iniciando Nemotron VoiceChat 11B em http://${HOST}:${PORT} ..."
  NEMOTRON_PORT="$PORT" NEMOTRON_HOST="$HOST" \
    setsid "$PY" "$ROOT/nemotron_server.py" --host "$HOST" --port "$PORT" >>"$SERVER_LOG" 2>&1 < /dev/null &
  echo "$!" >"$PID_FILE"
  wait_ready || { log_tail 40; stop_pidfile; return 1; }
  echo "OK: $(health_body)"
  echo "GPU $GPU: $(gpu_used_mib "$GPU") MiB usados / $(gpu_free_mib "$GPU") MiB livres"
  echo "logs: $SERVER_LOG , $CHILD_LOG"
}

cmd_stop() {
  stop_pidfile
  # only kill orphans that are ours by cmdline
  local p
  for p in $(port_pids "$PORT"); do
    if pid_has "$p" "llama-voicechat" || pid_has "$p" "nemotron_server.py"; then
      echo "Encerrando processo orfao na porta $PORT (pid $p)..."
      kill "$p" 2>/dev/null || true
      sleep 1
      kill -9 "$p" 2>/dev/null || true
    fi
  done
  if port_listening "$PORT"; then
    echo "ERRO: porta $PORT ainda ocupada por processo alheio." >&2
    return 1
  fi
  echo "nemotron parado."
}

cmd_status() {
  local st
  st="$(health_body)"
  if [[ -z "$st" ]]; then
    echo "nemotron: parado (porta $PORT)."
    if pid_alive "$PID_FILE"; then echo "  pidfile: $(cat "$PID_FILE") (processo sem health)"; fi
    return 0
  fi
  echo "$st" | "$PY" -m json.tool
  echo "GPU $GPU: $(gpu_used_mib "$GPU") MiB usados / $(gpu_free_mib "$GPU") MiB livres"
  if pid_alive "$PID_FILE"; then
    echo "wrapper pid: $(cat "$PID_FILE")"
  fi
}

cmd_logs() {
  local mode="${1:-40}"
  echo "=== $SERVER_LOG ==="
  if [[ "$mode" == "-f" ]]; then
    touch "$CHILD_LOG"
    tail -n 20 -f "$SERVER_LOG" "$CHILD_LOG"
  else
    tail -n "$mode" "$SERVER_LOG" 2>/dev/null || true
    echo "=== $CHILD_LOG ==="
    tail -n "$mode" "$CHILD_LOG" 2>/dev/null || true
  fi
}

case "$CMD" in
  start)   cmd_start ;;
  stop)    cmd_stop ;;
  restart) cmd_stop; cmd_start ;;
  status)  cmd_status ;;
  logs)    shift || true; cmd_logs "${1:-40}" ;;
  *)       usage; exit 2 ;;
esac
