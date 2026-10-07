#!/usr/bin/env bash
# Mac-узел (MacBook Pro M2 Max, 32 ГБ, 400 ГБ/с): llama-server с Qwen3.8-27B UD-Q4_K_XL.
# Команды: up | down | status | logs | run | autostart on|off|status. Совместим с bash 3.2 из macOS.
#   BIND=lan        (по умолчанию) слушает адрес этого Mac в домашней сети (LAN_IF, по умолчанию en0):
#                   delegate работает на рабочем месте, там в cluster.env MAC_NODE=<этот адрес>:8080.
#                   Доступ — по ключу API и pf (mac/firewall.sh): порт открыт только рабочему месту.
#                   LAN_ADDR=<адрес> — домашний адрес: в другой сети узел не стартует, а ждёт возвращения домой.
#   BIND=tailscale  слушает Tailscale-адрес — прежняя схема.
#   BIND=local      слушает 127.0.0.1 — для проверки на самом узле.
#   run             llama-server в этом же процессе (для launchd): caffeinate ждёт его pid.
#   autostart on    LaunchAgent: узел стартует при входе в систему и перезапускается при сбое.
#                   Заданные при этом CTX, SLOTS, REASONING и т. п. переносятся в LaunchAgent.
#                   Пока автозапуск включён, up и down управляют узлом через launchd.
# Пока узел работает, caffeinate не даёт уснуть ни системе, ни экрану.
set -euo pipefail
umask 077

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
# shellcheck source=SCRIPTDIR/../lib/common.sh
. "$ROOT/lib/common.sh"
# shellcheck source=SCRIPTDIR/../lib/proc.sh
. "$ROOT/lib/proc.sh"
load_versions "$ROOT"

NODE_PID="$STATE_DIR/mac-node.pid"
NODE_LOG="$STATE_DIR/mac-node.log"
AWAKE_PID="$STATE_DIR/caffeinate.pid"
LOG_ROTATE_BYTES=$((64 * 1048576))

AGENT_LABEL=local.local-ai.mac-node
AGENT_PLIST="$HOME/Library/LaunchAgents/$AGENT_LABEL.plist"
AGENT_LOG="$STATE_DIR/mac-node-agent.log"
AGENT_THROTTLE_S=30
# Настройки узла, которые autostart on переносит в LaunchAgent, если они заданы в окружении
AGENT_ENV_VARS="CTX SLOTS KV_TYPE REASONING THINK_BUDGET MTP SPEC CACHE_RAM CTX_CHECKPOINTS MODELS_DIR LLAMA_SERVER KEY_FILE MAC_MODEL PORT LAN_IF LAN_ADDR"

MODELS_DIR="${MODELS_DIR:-$HOME/models}"
MODEL="$MODELS_DIR/qwen3.8-27b/Qwen3.8-27B-UD-Q4_K_XL.gguf"
MTP_MODEL="$MODELS_DIR/qwen3.8-27b/MTP/mtp-Qwen3.8-27B-Q4_0.gguf"
KEY_FILE="${KEY_FILE:-$HOME/.config/local-ai/api_key}"
MODEL_ALIAS="${MAC_MODEL:-qwen3.8-27b}" # = MAC_MODEL в cluster.env на рабочем месте
PORT="${PORT:-8080}"
BIND="${BIND:-lan}"

# Память M2 Max 32 ГБ: GPU по умолчанию может занять ~22.9 ГБ (recommendedMaxWorkingSetSize).
#   веса 17.6 ГБ + KV q8_0 (34 КБ/токен: 16 слоёв внимания × 4 KV-головы × 256) + состояние
#   DeltaNet 0.15 ГБ/слот + буферы ~0.7 ГБ.
#   CTX=65536  (2 × 32K): KV 2.3 ГБ, всего ~20.8 ГБ — влезает без настроек (по умолчанию).
#   CTX=131072 (2 × 64K): KV 4.6 ГБ, всего ~23.1 ГБ — только с поднятым лимитом:
#               mac/setup.sh wired-limit (26624 МБ).
# Скорость: 400 ГБ/с ÷ 17.6 ГБ — потолок ~22 ток/с, на деле 12–16 без MTP.
CTX="${CTX:-65536}"
SLOTS="${SLOTS:-2}"
KV_TYPE="${KV_TYPE:-q8_0}"
REASONING="${REASONING:-medium}" # none | low | medium | xhigh (шаблон froggeric понимает и high/max)
# Потолок рассуждений на один ход агента: без него Qwen уходит в 4–16K токенов «думания» за ход
# (до 40 мин при 6–9 ток/с), шаг упирается в --timeout, не записав ни строки. -1 — без ограничения.
THINK_BUDGET="${THINK_BUDGET:-2048}"
MTP="${MTP:-0}"                  # 1 — экспериментальное ускорение draft-mtp, +1.4 ГБ: только с поднятым лимитом
CACHE_RAM="${CACHE_RAM:-1024}"   # МиБ RAM под кэш промптов вытесненных слотов
# N-gram-спекуляция из прочитанного контекста (без модели, ответ не меняется); с MTP=1 идёт вторым типом.
# На Lenovo правка файла ускорилась ×2.6 (lenovo/serve.sh). none — выключить.
SPEC="${SPEC:-ngram-mod}"
CTX_CHECKPOINTS="${CTX_CHECKPOINTS:-4}"

