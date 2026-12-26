#!/usr/bin/env bash
# Voxtral-Small-24B-2507 Q4_K_M + Kokoro-82M voice service (no systemd).
#
#   tools/voice-lab/voice-run.sh start|stop|restart|status|logs [N|-f] [--no-llm|--scheduler]
#
# Production defaults: gateway on 127.0.0.1:8998 (replaces PersonaPlex),
# Voxtral llama-server on 127.0.0.1:9000, Kokoro on 127.0.0.1:9001.
#
# --scheduler/--no-llm never touch the LLM lifecycle; the scheduler owns the
# swap. Without flags a manual `start` may ask the scheduler to stop an idle
# LLM (POST /admin/stop) when it is running, and an optional
# VOICE_RESTORE_MODEL=<id> makes a manual `stop` reload it.
#
# Optional config: ~/.config/voice-lab.env (or VOICE_LAB_ENV=...).
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
STATE_DIR="${XDG_STATE_HOME:-$HOME/.local/state}/orquestrator"
PID_FILE="${VOICE_PID_FILE:-$STATE_DIR/voice.pid}"
LOG_DIR="${VOICE_LOG_DIR:-$STATE_DIR/logs}"
ENV_FILE="${VOICE_LAB_ENV:-$HOME/.config/voice-lab.env}"
VENV="${VOICE_LAB_VENV:-$HOME/strata/services/voice-lab-venv}"
PY="$VENV/bin/python"
SCHED_URL="${VOICE_SCHED_URL:-http://127.0.0.1:8080}"

mkdir -p "$STATE_DIR" "$LOG_DIR"
if [[ -f "$ENV_FILE" ]]; then
  set -a
  # shellcheck disable=SC1090
  . "$ENV_FILE"
  set +a
fi

VOICE_PORT="${VOICE_PORT:-8998}"
VOXTRAL_PORT="${VOXTRAL_PORT:-9000}"
KOKORO_PORT="${KOKORO_PORT:-9001}"
HOST="${VOICE_HOST:-127.0.0.1}"
VOICE_LANGUAGE="${VOICE_LANGUAGE:-pt}"

# GPU profile: measured production profile uses both GPUs (LLM is stopped).
# For a single-GPU card set VOXTRAL_GPUS=0 VOXTRAL_NGL=24
# VOXTRAL_SPLIT_MODE= VOXTRAL_TENSOR_SPLIT= KOKORO_DEVICE=cpu KOKORO_GPU=.
VOXTRAL_GPUS="${VOXTRAL_GPUS:-${VOXTRAL_GPU:-0,1}}"
VOXTRAL_NGL="${VOXTRAL_NGL:-99}"
VOXTRAL_SPLIT_MODE="${VOXTRAL_SPLIT_MODE-layer}"       # layer|row (empty = llama default)
VOXTRAL_TENSOR_SPLIT="${VOXTRAL_TENSOR_SPLIT-0.45,0.55}" # e.g. 0.45,0.55
# 8192: four OpenDots tool rounds with ~6k-char results + the tool JSON need
# more than 4096 (measured 5217 tokens at round 3 with the old limit).
# 40k de contexto exige KV quantizado para caber nas duas 3060 (o f16 em 40k
# pediria ~6,3 GiB só de KV). q8_0 mantém a qualidade e deixa margem de VRAM.
VOXTRAL_CTX="${VOXTRAL_CTX:-40960}"
VOXTRAL_CTK="${VOXTRAL_CTK:-q8_0}"
VOXTRAL_CTV="${VOXTRAL_CTV:-q8_0}"
VOXTRAL_THREADS="${VOXTRAL_THREADS:-12}"
VOXTRAL_EXTRA_ARGS="${VOXTRAL_EXTRA_ARGS:-}"
KOKORO_DEVICE="${KOKORO_DEVICE:-cuda}"
KOKORO_GPU="${KOKORO_GPU-1}"                       # CUDA_VISIBLE_DEVICES for Kokoro (empty = inherit)
START_TIMEOUT="${VOICE_START_TIMEOUT:-240}"
STOP_TIMEOUT="${VOICE_STOP_TIMEOUT:-45}"
# Per-GPU minimum free VRAM. The measured 1-GPU profile needs 10.9 GB; the
# 2-GPU split needs roughly 8.5 GB per card. Override with VOICE_MIN_FREE_MIB.
if [[ -n "${VOICE_MIN_FREE_MIB:-}" ]]; then
  MIN_FREE_MIB="$VOICE_MIN_FREE_MIB"
