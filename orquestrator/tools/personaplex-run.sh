#!/usr/bin/env bash
# PersonaPlex 7B 4-bit NF4 local full-duplex voice service (GPU 1, no systemd).
#
#   tools/personaplex-run.sh start|stop|restart|status|logs [N|-f] [--no-llm|--scheduler]
#
# The scheduler owns both GPUs for the LLM. `start` stops the current LLM
# (POST /admin/stop) and waits for the VRAM; `stop` brings the LLM back
# (POST /admin/load/${PERSONAPLEX_RESTORE_MODEL:-orchestrator}).
# Set PERSONAPLEX_NO_RESTORE=1 to leave the LLM unloaded on stop.
#
#   --no-llm     nao chama /admin/stop nem /admin/load; o LLM e gerenciado
#                por quem chamou (usado pelo scheduler).
#   --scheduler  modo do scheduler: equivale a --no-llm, sem restaurar o LLM
#                em falha, e deixa o swap exclusivo com o agendador.
#
# Optional config: ~/.config/personaplex.env (or PERSONAPLEX_ENV=...).
set -euo pipefail

ROOT="${PERSONAPLEX_ROOT:-$HOME/strata/services/personaplex-src}"
VENV="${PERSONAPLEX_VENV:-$HOME/strata/services/personaplex-venv}"
MODEL_DIR="${PERSONAPLEX_MODEL_DIR:-$HOME/strata/models/personaplex-4bit}"
UI_DIR="${PERSONAPLEX_UI_DIR:-$HOME/strata/services/personaplex-ui}"
STATE_DIR="${XDG_STATE_HOME:-$HOME/.local/state}/orquestrator"
PID_FILE="$STATE_DIR/personaplex.pid"
LOG_DIR="$STATE_DIR/logs"
LOG_FILE="$LOG_DIR/personaplex.log"
ENV_FILE="${PERSONAPLEX_ENV:-$HOME/.config/personaplex.env}"
HEALTH_URL="${PERSONAPLEX_HEALTH_URL:-http://127.0.0.1:8998/}"
SCHED_URL="${PERSONAPLEX_SCHED_URL:-http://127.0.0.1:8080}"
VENV_PY="$VENV/bin/python"

mkdir -p "$STATE_DIR" "$LOG_DIR"

if [[ -f "$ENV_FILE" ]]; then
  set -a
  # shellcheck disable=SC1090
  . "$ENV_FILE"
  set +a
fi

PORT="${PERSONAPLEX_PORT:-8998}"
HOST="${PERSONAPLEX_HOST:-127.0.0.1}"
GPU="${PERSONAPLEX_GPU:-1}"
CONTEXT="${PERSONAPLEX_CONTEXT:-2048}"
NUM_CODEBOOKS="${PERSONAPLEX_NUM_CODEBOOKS:-8}"
RESTORE_MODEL="${PERSONAPLEX_RESTORE_MODEL:-orchestrator}"
MIN_FREE_MIB="${PERSONAPLEX_MIN_FREE_MIB:-11000}"
START_TIMEOUT="${PERSONAPLEX_START_TIMEOUT:-240}"

NO_LLM="${PERSONAPLEX_NO_LLM:-0}"
SCHEDULER_MODE=0

usage() {
  cat <<EOF
uso: $0 {start|stop|restart|status|logs [N|-f]} [--no-llm|--scheduler]

  --no-llm     nao chama /admin/stop nem /admin/load (LLM gerenciado fora)
  --scheduler  modo do agendador (implica --no-llm e nao restaura o LLM)

Sem flags o comportamento manual e o mesmo de antes: start para o LLM e stop
recarrega o ${RESTORE_MODEL}.
EOF
}

ARGS=()
for arg in "$@"; do
  case "$arg" in
    --no-llm) NO_LLM=1 ;;
    --scheduler) SCHEDULER_MODE=1; NO_LLM=1 ;;
    -h|--help) usage; exit 0 ;;
    *) ARGS+=("$arg") ;;
  esac