llama_server_bin() {
  if [ -n "${LLAMA_SERVER:-}" ]; then
    printf '%s\n' "$LLAMA_SERVER"
  elif [ -x "$HOME/llama.cpp/build/bin/llama-server" ]; then
    # собран setup.sh из закреплённого тега, потому что Homebrew отстал
    printf '%s\n' "$HOME/llama.cpp/build/bin/llama-server"
  else
    command -v llama-server || true
  fi
}

bind_host() {
  local ip
  case "$BIND" in
    local) echo 127.0.0.1 ;;
    lan)
      ip="$(lan_ipv4)"
      [ -n "$ip" ] || die "BIND=lan: у ${LAN_IF:-en0} нет IPv4 — Mac не в сети? Другой интерфейс: LAN_IF=en1"
      [ -z "${LAN_ADDR:-}" ] || [ "$ip" = "$LAN_ADDR" ] ||
        die "BIND=lan: у ${LAN_IF:-en0} адрес $ip, а не домашний $LAN_ADDR — в чужой сети узел не слушает"
      echo "$ip"
      ;;
    tailscale)
      ip="$(tailscale_ipv4)"
      [ -n "$ip" ] || die "BIND=tailscale: нет Tailscale-адреса — открой Tailscale и войди"
      echo "$ip"
      ;;
    *) die "BIND=$BIND: нужно lan, tailscale или local" ;;
  esac
}

# Не спать, пока жив llama-server: -d экран, -i простой, -m диск, -s система (от сети), -u «пользователь активен».
keep_awake() {
  if is_running "$AWAKE_PID" caffeinate; then return 0; fi
  nohup caffeinate -dimsu -w "$(cat "$NODE_PID")" </dev/null >/dev/null 2>&1 &
  echo $! >"$AWAKE_PID"
}

# Проверки и аргументы сервера: заполняет NODE_HOST, NODE_BIN и NODE_ARGS.
prepare_node() {
  local template
  NODE_HOST="$(bind_host)"
  NODE_BIN="$(llama_server_bin)"
  [ -n "$NODE_BIN" ] || die "нет llama-server — запусти mac/setup.sh"
  require_llama_version "$NODE_BIN"
  [ -f "$MODEL" ] || die "нет модели $MODEL — запусти mac/setup.sh"
  require_secret_file "$KEY_FILE"
  template="$(require_chat_template "$MODELS_DIR")"

  # --chat-template-file: исправленный шаблон принимает системные сообщения посреди диалога,
  #   их шлёт Claude Code >= 2.1.208 (со штатным шаблоном Qwen — HTTP 500, llama.cpp #27367).
  # --load-mode mmap: веса читаются с NVMe и не дублируются в RAM.
  # --no-webui, --cors-origins localhost: наружу только API; --tools не включать (это доступ к файлам по API).
  # Семплинг — режим thinking из карточки Qwen3.8-27B.
  NODE_ARGS=(
    -m "$MODEL" --alias "$MODEL_ALIAS" --tags qwen3.8-27b-ud-q4_k_xl
    --host "$NODE_HOST" --port "$PORT" --api-key-file "$KEY_FILE"
    -c "$CTX" -np "$SLOTS" -ngl all -fa on -ctk "$KV_TYPE" -ctv "$KV_TYPE"
    --load-mode mmap
    --jinja --chat-template-file "$template" --reasoning-format deepseek --reasoning-effort "$REASONING"
    --reasoning-budget "$THINK_BUDGET" --reasoning-budget-message "Thinking budget reached: stop deliberating and take the next concrete step now."
    --temp 1.0 --top-p 0.95 --top-k 20 --min-p 0 --presence-penalty 0
    --ctx-checkpoints "$CTX_CHECKPOINTS" --cache-ram "$CACHE_RAM"
    --no-webui --cors-origins localhost
  )
  local spec_types=()
  if [ "$MTP" = "1" ]; then
    [ -f "$MTP_MODEL" ] || die "нет MTP-головы $MTP_MODEL — запусти mac/setup.sh"
    spec_types+=(draft-mtp)
    NODE_ARGS+=(--spec-draft-n-max 2 -md "$MTP_MODEL")
  fi
  [ "$SPEC" = "none" ] || spec_types+=("$SPEC")
  if [ "${#spec_types[@]}" -gt 0 ]; then
    NODE_ARGS+=(--spec-type "$(IFS=,; echo "${spec_types[*]}")")
  fi
}

