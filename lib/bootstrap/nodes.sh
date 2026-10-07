# shellcheck shell=bash
# ./bootstrap.sh mac-node и ./bootstrap.sh lenovo-node: узлы с llama-server на адресе в домашней сети (BIND=lan).
# Нужны lib/common.sh и lib/bootstrap/common.sh. Совместимо с bash 3.2.

MAC_WIRED_PLIST=/Library/LaunchDaemons/local.local-ai.wired-limit.plist
LENOVO_UNIT=local-ai-node
LENOVO_UNIT_FILE="$HOME/.config/systemd/user/$LENOVO_UNIT.service"
NODE_READY_TIMEOUT_S="${NODE_READY_TIMEOUT_S:-900}"
NODE_POLL_S=5
NODE_PROGRESS_EVERY_S=60

run_setup_script() {
  if [ "$1" = "1" ]; then
    echo "пропущено (--skip-setup)"
    return 0
  fi
  "$2"
}

node_summary() {
  local label="$1" flag="$2" ip
  ip="$(lan_ipv4)"
  step "[7/7] Адрес узла"
  if [ -z "$ip" ]; then
    warn "нет адреса в домашней сети: узел не в сети?"
    return 0
  fi
  cat <<EOF
Адрес $label в домашней сети: $ip (закрепить: lenovo/static-ip.sh или sudo mac/static-ip.sh)
На рабочем месте:  ./bootstrap.sh workstation --skip-setup $flag $ip
                   (впишет $ip:$NODE_PORT в cluster.env)
Проверка здесь:    ./bootstrap.sh check
EOF
}

# --- mac-node ---

mac_prerequisites() {
  step "[1/7] Проверка окружения"
  is_macos || die "роль mac-node — для macOS"
  [ "$(uname -m)" = "arm64" ] || die "нужен Mac на Apple Silicon"
  require_cmds "brew:установи Homebrew: https://brew.sh" "curl:входит в macOS" "git:xcode-select --install"
  if [ -n "$(lan_ipv4)" ]; then
    echo "  есть   адрес в домашней сети $(lan_ipv4)"
  else
    warn "у ${LAN_IF:-en0} нет адреса: узел слушает адрес в домашней сети, без него он не запустится"
  fi
}

pmset_ac_value() {
  pmset -g custom 2>/dev/null |
    awk -v k="$1" '/^AC Power:/ { ac = 1; next } /^[^ \t]/ { ac = 0 } ac && $1 == k { print $2; exit }'
}

pmset_sleep_disabled() {
  pmset -g 2>/dev/null | awk '$1 == "SleepDisabled" { print $2; exit }'
}

# По желанию и только с согласия: лимит памяти GPU (mac/setup.sh wired-limit) и сон (pmset, как в mac/setup.sh).
mac_power_options() {
  step "[4/7] Память GPU и сон (по желанию)"
  if [ -f "$MAC_WIRED_PLIST" ]; then
    echo "лимит памяти GPU уже поднят: iogpu.wired_limit_mb=$(sysctl -n iogpu.wired_limit_mb 2>/dev/null || echo '?')"
  elif ask_yes_no "Поднять лимит памяти GPU до RAM − 6 ГБ? Нужен только для CTX=131072 (2 × 64K) и MTP=1"; then
    "$ROOT/mac/setup.sh" wired-limit
  fi
  if [ "$(pmset_ac_value sleep)" = "0" ] && [ "$(pmset_ac_value displaysleep)" = "0" ]; then
    echo "от сети сон и гашение экрана уже выключены (pmset)"
  elif ask_yes_no "От сети не спать и не гасить экран (sudo pmset -c sleep 0 displaysleep 0 disksleep 0)?"; then
    sudo pmset -c sleep 0 displaysleep 0 disksleep 0
  fi
  if [ "$(pmset_sleep_disabled)" = "1" ]; then
    echo "сон с закрытой крышкой уже запрещён (disablesleep 1)"
  else
    echo "С disablesleep 1 закрытый Mac в сумке не уснёт и перегреется. Вернуть: sudo pmset -a disablesleep 0"
    if ask_yes_no "Не спать и с закрытой крышкой (sudo pmset -a disablesleep 1)?"; then
      sudo pmset -a disablesleep 1
    fi
  fi
  echo "Пока узел работает, caffeinate и так не даёт уснуть при открытой крышке."
}