done
set -- ${ARGS[@]+"${ARGS[@]}"}
if [[ "$NO_LLM" == "1" ]]; then
  export PERSONAPLEX_NO_LLM=1
fi
if [[ "$SCHEDULER_MODE" == "1" ]]; then
  export PERSONAPLEX_NO_RESTORE=1
fi

gpu_free_mib() {
  nvidia-smi --query-gpu=memory.free --format=csv,noheader,nounits -i "$GPU" 2>/dev/null | tr -d ' ' || echo 0
}

gpu_used_mib() {
  nvidia-smi --query-gpu=memory.used --format=csv,noheader,nounits -i "$GPU" 2>/dev/null | tr -d ' ' || echo 0
}

sched_json() {
  curl -fsS -m 3 "$SCHED_URL/status" 2>/dev/null || true
}

sched_field() {
  local field="$1" body
  body="$(sched_json)"
  [[ -n "$body" ]] || { echo ""; return 0; }
  python3 -c 'import json,sys; d=json.load(sys.stdin); v=d.get(sys.argv[1]); print("" if v is None else v)' "$field" <<<"$body" 2>/dev/null || true
}

health() {
  curl -fsS -m 3 -o /dev/null -w "%{http_code}" "$HEALTH_URL" 2>/dev/null || true
}

is_running() {
  [[ -f "$PID_FILE" ]] || return 1
  local pid
  pid="$(cat "$PID_FILE" 2>/dev/null || true)"
  [[ -n "$pid" ]] && kill -0 "$pid" 2>/dev/null
}

sched_stop_llm() {
  local body state current i
  if [[ "$NO_LLM" == "1" ]]; then
    echo "--no-llm: nao vou parar o LLM (quem chamou gerencia o agendador)."
    return 0
  fi
  body="$(sched_json)"
  if [[ -z "$body" ]]; then
    echo "AVISO: scheduler não respondeu em $SCHED_URL; seguindo só com a checagem de VRAM."
    return 0
  fi
  state="$(sched_field state)"
  current="$(sched_field current)"
  if [[ "$state" == "stopped" && -z "$current" ]]; then
    echo "LLM já está parado (scheduler state=stopped)."
    return 0
  fi
  echo "Parando LLM do scheduler (state=$state current=${current:-none})..."
  if ! curl -fsS -m 5 -X POST "$SCHED_URL/admin/stop" >/dev/null; then
    echo "ERRO: POST /admin/stop falhou." >&2
    return 1
  fi
  for i in $(seq 1 120); do
    state="$(sched_field state)"
    current="$(sched_field current)"
    if [[ "$state" == "stopped" && -z "$current" ]]; then
      echo "LLM parado após ${i}s; VRAM liberada."
      return 0
    fi
    sleep 1
  done
  echo "ERRO: LLM não parou em 120s (state=$state current=$current). Há pedidos em voo/fila?" >&2
  return 1
}