elif [[ "$VOXTRAL_GPUS" == *,* ]]; then
  MIN_FREE_MIB=9000
else
  MIN_FREE_MIB=10200
fi
RESTORE_MODEL="${VOICE_RESTORE_MODEL:-}"

LLAMA_SERVER="${LLAMA_SERVER:-$HOME/strata/services/llama.cpp-voice/build/bin/llama-server}"
VOXTRAL_MODEL="${VOXTRAL_MODEL:-$HOME/strata/models/voxtral-small-24b-2507-q4km/mistralai_Voxtral-Small-24B-2507-Q4_K_M.gguf}"
VOXTRAL_MMPROJ="${VOXTRAL_MMPROJ:-$HOME/strata/models/voxtral-small-24b-2507-q4km/mmproj-mistralai_Voxtral-Small-24B-2507-f16.gguf}"
KOKORO_MODEL_DIR="${KOKORO_MODEL_DIR:-$HOME/strata/models/kokoro}"

VOXTRAL_PID="$STATE_DIR/voice-voxtral.pid"
KOKORO_PID="$STATE_DIR/voice-kokoro.pid"
GATEWAY_PID="$STATE_DIR/voice-gateway.pid"
VOXTRAL_LOG="$LOG_DIR/voice-voxtral.log"
KOKORO_LOG="$LOG_DIR/voice-kokoro.log"
GATEWAY_LOG="$LOG_DIR/voice-gateway.log"

usage() {
  cat <<EOF
uso: $0 {start|stop|restart|status|logs [N|-f]} [--no-llm|--scheduler]

  gateway  http://${HOST}:${VOICE_PORT}   (health /health)
  voxtral  http://${HOST}:${VOXTRAL_PORT} (interno)
  kokoro   http://${HOST}:${KOKORO_PORT}  (interno)

  perfil   GPUs ${VOXTRAL_GPUS}, -ngl ${VOXTRAL_NGL}, split '${VOXTRAL_SPLIT_MODE:-default}',
           tensor-split '${VOXTRAL_TENSOR_SPLIT:-auto}', Kokoro ${KOKORO_DEVICE}

  --no-llm     nao chama /admin/stop nem /admin/load (LLM gerenciado fora)
  --scheduler  modo do agendador (implica --no-llm; nunca toca no LLM)
EOF
}

NO_LLM=0
for arg in "$@"; do
  case "$arg" in
    --no-llm) NO_LLM=1 ;;
    --scheduler) NO_LLM=1 ;;
    -h|--help) usage; exit 0 ;;
  esac
done
POSITIONAL=()
for arg in "$@"; do
  case "$arg" in --no-llm|--scheduler) ;; *) POSITIONAL+=("$arg") ;; esac
done
set -- ${POSITIONAL[@]+"${POSITIONAL[@]}"}

case "$HOST" in
  127.0.0.1|localhost|::1) ;;
  *)
    if [[ "${VOICE_ALLOW_NON_LOOPBACK:-0}" != "1" ]]; then
      echo "ERRO: VOICE_HOST=$HOST nao e loopback; use VOICE_ALLOW_NON_LOOPBACK=1 para permitir." >&2
      exit 2
    fi
    ;;
esac

port_listening() {
  ss -ltn 2>/dev/null | awk '{print $4}' | grep -q ":$1$"
}

health_code() {
  curl -fsS -m 3 -o /dev/null -w "%{http_code}" "$1" 2>/dev/null || true
}

health_body() {
  curl -fsS -m 3 "$1" 2>/dev/null || true
}

port_pids() {
  ss -ltnp "sport = :$1" 2>/dev/null | grep -o 'pid=[0-9]*' | cut -d= -f2 | sort -u
}

gpu_free_mib() {
  nvidia-smi --query-gpu=memory.free --format=csv,noheader,nounits -i "$1" 2>/dev/null | tr -d ' ' || echo 0
}

gpu_used_mib() {
  nvidia-smi --query-gpu=memory.used --format=csv,noheader,nounits -i "$1" 2>/dev/null | tr -d ' ' || echo 0
}