start_node() {
  if is_running "$NODE_PID" llama-server; then
    echo "Mac-узел уже запущен (pid $(cat "$NODE_PID"))"
    return 0
  fi
  prepare_node
  (
    scrub_env
    exec nohup "$NODE_BIN" "${NODE_ARGS[@]}" </dev/null >"$NODE_LOG" 2>&1
  ) &
  echo $! >"$NODE_PID"
  wait_ready "http://$NODE_HOST:$PORT/health" "$NODE_PID" "$NODE_LOG" llama-server
  echo "Mac-узел готов: http://$NODE_HOST:$PORT ($MODEL_ALIAS, ctx $CTX × $SLOTS, reasoning=$REASONING)"
}

# Для launchd: pid этого процесса становится pid llama-server (exec), caffeinate ждёт его.
# Лог дописывается, чтобы причина падения не пропала при перезапуске.
run_foreground() {
  prepare_state_dir
  if is_running "$NODE_PID" llama-server; then
    echo "Mac-узел уже запущен (pid $(cat "$NODE_PID")): второй экземпляр не нужен"
    exit 0
  fi
  prepare_node
  echo $$ >"$NODE_PID"
  keep_awake
  if [ "$(file_size "$NODE_LOG")" -ge "$LOG_ROTATE_BYTES" ]; then mv -f "$NODE_LOG" "$NODE_LOG.1"; fi
  echo "Mac-узел: llama-server на $NODE_HOST:$PORT (pid $$), лог $NODE_LOG"
  scrub_env
  exec "$NODE_BIN" "${NODE_ARGS[@]}" </dev/null >>"$NODE_LOG" 2>&1
}

agent_target() { printf 'gui/%s/%s\n' "$(id -u)" "$AGENT_LABEL"; }
agent_loaded() { launchctl print "$(agent_target)" >/dev/null 2>&1; }

wait_agent_ready() {
  local url="$1" waited=0
  until curl -fsS "$url" >/dev/null 2>&1; do
    if [ "$waited" -ge "$READY_TIMEOUT_S" ]; then
      tail -n 20 "$AGENT_LOG" "$NODE_LOG" >&2 2>/dev/null || true
      die "узел не поднялся за ${READY_TIMEOUT_S} с; логи: $NODE_LOG и $AGENT_LOG"
    fi
    sleep "$POLL_S"
    waited=$((waited + POLL_S))
  done
}

# agent_env NAME DEFAULT: переменная из EnvironmentVariables LaunchAgent, иначе DEFAULT
agent_env() {
  plutil -extract "EnvironmentVariables.$1" raw -o - "$AGENT_PLIST" 2>/dev/null || printf '%s\n' "$2"
}

# Автозапуск включён: узлом управляет launchd, иначе up запустил бы второй сервер мимо него.
up_agent() {
  local host
  # Адрес ждём тот, что слушает LaunchAgent, а не тот, что задан в окружении этого вызова
  BIND="$(agent_env BIND "$BIND")"
  LAN_IF="$(agent_env LAN_IF "${LAN_IF:-}")"
  LAN_ADDR="$(agent_env LAN_ADDR "${LAN_ADDR:-}")"
  PORT="$(agent_env PORT "$PORT")"
  [ "$BIND" != local ] || die "автозапуск слушает сетевой адрес; для BIND=local сначала: $0 autostart off"
  agent_loaded || launchctl bootstrap "gui/$(id -u)" "$AGENT_PLIST"
  launchctl kickstart "$(agent_target)"
  host="$(bind_host)"
  wait_agent_ready "http://$host:$PORT/health"
  echo "Mac-узел готов (launchd): http://$host:$PORT ($AGENT_PLIST)"
}

# Значения подставляются в XML плиста как есть, поэтому символы разметки запрещены
require_plist_safe() {
  case "$2" in
    *[\&\<\>]*) die "$1=$2: в значении есть & < или >, в LaunchAgent его не записать" ;;
  esac
}