sched_restore_llm() {
  local state current i
  if [[ "$NO_LLM" == "1" ]]; then
    echo "--no-llm: LLM NAO sera recarregado por este script."
    return 0
  fi
  if [[ "${PERSONAPLEX_NO_RESTORE:-0}" == "1" ]]; then
    echo "PERSONAPLEX_NO_RESTORE=1: LLM NÃO será recarregado (máquina sem LLM)."
    return 0
  fi
  state="$(sched_field state)"
  current="$(sched_field current)"
  if [[ -z "$state" ]]; then
    echo "AVISO: scheduler não respondeu; recarregue o LLM manualmente: curl -X POST $SCHED_URL/admin/load/$RESTORE_MODEL" >&2
    return 1
  fi
  if [[ "$state" == "ready" && "$current" == "$RESTORE_MODEL" ]]; then
    echo "LLM $RESTORE_MODEL já está carregado."
    return 0
  fi
  if [[ "$state" == "ready" && -n "$current" ]]; then
    echo "Scheduler já tem outro modelo carregado ($current); não vou trocar."
    return 0
  fi
  echo "Recarregando LLM $RESTORE_MODEL..."
  # /admin/load só responde depois que o modelo fica pronto (~20-40 s);
  # o timeout curto anterior abortava um load que estava em andamento.
  if ! curl -fsS -m 300 -X POST "$SCHED_URL/admin/load/$RESTORE_MODEL" >/dev/null 2>&1; then
    state="$(sched_field state)"
    current="$(sched_field current)"
    if [[ "$current" == "$RESTORE_MODEL" && ( "$state" == "starting" || "$state" == "ready" ) ]]; then
      echo "POST não retornou, mas o scheduler está $state em $RESTORE_MODEL; aguardando."
    else
      echo "ERRO: POST /admin/load/$RESTORE_MODEL falhou (state=$state current=$current); máquina está SEM LLM." >&2
      echo "Rode: curl -X POST $SCHED_URL/admin/load/$RESTORE_MODEL" >&2
      return 1
    fi
  fi
  for i in $(seq 1 180); do
    state="$(sched_field state)"
    current="$(sched_field current)"
    if [[ "$state" == "ready" && "$current" == "$RESTORE_MODEL" ]]; then
      echo "LLM $RESTORE_MODEL pronto após ${i}s."
      return 0
    fi
    sleep 1
  done
  echo "ERRO: LLM não ficou pronto em 180s (state=$state current=$current); veja $SCHED_URL/status" >&2
  return 1
}

cmd_start() {
  if is_running; then
    echo "personaplex já está rodando (pid $(cat "$PID_FILE"))."
    echo "health: $(health)"
    echo
    return 0
  fi

  if ss -ltn 2>/dev/null | awk '{print $4}' | grep -q ":${PORT}$"; then
    echo "ERRO: porta $PORT já está em uso por outro processo." >&2
    return 1
  fi

  if [[ ! -x "$VENV_PY" ]]; then
    echo "ERRO: python do venv não encontrado: $VENV_PY" >&2
    return 1
  fi
  if [[ ! -f "$MODEL_DIR/model_bnb_4bit.pt" ]]; then
    echo "ERRO: checkpoint não encontrado: $MODEL_DIR/model_bnb_4bit.pt" >&2
    return 1
  fi
  if [[ ! -d "$MODEL_DIR/voices" ]]; then
    echo "ERRO: voice prompts não encontrados: $MODEL_DIR/voices" >&2
    return 1
  fi
  if [[ ! -f "$UI_DIR/index.html" ]]; then
    echo "AVISO: UI não encontrada em $UI_DIR; o servidor sobe sem UI web." >&2
  fi

  # Libera a GPU 1 (o scheduler usa as duas) e confere a VRAM.
  sched_stop_llm || return 1
  local free
  free="$(gpu_free_mib)"
  echo "GPU $GPU livre: ${free} MiB (mínimo exigido: ${MIN_FREE_MIB} MiB)."
  if (( free < MIN_FREE_MIB )); then
    echo "ERRO: VRAM insuficiente na GPU $GPU; abortando sem subir a voz." >&2
    echo "Restaurando o LLM..." >&2
    sched_restore_llm || true
    return 1
  fi

  echo "Iniciando PersonaPlex 4-bit (GPU $GPU, porta $PORT, contexto $CONTEXT, codebooks $NUM_CODEBOOKS)..."
  cd "$ROOT"
  local -a args=(
    -m moshi.server
    --host "$HOST" --port "$PORT"
    --hf-repo "${PERSONAPLEX_HF_REPO:-kyutai/personaplex-rl-seamless}"
    --moshi-weight "$MODEL_DIR/model_bnb_4bit.pt"
    --mimi-weight "$MODEL_DIR/tokenizer-e351c8d8-checkpoint125.safetensors"
    --tokenizer "$MODEL_DIR/tokenizer_spm_32k_3.model"
    --voice-prompt-dir "$MODEL_DIR/voices"
    --quantize-4bit
    --num-codebooks "$NUM_CODEBOOKS"
    --context "$CONTEXT"
    --device cuda
  )
  if [[ -f "$UI_DIR/index.html" ]]; then
    args+=(--static "$UI_DIR")
  fi

  CUDA_VISIBLE_DEVICES="$GPU" \
  HF_HUB_DISABLE_TELEMETRY=1 \
  PYTHONUNBUFFERED=1 \
    setsid "$VENV_PY" "${args[@]}" >>"$LOG_FILE" 2>&1 < /dev/null &
  local pid=$!
  echo "$pid" >"$PID_FILE"

  local i code
  for i in $(seq 1 "$START_TIMEOUT"); do
    if ! kill -0 "$pid" 2>/dev/null; then
      echo "ERRO: processo morreu durante o startup. Últimas linhas:" >&2
      tail -n 40 "$LOG_FILE" >&2 || true
      rm -f "$PID_FILE"
      echo "Restaurando o LLM..." >&2
      sched_restore_llm || true
      return 1
    fi
    code="$(health)"
    if [[ "$code" == "200" ]]; then
      echo "OK: personaplex em http://${HOST}:${PORT} (pid $pid)"
      echo "VRAM GPU $GPU: $(gpu_used_mib) MiB usados / $(gpu_free_mib) MiB livres"
      echo "log: $LOG_FILE"
      return 0
    fi
    sleep 1
  done

  echo "ERRO: UI não respondeu em ${START_TIMEOUT}s. Últimas linhas do log:" >&2
  tail -n 40 "$LOG_FILE" >&2 || true
  echo "PID $pid ainda pode estar carregando; veja: $0 logs" >&2
  return 1
}

