# shellcheck shell=bash
# ./bootstrap.sh check: здоровье машины по её роли (метка из bootstrap.env или --role). Ничего не меняет.
# Нужны lib/common.sh, lib/bootstrap/common.sh и delegate_bin из lib/bootstrap/workstation.sh.

CHECK_FAILS=0

pass() { printf '  ок     %s\n' "$*"; }
fail() {
  printf '  СБОЙ   %s\n' "$*"
  CHECK_FAILS=$((CHECK_FAILS + 1))
}
info() { printf '  инфо   %s\n' "$*"; }

# check_secret ФАЙЛ ПОДПИСЬ ПРОВЕРКА — ПРОВЕРКА: validate_key_file (ключ кластера) или require_secret_file
check_secret() {
  local file="$1" label="$2" validator="$3" err
  if [ ! -e "$file" ]; then
    fail "$label: нет $file"
  elif err="$( ("$validator" "$file") 2>&1)"; then
    pass "$label: $file, права $(file_mode "$file")"
  else
    fail "$label: ${err#ОШИБКА: }"
  fi
}

check_common() {
  local mode ip
  if [ -d "$CONFIG_DIR" ]; then
    mode="$(file_mode "$CONFIG_DIR")"
    if [ "$mode" = "700" ]; then pass "каталог $CONFIG_DIR, права 700"; else fail "у $CONFIG_DIR права $mode, нужно 700: chmod 700 $CONFIG_DIR"; fi
  else
    fail "нет $CONFIG_DIR"
  fi
  check_secret "$KEY_FILE" "ключ кластера" validate_key_file
  ip="$(tailscale_ipv4)"
  if [ -n "$ip" ]; then pass "Tailscale: $ip"; else fail "Tailscale: $(tailscale_hint)"; fi
}

# /health без ключа, затем /props с ключом кластера: 401 — ключи на машинах различаются
check_node_http() {
  local label="$1" addr="$2" code
  code="$(http_code "http://$addr/health")"
  case "$code" in
    200) pass "$label: http://$addr/health отвечает" ;;
    503)
      fail "$label: ещё загружает модель (HTTP 503)"
      return 0
      ;;
    *)
      fail "$label: http://$addr/health — HTTP $code"
      return 0
      ;;
  esac
  [ -f "$KEY_FILE" ] || return 0
  code="$(http_code "http://$addr/props" "$KEY_FILE")"
  case "$code" in
    200) pass "$label: ключ кластера принят" ;;
    401) fail "$label: ключ отвергнут (HTTP 401) — ключи на машинах различаются" ;;
    *) info "$label: /props с ключом — HTTP $code" ;;
  esac
}

check_cluster_node() {
  local var="$1" label="$2" value example
  value="$(kv_get "$ROOT/cluster.env" "$var")"
  example="$(kv_get "$ROOT/cluster.env.example" "$var")"
  if [ -z "$value" ] || [ "$value" = "$example" ]; then
    fail "$var в cluster.env не настроен: ./bootstrap.sh workstation --skip-setup"
  else
    check_node_http "$label ($var)" "$value"
  fi
}

check_workstation() {
  local addr code bin
  check_common
  if [ -f "$ROOT/cluster.env" ]; then pass "cluster.env есть"; else fail "нет cluster.env: ./bootstrap.sh workstation"; fi
  check_cluster_node MAC_NODE "M2 Max"
  check_cluster_node LENOVO_NODE "Lenovo"
  if [ -e "$NVIDIA_KEY_FILE" ]; then
    check_secret "$NVIDIA_KEY_FILE" "ключ NVIDIA" require_secret_file
    addr="$(cluster_env_get "$ROOT" NVIDIA_PROXY 127.0.0.1:4000)"
    code="$(http_code "http://$addr/health/liveliness")"
    if [ "$code" = "200" ]; then
      pass "шлюз LiteLLM: http://$addr"
    else
      info "шлюз LiteLLM не запущен: облако недоступно (запуск — ./bootstrap.sh workstation --skip-setup)"
    fi
  else
    info "ключа NVIDIA нет: облако выключено"
  fi
  if claude_integration_installed; then pass "Claude Code: skill local-team подключён"; else info "Claude Code: claude/install.sh не запускался"; fi
  bin="$(delegate_bin)"
  if [ -z "$bin" ]; then
    fail "delegate не найден: ./bootstrap.sh workstation"
    return 0
  fi
  echo "delegate status:"
  if "$bin" status; then pass "delegate status"; else fail "delegate status: код $?"; fi
}