mac_start_node() {
  step "[5/7] Запуск узла: BIND=lan mac/node.sh up"
  [ -n "$(lan_ipv4)" ] || die "у ${LAN_IF:-en0} нет адреса в домашней сети: подключись к сети и запусти снова"
  if [ "$KEY_CHANGED" = "1" ]; then
    echo "ключ новый: перезапускаю узел, если он работал со старым"
    "$ROOT/mac/node.sh" down
  fi
  BIND=lan "$ROOT/mac/node.sh" up
}

# bootstrap_mac_node SKIP_SETUP REPLACE_KEY
bootstrap_mac_node() {
  mac_prerequisites
  save_role mac-node
  step "[2/7] mac/setup.sh: llama.cpp, Qwen3.8-27B (~19 ГБ), шаблон чата"
  run_setup_script "$1" "$ROOT/mac/setup.sh"
  step "[3/7] Ключ кластера"
  ensure_node_key "$2"
  mac_power_options
  mac_start_node
  step "[6/7] Автозапуск при входе в систему и перезапуск при сбое (LaunchAgent)"
  # LAN_ADDR: в чужой сети узел не слушает, пока Mac не вернётся домой
  BIND=lan LAN_ADDR="$(lan_ipv4)" "$ROOT/mac/node.sh" autostart on
  echo "Порт узла только для рабочего места: sudo $ROOT/mac/firewall.sh <IP рабочего места>"
  echo "После перезагрузки узел стартует при входе в систему: нужен вход или автоматический вход."
  echo "Выключить автозапуск: $ROOT/mac/node.sh autostart off"
  node_summary "M2 Max" --mac-host
}

# --- lenovo-node ---

lenovo_prerequisites() {
  local here want
  step "[1/7] Проверка окружения"
  [ "$(uname -s)" = "Linux" ] || die "роль lenovo-node — для Ubuntu"
  if [ -r /etc/os-release ] && grep -qx 'ID=ubuntu' /etc/os-release; then
    echo "  есть   Ubuntu"
  else
    warn "это не Ubuntu: lenovo/setup.sh проверен на Ubuntu 22.04/24.04/26.04"
  fi
  # curl не проверяем: его ставит lenovo/setup.sh, а в Ubuntu Desktop по умолчанию его нет
  require_cmds "sudo:нужен sudo" "systemctl:нужен systemd" \
    "nvidia-smi:драйвер NVIDIA: sudo ubuntu-drivers install && sudo reboot"
  here="$(cd "$ROOT" && pwd -P)"
  want="$(cd "$HOME/local-ai" 2>/dev/null && pwd -P || true)"
  [ "$here" = "$want" ] || die "репозиторий должен лежать в ~/local-ai: этот путь зашит в $LENOVO_UNIT.service (сейчас $ROOT)"
}

# Адрес рабочего места: опция, вопрос или сохранённый в метке с прошлого запуска
lenovo_firewall() {
  local input="$1" saved ip
  step "[5/7] Файрвол: порт $NODE_PORT только для рабочего места"
  saved="$(kv_get "$MARKER_FILE" WORKSTATION_IP)"
  if [ -z "$input" ]; then
    input="$(ask_line "IP рабочего места в домашней сети (на нём: ipconfig getifaddr en0)${saved:+ [$saved]}: ")"
    input="${input:-$saved}"
  fi
  if [ -z "$input" ]; then
    warn "файрвол пропущен: нет адреса рабочего места. Позже: ./bootstrap.sh lenovo-node --skip-setup --workstation-ip <IP>"
    return 0
  fi
  ip="$(resolve_ts_addr "$input")"
  "$ROOT/lenovo/firewall.sh" "$ip"
  kv_set "$MARKER_FILE" WORKSTATION_IP "$ip"
}

