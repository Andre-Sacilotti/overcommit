#!/usr/bin/env bash
# Production wrapper: Nemotron VoiceChat 11B backend for the scheduler.
#
# The scheduler starts every voice backend on the shared 8998 port.  The lab
# script defaults to 8997 for isolated tests, so this wrapper only supplies the
# production defaults and then delegates all lifecycle logic to it.
#
#   tools/nemotron-run.sh start|stop|restart|status|logs [N|-f] [--scheduler|--no-llm]
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

export NEMOTRON_HOST="${NEMOTRON_HOST:-127.0.0.1}"
export NEMOTRON_PORT="${NEMOTRON_PORT:-8998}"
export NEMOTRON_PID_FILE="${NEMOTRON_PID_FILE:-$HOME/.local/state/orquestrator/nemotron.pid}"
export NEMOTRON_GPU="${NEMOTRON_GPU:-0}"
# systemd's user PATH does not include anaconda; the wrapper needs uvicorn/fastapi.
export NEMOTRON_PYTHON="${NEMOTRON_PYTHON:-/home/user/anaconda3/bin/python}"
# The scheduler owns the start timeout (300 s); keep the script below it so a
# failure returns a useful error instead of being killed by the scheduler.
export NEMOTRON_START_TIMEOUT="${NEMOTRON_START_TIMEOUT:-240}"

exec "$HERE/nemotron-lab/nemotron-run.sh" "$@"
