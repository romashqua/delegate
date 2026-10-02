#!/usr/bin/env bash
# Рабочее место: LiteLLM-прокси к облачному GLM (NVIDIA Build) для исполнителей delegate.
# Команды: up | down | status | logs. Слушает только 127.0.0.1 (NVIDIA_PROXY в cluster.env).
# Совместим с bash 3.2 из macOS.
set -euo pipefail
umask 077

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
# shellcheck source=SCRIPTDIR/../lib/common.sh
. "$ROOT/lib/common.sh"
# shellcheck source=SCRIPTDIR/../lib/proc.sh
. "$ROOT/lib/proc.sh"
load_versions "$ROOT"

PID_FILE="$STATE_DIR/gateway.pid"
LOG_FILE="$STATE_DIR/gateway.log"
CONFIG="$ROOT/gateway/litellm.yaml"
KEY_FILE="$(expand_home "$(cluster_env_get "$ROOT" LOCAL_AI_KEY_FILE "$HOME/.config/local-ai/api_key")")"
NVIDIA_KEY_FILE="$HOME/.config/local-ai/nvidia_key"
ADDR="$(cluster_env_get "$ROOT" NVIDIA_PROXY 127.0.0.1:4000)"
PORT="${ADDR##*:}"

check_litellm_version() {
  local have
  have="$(uv tool list 2>/dev/null | sed -n 's/^litellm v\([0-9.]*\).*/\1/p')"
  [ "$have" = "$LITELLM_VERSION" ] || warn "litellm ${have:-?} вместо закреплённой $LITELLM_VERSION — запусти workstation/setup.sh"
}

up() {
  local bin
  prepare_state_dir
  if is_running "$PID_FILE" litellm; then
    echo "LiteLLM-прокси уже запущен (pid $(cat "$PID_FILE"))"
    return 0
  fi
  [ "${ADDR%:*}" = "127.0.0.1" ] || die "NVIDIA_PROXY=$ADDR: прокси слушает только 127.0.0.1"
  require_secret_file "$NVIDIA_KEY_FILE"
  require_secret_file "$KEY_FILE"
  bin="$(command -v litellm || true)"
  [ -n "$bin" ] || die "нет litellm — запусти workstation/setup.sh"
  check_litellm_version
  # Ключи попадают только в окружение этого процесса: не в argv и не в окружение других программ.
  (
    scrub_env
    LITELLM_MASTER_KEY="$(read_secret "$KEY_FILE")"
    NVIDIA_NIM_API_KEY="$(read_secret "$NVIDIA_KEY_FILE")"
    export LITELLM_MASTER_KEY NVIDIA_NIM_API_KEY
    # без админки и swagger, без загрузки карты цен с GitHub, в лог только ошибки
    export DISABLE_ADMIN_UI=True NO_DOCS=True NO_REDOC=True LITELLM_LOCAL_MODEL_COST_MAP=True LITELLM_LOG=ERROR
    exec nohup "$bin" --config "$CONFIG" --host 127.0.0.1 --port "$PORT" </dev/null >"$LOG_FILE" 2>&1
  ) &
  echo $! >"$PID_FILE"
  wait_ready "http://127.0.0.1:$PORT/health/liveliness" "$PID_FILE" "$LOG_FILE" LiteLLM
  echo "LiteLLM-прокси готов: http://127.0.0.1:$PORT (glm -> NVIDIA Build)"
}

case "${1:-}" in
  up) up ;;
  down) stop_pidfile "$PID_FILE" litellm "LiteLLM-прокси" ;;
  status) print_status "$PID_FILE" litellm "LiteLLM-прокси" "127.0.0.1:$PORT" ;;
  logs) tail -n 50 -f "$LOG_FILE" ;;
  *)
    echo "usage: $0 up|down|status|logs" >&2
    exit 2
    ;;
esac