check_mac_node() {
  local ip status out
  check_common
  status="$("$ROOT/mac/node.sh" status 2>&1 || true)"
  if printf '%s\n' "$status" | grep -q '^llama-server: pid'; then pass "llama-server запущен"; else fail "llama-server не запущен: $ROOT/mac/node.sh up"; fi
  if printf '%s\n' "$status" | grep -q '^caffeinate: pid'; then pass "caffeinate: сон запрещён"; else fail "caffeinate не запущен: Mac может уснуть"; fi
  if out="$("$ROOT/mac/node.sh" autostart status 2>&1)"; then pass "$out"; else fail "$out"; fi
  ip="$(tailscale_ipv4)"
  [ -z "$ip" ] || check_node_http "узел" "$ip:$NODE_PORT"
  info "pmset от сети: sleep $(pmset_ac_value sleep), displaysleep $(pmset_ac_value displaysleep); disablesleep $(pmset_sleep_disabled || true)"
  info "лимит памяти GPU: iogpu.wired_limit_mb=$(sysctl -n iogpu.wired_limit_mb 2>/dev/null || echo '?') (0 — по умолчанию macOS)"
}

check_lenovo_sleep() {
  local target state
  for target in sleep.target suspend.target hibernate.target hybrid-sleep.target; do
    state="$(systemctl is-enabled "$target" 2>/dev/null || true)"
    if [ "$state" = "masked" ]; then pass "$target: masked"; else fail "$target: ${state:-?}, нужно masked — lenovo/power.sh apply"; fi
  done
  if [ -e /etc/systemd/logind.conf.d/local-ai.conf ]; then pass "крышка: закрытие игнорируется"; else fail "крышка: нет logind drop-in — lenovo/power.sh apply"; fi
}

check_lenovo_node() {
  local ip state rules
  check_common
  state="$(systemctl --user is-active "$LENOVO_UNIT" 2>/dev/null || true)"
  if [ "$state" = "active" ]; then pass "$LENOVO_UNIT: active"; else fail "$LENOVO_UNIT: ${state:-?} — journalctl --user -u $LENOVO_UNIT -n 50"; fi
  state="$(systemctl --user is-enabled "$LENOVO_UNIT" 2>/dev/null || true)"
  if [ "$state" = "enabled" ]; then pass "$LENOVO_UNIT: enabled"; else fail "$LENOVO_UNIT: ${state:-?}, нужно enabled"; fi
  if [ -e "/var/lib/systemd/linger/$(id -un)" ]; then pass "linger: сервис работает без входа"; else fail "linger выключен: sudo loginctl enable-linger $(id -un)"; fi
  ip="$(tailscale_ipv4)"
  [ -z "$ip" ] || check_node_http "узел" "$ip:$NODE_PORT"
  check_lenovo_sleep
  if rules="$(sudo -n ufw status 2>/dev/null)"; then
    if printf '%s\n' "$rules" | grep -q 'local-ai'; then pass "ufw: правила local-ai есть"; else fail "ufw: нет правил local-ai — ./bootstrap.sh lenovo-node --skip-setup"; fi
  else
    info "ufw: проверка требует sudo — sudo ufw status numbered"
  fi
}

# run_check [РОЛЬ]
run_check() {
  local role="$1"
  [ -n "$role" ] || role="$(kv_get "$MARKER_FILE" ROLE)"
  [ -n "$role" ] || die "роль машины неизвестна: ./bootstrap.sh check --role workstation|mac-node|lenovo-node"
  step "Проверка: $role"
  case "$role" in
    workstation) check_workstation ;;
    mac-node) check_mac_node ;;
    lenovo-node) check_lenovo_node ;;
    *) die "неизвестная роль «${role}» в $MARKER_FILE" ;;
  esac
  echo
  if [ "$CHECK_FAILS" -eq 0 ]; then
    echo "Всё в порядке."
  else
    echo "Сбоев: $CHECK_FAILS — см. строки СБОЙ выше."
    exit 1
  fi
}