gpu_list() {
  local IFS=','
  # shellcheck disable=SC2206
  local arr=($VOXTRAL_GPUS)
  printf '%s\n' "${arr[@]}"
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

pid_cmd() {
  ps -o args= -p "$1" 2>/dev/null || true
}

pid_has() {
  [[ "$(pid_cmd "$1")" == *"$2"* ]]
}

log_tail() {
  local f="$1" n="${2:-16}"
  [[ -f "$f" ]] && { echo "--- ultimas linhas de $f ---" >&2; tail -n "$n" "$f" >&2; }
}

wait_health() {
  local name="$1" url="$2" pid="$3" i code
  for i in $(seq 1 "$START_TIMEOUT"); do
    if [[ -n "$pid" ]] && ! kill -0 "$pid" 2>/dev/null; then
      echo "ERRO: $name morreu durante o startup." >&2
      return 1
    fi
    code="$(health_code "$url")"
    if [[ "$code" == "200" ]]; then
      echo "  $name pronto (${i}s)"
      return 0
    fi
    sleep 1
  done
  echo "ERRO: $name nao respondeu em ${START_TIMEOUT}s ($url)." >&2
  return 1
}

stop_pidfile() {
  local f="$1" name="$2" needle="$3" pid i
  if ! pid_alive "$f"; then
    rm -f "$f"
    return 0
  fi
  pid="$(cat "$f")"
  if ! pid_has "$pid" "$needle"; then
    echo "AVISO: $f aponta para pid $pid, que nao parece ser $name; removendo pidfile sem matar." >&2
    rm -f "$f"
    return 0
  fi
  echo "Parando $name (pid $pid)..."
  kill "$pid" 2>/dev/null || true
  for i in $(seq 1 "$((STOP_TIMEOUT * 2))"); do kill -0 "$pid" 2>/dev/null || break; sleep 0.5; done
  if kill -0 "$pid" 2>/dev/null; then
    echo "  $name nao encerrou em ${STOP_TIMEOUT}s; SIGKILL" >&2
    kill -9 "$pid" 2>/dev/null || true
    sleep 1
  fi
  rm -f "$f"
}

stop_port() {
  local name="$1" port="$2" needle="$3" pid i killed=0
  for pid in $(port_pids "$port"); do
    if pid_has "$pid" "$needle"; then
      echo "Limpando $name orfao na porta $port (pid $pid)..."
      kill "$pid" 2>/dev/null || true
      killed=1
      for i in $(seq 1 "$((STOP_TIMEOUT * 2))"); do kill -0 "$pid" 2>/dev/null || break; sleep 0.5; done
      if kill -0 "$pid" 2>/dev/null; then
        echo "  $name orfao nao encerrou; SIGKILL" >&2
        kill -9 "$pid" 2>/dev/null || true
      fi
    fi
  done
  if (( killed )); then sleep 1; fi
}

stop_service() {
  local name="$1" pidfile="$2" port="$3" needle="$4"
  stop_pidfile "$pidfile" "$name" "$needle"
  stop_port "$name" "$port" "$needle"
}

check_free_vram() {
  local g free total_free=0
  while IFS= read -r g; do
    free="$(gpu_free_mib "$g")"
    total_free=$((total_free + free))
    echo "GPU $g livre: ${free} MiB (minimo ${MIN_FREE_MIB} MiB)."
    if (( free < MIN_FREE_MIB )); then
      echo "ERRO: VRAM insuficiente na GPU $g. O LLM precisa estar parado (modo --scheduler)." >&2
      return 1
    fi
  done < <(gpu_list)
  echo "VRAM livre somada: ${total_free} MiB."
  return 0
}

sched_health() {
  curl -fsS -m 2 "$SCHED_URL/health" 2>/dev/null || true
}

sched_state() {
  local h; h="$(sched_health)"
  [[ -n "$h" ]] || return 1
  python3 -c 'import json,sys; d=json.load(sys.stdin); print(d.get("state",""), d.get("current") or "")' <<<"$h" 2>/dev/null
}

stop_llm_if_manual() {
  [[ "$NO_LLM" == "1" ]] && return 0
  local st current
  read -r st current <<<"$(sched_state)" || return 0
  [[ -z "${st:-}" ]] && return 0
  if [[ "$st" == "stopped" && -z "$current" ]]; then
    return 0
  fi
  echo "Parando o LLM do scheduler (state=$st current=${current:-none}) para liberar VRAM..."
  curl -fsS -m 5 -X POST "$SCHED_URL/admin/stop" >/dev/null || {
    echo "ERRO: nao consegui pedir /admin/stop ao scheduler." >&2; return 1; }
  local i
  for i in $(seq 1 180); do
    read -r st current <<<"$(sched_state)" || return 1
    if [[ "$st" == "stopped" && -z "$current" ]]; then
      echo "  LLM parado (${i}s)."
      return 0
    fi
    sleep 1
  done
  echo "ERRO: o LLM nao parou em 180s." >&2
  return 1
}

restore_llm_if_manual() {
  [[ "$NO_LLM" == "1" || -z "$RESTORE_MODEL" ]] && return 0
  echo "Recarregando LLM $RESTORE_MODEL (VOICE_RESTORE_MODEL)..."
  curl -fsS -m 600 -X POST "$SCHED_URL/admin/load/$RESTORE_MODEL" >/dev/null || {
    echo "AVISO: falha ao recarregar $RESTORE_MODEL." >&2; return 1; }
}

start_kokoro() {
  if [[ "$(health_code "http://${HOST}:${KOKORO_PORT}/health")" == "200" ]]; then
    echo "Kokoro ja esta rodando na porta $KOKORO_PORT (nao vou reiniciar)."
    return 0
  fi
  if port_listening "$KOKORO_PORT"; then
    if port_pids "$KOKORO_PORT" | while read -r p; do pid_has "$p" "kokoro_server.py" || exit 1; done; then
      echo "Kokoro proprio sem health; reiniciando..."
      stop_service "Kokoro" "$KOKORO_PID" "$KOKORO_PORT" "kokoro_server.py"
    else
      echo "ERRO: porta $KOKORO_PORT ocupada por outro processo." >&2
      return 1
    fi
  fi
  echo "Iniciando Kokoro-82M ($KOKORO_DEVICE, porta $KOKORO_PORT)..."
  local -a kenv=(KOKORO_PORT="$KOKORO_PORT" KOKORO_DEVICE="$KOKORO_DEVICE" KOKORO_MODEL_DIR="$KOKORO_MODEL_DIR")
  [[ -n "$KOKORO_GPU" ]] && kenv+=(CUDA_VISIBLE_DEVICES="$KOKORO_GPU")
  env "${kenv[@]}" setsid "$PY" "$ROOT/kokoro_server.py" >>"$KOKORO_LOG" 2>&1 < /dev/null &
  echo "$!" >"$KOKORO_PID"
  wait_health "Kokoro" "http://${HOST}:${KOKORO_PORT}/health" "$(cat "$KOKORO_PID")" || {
    log_tail "$KOKORO_LOG"; return 1; }
}

start_voxtral() {
  if [[ "$(health_code "http://${HOST}:${VOXTRAL_PORT}/health")" == "200" ]]; then
    echo "Voxtral ja esta rodando na porta $VOXTRAL_PORT (nao vou reiniciar)."
    return 0
  fi
  if port_listening "$VOXTRAL_PORT"; then
    if port_pids "$VOXTRAL_PORT" | while read -r p; do pid_has "$p" "llama-server" || exit 1; done; then
      echo "llama-server proprio sem health; reiniciando..."
      stop_service "Voxtral" "$VOXTRAL_PID" "$VOXTRAL_PORT" "llama-server"
    else
      echo "ERRO: porta $VOXTRAL_PORT ocupada por outro processo." >&2
      return 1
    fi
  fi
  [[ -x "$LLAMA_SERVER" ]] || { echo "ERRO: llama-server nao encontrado: $LLAMA_SERVER" >&2; return 1; }
  [[ -f "$VOXTRAL_MODEL" ]] || { echo "ERRO: modelo Voxtral nao encontrado: $VOXTRAL_MODEL" >&2; return 1; }
  [[ -f "$VOXTRAL_MMPROJ" ]] || { echo "ERRO: mmproj nao encontrado: $VOXTRAL_MMPROJ" >&2; return 1; }
  check_free_vram || return 1

  echo "Iniciando Voxtral Q4_K_M (GPUs $VOXTRAL_GPUS, -ngl $VOXTRAL_NGL, ctx $VOXTRAL_CTX, porta $VOXTRAL_PORT)..."
  local -a args=(
    -m "$VOXTRAL_MODEL" --mmproj "$VOXTRAL_MMPROJ" --mmproj-offload
    -ngl "$VOXTRAL_NGL" -c "$VOXTRAL_CTX" -np 1 -t "$VOXTRAL_THREADS" -tb "$VOXTRAL_THREADS"
    -ctk "$VOXTRAL_CTK" -ctv "$VOXTRAL_CTV" -fa on --jinja --host "$HOST" --port "$VOXTRAL_PORT"
  )
  [[ -n "$VOXTRAL_SPLIT_MODE" ]] && args+=(-sm "$VOXTRAL_SPLIT_MODE")
  [[ -n "$VOXTRAL_TENSOR_SPLIT" ]] && args+=(--tensor-split "$VOXTRAL_TENSOR_SPLIT")
  if [[ -n "$VOXTRAL_EXTRA_ARGS" ]]; then
    # shellcheck disable=SC2206
    local extra=($VOXTRAL_EXTRA_ARGS)
    args+=("${extra[@]}")
  fi
  CUDA_VISIBLE_DEVICES="$VOXTRAL_GPUS" \
    setsid "$LLAMA_SERVER" "${args[@]}" >>"$VOXTRAL_LOG" 2>&1 < /dev/null &
  echo "$!" >"$VOXTRAL_PID"
  wait_health "Voxtral" "http://${HOST}:${VOXTRAL_PORT}/health" "$(cat "$VOXTRAL_PID")" || {
    log_tail "$VOXTRAL_LOG" 40; return 1; }
}

start_gateway() {
  if [[ "$(health_code "http://${HOST}:${VOICE_PORT}/health")" == "200" ]]; then
    echo "Gateway ja esta rodando na porta $VOICE_PORT."
    return 0
  fi
  if port_listening "$VOICE_PORT"; then
    if port_pids "$VOICE_PORT" | while read -r p; do pid_has "$p" "voice_gateway.py" || exit 1; done; then
      echo "Gateway proprio sem health; reiniciando..."
      stop_service "gateway" "$GATEWAY_PID" "$VOICE_PORT" "voice_gateway.py"
    else
      echo "ERRO: porta $VOICE_PORT ocupada por outro processo (PersonaPlex ainda rodando?)." >&2
      return 1
    fi
  fi
  echo "Iniciando gateway de voz na porta $VOICE_PORT..."
  VOICE_PORT="$VOICE_PORT" VOICE_HOST="$HOST" VOICE_LANGUAGE="$VOICE_LANGUAGE" \
  VOXTRAL_URL="http://${HOST}:${VOXTRAL_PORT}" KOKORO_URL="http://${HOST}:${KOKORO_PORT}" \
    setsid "$PY" "$ROOT/voice_gateway.py" >>"$GATEWAY_LOG" 2>&1 < /dev/null &
  echo "$!" >"$GATEWAY_PID"
  echo "$!" >"$PID_FILE"
  wait_health "gateway" "http://${HOST}:${VOICE_PORT}/health" "$(cat "$GATEWAY_PID")" || {
    log_tail "$GATEWAY_LOG"; return 1; }
}

cmd_start() {
  if pid_alive "$PID_FILE" && [[ "$(health_code "http://${HOST}:${VOICE_PORT}/health")" == "200" ]]; then
    echo "voice-lab ja esta rodando (pid $(cat "$PID_FILE"), porta $VOICE_PORT)."
    return 0
  fi
  # Recover a live gateway whose pidfile was lost.
  if [[ "$(health_code "http://${HOST}:${VOICE_PORT}/health")" == "200" ]] && port_listening "$VOICE_PORT"; then
    local p; p="$(port_pids "$VOICE_PORT")"; p="${p%%$'\n'*}"
    if [[ -n "$p" ]] && pid_has "$p" "voice_gateway.py"; then
      echo "$p" >"$PID_FILE"
      echo "voice-lab ja esta rodando (gateway pid $p; pidfile recuperado)."
      return 0
    fi
  fi
  if port_listening "$VOICE_PORT" && ! port_pids "$VOICE_PORT" | while read -r p; do pid_has "$p" "voice_gateway.py" || exit 1; done; then
    echo "ERRO: porta $VOICE_PORT ja esta em uso por outro processo." >&2
    return 1
  fi
  stop_llm_if_manual || return 1
  start_kokoro || return 1
  start_voxtral || { stop_service "Kokoro" "$KOKORO_PID" "$KOKORO_PORT" "kokoro_server.py"; return 1; }
  start_gateway || {
    stop_service "gateway" "$GATEWAY_PID" "$VOICE_PORT" "voice_gateway.py"
    rm -f "$PID_FILE"
    stop_service "Voxtral" "$VOXTRAL_PID" "$VOXTRAL_PORT" "llama-server"
    stop_service "Kokoro" "$KOKORO_PID" "$KOKORO_PORT" "kokoro_server.py"
    return 1
  }
  echo "OK: voz em http://${HOST}:${VOICE_PORT} (gateway) - Voxtral :${VOXTRAL_PORT}, Kokoro :${KOKORO_PORT}"
  while IFS= read -r g; do
    echo "VRAM GPU $g: $(gpu_used_mib "$g") MiB usados / $(gpu_free_mib "$g") MiB livres"
  done < <(gpu_list)
  echo "logs: $GATEWAY_LOG $VOXTRAL_LOG $KOKORO_LOG"
}

cmd_stop() {
  stop_service "gateway" "$GATEWAY_PID" "$VOICE_PORT" "voice_gateway.py"
  rm -f "$PID_FILE"
  stop_service "Voxtral" "$VOXTRAL_PID" "$VOXTRAL_PORT" "llama-server"
  stop_service "Kokoro" "$KOKORO_PID" "$KOKORO_PORT" "kokoro_server.py"

  # Report/fail if a foreign process still owns one of our ports.
  local g rc=0
  for port in "$VOICE_PORT" "$VOXTRAL_PORT" "$KOKORO_PORT"; do
    if port_listening "$port"; then
      echo "AVISO: porta $port continua ocupada por outro processo." >&2
      rc=1
    fi
  done
  while IFS= read -r g; do
    echo "GPU $g: $(gpu_used_mib "$g") MiB usados / $(gpu_free_mib "$g") MiB livres."
  done < <(gpu_list)
  echo "Parado."
  restore_llm_if_manual || true
  return "$rc"
}

cmd_status() {
  local g code body
  if pid_alive "$PID_FILE"; then
    echo "voice-lab: running pid=$(cat "$PID_FILE") url=http://${HOST}:${VOICE_PORT}"
  else
    echo "voice-lab: stopped (sem gateway ativo)"
  fi
  code="$(health_code "http://${HOST}:${VOICE_PORT}/health")"
  echo "health gateway: ${code:-000} http://${HOST}:${VOICE_PORT}/health"
  body="$(health_body "http://${HOST}:${VOICE_PORT}/health")"
  if [[ -n "$body" ]]; then
    echo "$body" | python3 -c 'import json,sys
try:
    d=json.load(sys.stdin)
except Exception:
    raise SystemExit(0)
print("  status=%s backend=%s mode=%s busy=%s" % (d.get("status"), d.get("backend"), d.get("mode"), d.get("busy")))
for name in ("voxtral","kokoro"):
    x=d.get(name) or {}
    print("  %s: ok=%s status=%s %s" % (name, x.get("ok"), x.get("status"), x.get("url","")))
' 2>/dev/null || true
  fi
  echo "health voxtral: $(health_code "http://${HOST}:${VOXTRAL_PORT}/health") http://${HOST}:${VOXTRAL_PORT}/health"
  echo "health kokoro:  $(health_code "http://${HOST}:${KOKORO_PORT}/health") http://${HOST}:${KOKORO_PORT}/health"
  while IFS= read -r g; do
    echo "GPU $g: $(gpu_used_mib "$g") MiB usados / $(gpu_free_mib "$g") MiB livres"
  done < <(gpu_list)
  for f in "$GATEWAY_PID" "$VOXTRAL_PID" "$KOKORO_PID"; do
    if [[ -f "$f" ]]; then echo "$(basename "$f"): pid $(cat "$f")"; fi
  done
}

cmd_logs() {
  local arg="${1:-80}"
  if [[ "$arg" == "-f" ]]; then
    tail -n 40 -F "$GATEWAY_LOG" "$VOXTRAL_LOG" "$KOKORO_LOG" 2>/dev/null
  else
    echo "=== gateway ==="; tail -n "$arg" "$GATEWAY_LOG" 2>/dev/null || true
    echo "=== voxtral ==="; tail -n "$arg" "$VOXTRAL_LOG" 2>/dev/null || true
    echo "=== kokoro ==="; tail -n "$arg" "$KOKORO_LOG" 2>/dev/null || true
  fi
}

case "${1:-status}" in
  start) cmd_start ;;
  stop) cmd_stop ;;
  restart) cmd_stop || true; cmd_start ;;
  status) cmd_status ;;
  logs) shift; cmd_logs "$@" ;;
  *) usage >&2; exit 2 ;;
esac