write_agent_plist() {
  local file="$1" bin path name value env_xml=""
  bin="$(llama_server_bin)"
  [ -n "$bin" ] || die "нет llama-server — запусти mac/setup.sh"
  path="$(dirname "$bin"):/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
  require_plist_safe ROOT "$ROOT"
  require_plist_safe HOME "$HOME"
  require_plist_safe PATH "$path"
  for name in $AGENT_ENV_VARS; do
    value="$(printenv "$name" || true)"
    [ -n "$value" ] || continue
    require_plist_safe "$name" "$value"
    env_xml="$env_xml    <key>$name</key><string>$value</string>
"
  done
  # /bin/bash, а не env bash: скрипт рассчитан на bash 3.2, а в PATH launchd может оказаться другой.
  cat >"$file" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$AGENT_LABEL</string>
  <key>ProgramArguments</key>
  <array>
    <string>/bin/bash</string>
    <string>$ROOT/mac/node.sh</string>
    <string>run</string>
  </array>
  <key>EnvironmentVariables</key>
  <dict>
    <key>PATH</key><string>$path</string>
    <key>HOME</key><string>$HOME</string>
    <key>BIND</key><string>$BIND</string>
$env_xml  </dict>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key>
  <dict>
    <key>SuccessfulExit</key><false/>
    <key>Crashed</key><true/>
  </dict>
  <key>ThrottleInterval</key><integer>$AGENT_THROTTLE_S</integer>
  <key>ProcessType</key><string>Interactive</string>
  <key>Umask</key><integer>63</integer>
  <key>StandardOutPath</key><string>$AGENT_LOG</string>
  <key>StandardErrorPath</key><string>$AGENT_LOG</string>
</dict>
</plist>
EOF
  plutil -lint "$file" >/dev/null
}

autostart_on() {
  local tmp
  case "$BIND" in
    lan | tailscale) ;;
    *) die "автозапуск только с BIND=lan или BIND=tailscale" ;;
  esac
  prepare_state_dir
  mkdir -p "$(dirname "$AGENT_PLIST")"
  tmp="$(mktemp)"
  write_agent_plist "$tmp"
  if [ -f "$AGENT_PLIST" ] && cmp -s "$tmp" "$AGENT_PLIST" && agent_loaded; then
    rm -f "$tmp"
    echo "автозапуск уже включён: $AGENT_PLIST"
    up_agent
    return 0
  fi
  if agent_loaded; then launchctl bootout "$(agent_target)" || true; fi
  # Узел, запущенный через up до автозапуска, передаётся launchd: два сервера на одном порту не уживутся.
  if is_running "$NODE_PID" llama-server; then
    echo "перезапускаю узел под launchd"
    stop_pidfile "$NODE_PID" llama-server "Mac-узел"
  fi
  stop_pidfile "$AWAKE_PID" caffeinate "caffeinate" >/dev/null
  install -m 644 "$tmp" "$AGENT_PLIST"
  rm -f "$tmp"
  echo "LaunchAgent: $AGENT_PLIST — старт при входе в систему, перезапуск при сбое через ${AGENT_THROTTLE_S} с"
  up_agent
}

autostart_off() {
  if agent_loaded; then launchctl bootout "$(agent_target)" || warn "launchctl bootout не удался"; fi
  rm -f "$AGENT_PLIST"
  stop_pidfile "$NODE_PID" llama-server "Mac-узел"
  stop_pidfile "$AWAKE_PID" caffeinate "caffeinate"
  echo "автозапуск выключен. Запуск вручную: $0 up"
}

autostart_status() {
  if [ ! -f "$AGENT_PLIST" ]; then
    echo "автозапуск: выключен (включить: $0 autostart on)"
    return 1
  fi
  if agent_loaded; then
    echo "автозапуск: включён ($AGENT_PLIST)"
    return 0
  fi
  echo "автозапуск: $AGENT_PLIST есть, но не загружен в launchd — $0 up"
  return 1
}

autostart() {
  case "${1:-}" in
    on) autostart_on ;;
    off) autostart_off ;;
    status) autostart_status ;;
    *) die "usage: $0 autostart on|off|status" ;;
  esac
}

up() {
  prepare_state_dir
  if [ -f "$AGENT_PLIST" ]; then
    up_agent
  else
    start_node
    keep_awake
  fi
}

down() {
  if agent_loaded; then
    launchctl bootout "$(agent_target)" || warn "launchctl bootout не удался"
    echo "launchd: узел остановлен до следующего входа в систему (запуск сейчас: $0 up)"
  fi
  stop_pidfile "$NODE_PID" llama-server "Mac-узел"
  stop_pidfile "$AWAKE_PID" caffeinate "caffeinate"
}

status() {
  print_status "$NODE_PID" llama-server "llama-server" "порт $PORT ($MODEL_ALIAS, BIND=$BIND)"
  print_status "$AWAKE_PID" caffeinate "caffeinate" "сон запрещён"
  autostart_status || true
}

case "${1:-}" in
  up) up ;;
  down) down ;;
  status) status ;;
  logs) tail -n 50 -f "$NODE_LOG" ;;
  run) run_foreground ;;
  autostart) autostart "${2:-}" ;;
  *)
    echo "usage: [BIND=lan|tailscale|local] $0 up|down|status|logs|run|autostart on|off|status" >&2
    exit 2
    ;;
esac