lenovo_restarts() {
  systemctl --user show -p NRestarts --value "$LENOVO_UNIT" 2>/dev/null || echo 0
}

lenovo_fail() {
  journalctl --user -u "$LENOVO_UNIT" -n 30 --no-pager >&2 || true
  die "$1. Подробнее: journalctl --user -u $LENOVO_UNIT -n 200"
}

# Ждём /health; если сервис успел перезапуститься, llama-server падает при старте — ждать дальше незачем.
lenovo_wait_ready() {
  local url="$1" restarts waited=0
  restarts="$(lenovo_restarts)"
  echo "жду $url — загрузка модели с NVMe занимает минуты (до $NODE_READY_TIMEOUT_S с)"
  until [ "$(http_code "$url")" = "200" ]; do
    [ "$(lenovo_restarts)" = "$restarts" ] || lenovo_fail "сервис перезапускался: llama-server падает при старте"
    [ "$waited" -lt "$NODE_READY_TIMEOUT_S" ] || lenovo_fail "узел не ответил за $NODE_READY_TIMEOUT_S с"
    sleep "$NODE_POLL_S"
    waited=$((waited + NODE_POLL_S))
    [ $((waited % NODE_PROGRESS_EVERY_S)) -ne 0 ] || echo "  ...загружается, прошло $waited с"
  done
  echo "узел готов: $url"
}

lenovo_service() {
  local restart="$KEY_CHANGED" host
  step "[6/7] Сервис $LENOVO_UNIT: systemctl --user enable --now"
  systemctl --user show-environment >/dev/null 2>&1 ||
    die "нет пользовательского systemd: зайди своим пользователем по SSH или в графическую сессию, не через sudo/su"
  if ! cmp -s "$ROOT/lenovo/$LENOVO_UNIT.service" "$LENOVO_UNIT_FILE"; then
    install -d "$(dirname "$LENOVO_UNIT_FILE")"
    install -m 644 "$ROOT/lenovo/$LENOVO_UNIT.service" "$LENOVO_UNIT_FILE"
    systemctl --user daemon-reload
    echo "юнит обновлён: $LENOVO_UNIT_FILE"
    restart=1
  fi
  # linger: сервис пользователя работает без входа в систему
  [ -e "/var/lib/systemd/linger/$(id -un)" ] || sudo loginctl enable-linger "$(id -un)"
  if [ "$restart" = "1" ]; then
    systemctl --user enable "$LENOVO_UNIT"
    systemctl --user restart "$LENOVO_UNIT"
  else
    systemctl --user enable --now "$LENOVO_UNIT"
  fi
  host="$(lan_ipv4)"
  [ -n "$host" ] || die "нет адреса в домашней сети: ноутбук не в сети?"
  lenovo_wait_ready "http://$host:$NODE_PORT/health"
}

# bootstrap_lenovo_node WORKSTATION_ADDR SKIP_SETUP REPLACE_KEY
bootstrap_lenovo_node() {
  lenovo_prerequisites
  save_role lenovo-node
  step "[2/7] lenovo/setup.sh: CUDA, llama.cpp, Tailscale, модель (~76 ГБ), сервис, сон"
  run_setup_script "$2" "$ROOT/lenovo/setup.sh"
  step "[3/7] Ключ кластера"
  ensure_node_key "$3"
  step "[4/7] Сон и крышка: lenovo/power.sh apply"
  "$ROOT/lenovo/power.sh" apply
  lenovo_firewall "$1"
  lenovo_service
  node_summary "Lenovo" --lenovo-host
}