cmd_stop() {
  local was_running=0
  if ! is_running; then
    echo "personaplex não está rodando."
    rm -f "$PID_FILE"
  else
    was_running=1
    local pid
    pid="$(cat "$PID_FILE")"
    echo "Parando personaplex (pid $pid)..."
    kill "$pid" 2>/dev/null || true
    for _ in $(seq 1 60); do
      if ! kill -0 "$pid" 2>/dev/null; then
        break
      fi
      sleep 0.5
    done
    if kill -0 "$pid" 2>/dev/null; then
      echo "Não encerrou em 30s; enviando SIGKILL."
      kill -9 "$pid" 2>/dev/null || true
      sleep 1
    fi
    rm -f "$PID_FILE"
    echo "Parado."
  fi

  # Espera a VRAM sumir antes de recarregar o LLM (só se paramos a voz agora).
  if (( was_running )); then
    local i
    for i in $(seq 1 30); do
      if (( $(gpu_free_mib) > 11000 )); then
        break
      fi
      sleep 1
    done
    echo "GPU $GPU: $(gpu_used_mib) MiB usados / $(gpu_free_mib) MiB livres."
  fi
  sched_restore_llm || true
}

cmd_status() {
  if is_running; then
    local pid
    pid="$(cat "$PID_FILE")"
    echo "personaplex: running pid=$pid url=http://${HOST}:${PORT}"
    ps -o pid,etime,%cpu,rss,cmd -p "$pid" 2>/dev/null || true
  else
    echo "personaplex: stopped (sem processo ativo)"
  fi
  echo "health: $(health) ($HEALTH_URL)"
  echo "GPU $GPU: $(gpu_used_mib) MiB usados / $(gpu_free_mib) MiB livres"
  echo "scheduler: state=$(sched_field state) current=$(sched_field current)"
  if [[ "$NO_LLM" == "1" ]]; then
    echo "modo: --no-llm (LLM gerenciado pelo agendador)"
  fi
}

cmd_logs() {
  local arg="${1:-100}"
  if [[ "$arg" == "-f" ]]; then
    tail -n 100 -f "$LOG_FILE"
  else
    tail -n "$arg" "$LOG_FILE"
  fi
}

case "${1:-status}" in
  start) cmd_start ;;
  stop) cmd_stop ;;
  restart) cmd_stop; cmd_start ;;
  status) cmd_status ;;
  logs) shift; cmd_logs "$@" ;;
  *)
    usage >&2
    exit 2
    ;;
esac
