# shellcheck shell=bash
# Фоновые процессы узлов: pid-файлы, ожидание готовности, остановка. Совместимо с bash 3.2.
# Нужен lib/common.sh (die).

STATE_DIR="$HOME/.local/state/local-ai"
READY_TIMEOUT_S="${READY_TIMEOUT_S:-300}"
POLL_S=2
STOP_TIMEOUT_S=20

# pid-файлы и логи видны только владельцу; логи от v1 могли остаться с правами 644
prepare_state_dir() {
  mkdir -p "$STATE_DIR"
  chmod 700 "$STATE_DIR"
  find "$STATE_DIR" -maxdepth 1 -type f \( -name '*.log' -o -name '*.pid' \) -exec chmod 600 {} +
}

# pid жив и это наш процесс (а не чужой, получивший тот же pid после сбоя)
is_running() {
  local pid
  [ -f "$1" ] || return 1
  pid="$(cat "$1")"
  kill -0 "$pid" 2>/dev/null || return 1
  ps -ww -p "$pid" -o command= 2>/dev/null | grep -q -- "$2"
}

wait_ready() {
  local url="$1" pid_file="$2" log="$3" name="$4" waited=0
  until curl -fsS "$url" >/dev/null 2>&1; do
    if ! kill -0 "$(cat "$pid_file")" 2>/dev/null; then
      tail -20 "$log" >&2
      rm -f "$pid_file"
      die "$name упал при старте (хвост лога выше, полный: $log)"
    fi
    [ "$waited" -lt "$READY_TIMEOUT_S" ] || die "$name не поднялся за ${READY_TIMEOUT_S} с, см. $log"
    sleep "$POLL_S"
    waited=$((waited + POLL_S))
  done
}

stop_pidfile() {
  local pid_file="$1" pattern="$2" name="$3" pid waited=0
  if ! is_running "$pid_file" "$pattern"; then
    rm -f "$pid_file"
    echo "$name не запущен"
    return 0
  fi
  pid="$(cat "$pid_file")"
  kill "$pid"
  while kill -0 "$pid" 2>/dev/null && [ "$waited" -lt "$STOP_TIMEOUT_S" ]; do
    sleep 1
    waited=$((waited + 1))
  done
  if kill -0 "$pid" 2>/dev/null; then kill -9 "$pid"; fi
  rm -f "$pid_file"
  echo "$name остановлен"
}

print_status() {
  local pid_file="$1" pattern="$2" name="$3" detail="$4"
  if is_running "$pid_file" "$pattern"; then
    echo "$name: pid $(cat "$pid_file"), $detail"
  else
    echo "$name: не запущен"
  fi
}
