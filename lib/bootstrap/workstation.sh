# shellcheck shell=bash
# ./bootstrap.sh workstation: Mac с Claude Code, delegate и шлюзом LiteLLM к NVIDIA (моделей не запускает).
# Нужны lib/common.sh и lib/bootstrap/common.sh. Совместимо с bash 3.2.

NVIDIA_PROBE_URL=https://integrate.api.nvidia.com/v1/models

ws_prerequisites() {
  local ip
  step "[1/7] Проверка окружения"
  is_macos || die "роль workstation — для macOS"
  require_cmds "curl:входит в macOS" "openssl:входит в macOS" "git:xcode-select --install"
  if command -v uv >/dev/null 2>&1 || command -v brew >/dev/null 2>&1; then
    echo "  есть   uv или Homebrew"
  else
    die "нужен Homebrew (https://brew.sh): через него ставится uv"
  fi
  if python3 -c 'import sys; sys.exit(sys.version_info < (3, 11))' >/dev/null 2>&1; then
    echo "  есть   $(python3 -V 2>&1)"
  else
    warn "delegate нужен python3 >= 3.11 в PATH: brew install python@3.12"
  fi
  if command -v claude >/dev/null 2>&1 || [ -x "$HOME/.local/bin/claude" ]; then
    echo "  есть   claude"
  else
    warn "нет Claude Code CLI: исполнители delegate работают через claude -p"
  fi
  ip="$(tailscale_ipv4)"
  if [ -n "$ip" ]; then echo "  есть   Tailscale, адрес $ip"; else warn "$(tailscale_hint) — узлы не будут видны"; fi
}

ws_run_setup() {
  step "[2/7] workstation/setup.sh: uv, LiteLLM, ключ кластера, ключ NVIDIA, cluster.env, delegate"
  if [ "$1" = "1" ]; then
    echo "пропущено (--skip-setup)"
    [ -f "$ROOT/cluster.env" ] || die "нет cluster.env: запусти без --skip-setup"
    [ -f "$KEY_FILE" ] || die "нет ключа кластера: запусти без --skip-setup"
    return 0
  fi
  "$ROOT/workstation/setup.sh"
}

# ws_set_node VAR ПОДПИСЬ ФЛАГ [имя|IP[:порт] из опции]
ws_set_node() {
  local var="$1" label="$2" flag="$3" input="$4" env_file="$ROOT/cluster.env"
  local current example shown addr port
  current="$(kv_get "$env_file" "$var")"
  example="$(kv_get "$ROOT/cluster.env.example" "$var")"
  if [ -z "$input" ]; then
    shown="${current:-пусто}"
    [ "$current" != "$example" ] || shown="$current — пример из шаблона, не настроен"
    input="$(ask_line "$label: имя в Tailscale или IP (сейчас $shown; Enter — оставить): ")"
  fi
  if [ -z "$input" ]; then
    if [ -z "$current" ] || [ "$current" = "$example" ]; then
      warn "$var не настроен. Позже: ./bootstrap.sh workstation --skip-setup $flag <имя>"
    else
      echo "$var=$current — без изменений"
    fi
    return 0
  fi
  port="$NODE_PORT"
  case "$input" in
    *:*)
      port="${input##*:}"
      input="${input%:*}"
      ;;
  esac
  printf '%s' "$port" | grep -Eq '^[0-9]{1,5}$' || die "$var: порт «${port}» — не число"
  addr="$(resolve_ts_addr "$input")"
  is_tailscale_ipv4 "$addr" || warn "$addr — не Tailscale-адрес (100.64.0.0/10), а узел слушает только Tailscale"
  if [ "$addr:$port" = "$current" ]; then
    echo "$var=$current — без изменений"
    return 0
  fi
  kv_set "$env_file" "$var" "$addr:$port"
  echo "$var=$addr:$port записан в cluster.env"
}

ws_cluster_env() {
  step "[3/7] cluster.env: адреса узлов"
  ws_set_node MAC_NODE "M2 Max (mac-node)" --mac-host "$1"
  ws_set_node LENOVO_NODE "Lenovo (lenovo-node)" --lenovo-host "$2"
}

ws_key_hint() {
  step "[4/7] Ключ кластера на узлы"
  validate_key_file "$KEY_FILE"
  cat <<'EOF'
Ключ лежит в ~/.config/local-ai/api_key (права 600). Здесь он не печатается, чтобы не попасть в логи.
Он один на весь кластер и нужен на M2 Max и на Lenovo:
  1. здесь, в своём терминале:  cat ~/.config/local-ai/api_key
     (или pbcopy < ~/.config/local-ai/api_key — сразу в буфер обмена, без вывода на экран)
  2. на узле ./bootstrap.sh mac-node или ./bootstrap.sh lenovo-node спросит ключ — вставь строку (ввод скрыт).
Заменить ключ на узле: ./bootstrap.sh <роль> --skip-setup --replace-key
EOF
}

explain_geo_block() {
  cat <<EOF
NVIDIA Build недоступен из этой сети: HTTP $1 (гео-блок). Шлюз не запускаю: без выхода за рубеж он бесполезен.
Кластер работает и так, локально: исполнители mac и lenovo, ревью — M2 Max.
Шлюзу нужен выход за рубеж, подойдёт любой вариант:
  1. Системный VPN на этом Mac. Включи его и запусти: ./bootstrap.sh workstation --skip-setup
  2. Прокси только для шлюза (остальной трафик пойдёт напрямую), проверка и запуск через него:
       HTTPS_PROXY=http://<хост>:<порт> ./bootstrap.sh workstation --skip-setup
     Вручную: HTTPS_PROXY=http://<хост>:<порт> $ROOT/workstation/gateway.sh up
  3. Tailscale exit node за рубежом: меню Tailscale -> Exit Node или
       tailscale set --exit-node=<узел> --exit-node-allow-lan-access
     Через него пойдёт весь интернет-трафик этого Mac; узлы кластера остаются доступны.
Регистрации и ключу на build.nvidia.com тоже нужен выход за рубеж.
EOF
}

# Проверка доступа к NVIDIA с ключом (если он из безопасных символов): 451/403 — гео-блок.
nvidia_probe() {
  local key_file=""
  if read_secret "$NVIDIA_KEY_FILE" | grep -Eq '^[A-Za-z0-9._~+/=-]+$'; then key_file="$NVIDIA_KEY_FILE"; fi
  http_code "$NVIDIA_PROBE_URL" "$key_file"
}

ws_gateway_up() {
  "$ROOT/workstation/gateway.sh" up || warn "шлюз не поднялся: $ROOT/workstation/gateway.sh logs"
}

ws_gateway() {
  local code
  step "[5/7] Шлюз LiteLLM -> NVIDIA Build (бесплатное облако)"
  if [ ! -e "$NVIDIA_KEY_FILE" ]; then
    echo "Ключа NVIDIA нет ($NVIDIA_KEY_FILE): облако выключено, кластер работает на mac и lenovo."
    echo "Позже: положи ключ nvapi-... в этот файл с правами 600 и запусти ./bootstrap.sh workstation --skip-setup"
    return 0
  fi
  require_secret_file "$NVIDIA_KEY_FILE"
  code="$(nvidia_probe)"
  case "$code" in
    2??)
      echo "NVIDIA Build отвечает (HTTP $code)"
      ws_gateway_up
      ;;
    451 | 403)
      explain_geo_block "$code"
      "$ROOT/workstation/gateway.sh" status || true
      ;;
    401) warn "NVIDIA отверг ключ (HTTP 401): проверь $NVIDIA_KEY_FILE. Шлюз не запускаю" ;;
    000) warn "нет связи с integrate.api.nvidia.com: шлюз не запускаю. Проверь сеть и запусти снова" ;;
    *)
      warn "NVIDIA ответил HTTP $code — всё равно запускаю шлюз, проверь $ROOT/workstation/gateway.sh logs"
      ws_gateway_up
      ;;
  esac
}

delegate_bin() {
  if command -v delegate >/dev/null 2>&1; then
    command -v delegate
  elif [ -x "$HOME/.local/bin/delegate" ]; then
    echo "$HOME/.local/bin/delegate"
  fi
}

ws_delegate_status() {
  local bin
  step "[6/7] delegate status"
  bin="$(delegate_bin)"
  if [ -z "$bin" ]; then
    echo "delegate не найден — пропускаю (его ставит workstation/setup.sh в ~/.local/bin)"
    return 0
  fi
  "$bin" status || warn "delegate status завершился с кодом $? — смотри вывод выше"
}

claude_integration_installed() {
  local link="$HOME/.claude/skills/local-team" md="$HOME/.claude/CLAUDE.md"
  [ -L "$link" ] && [ "$(readlink "$link")" = "$ROOT/claude/skills/local-team" ] &&
    [ -f "$md" ] && grep -qxF "@$ROOT/claude/ARCHITECT.md" "$md"
}

ws_claude_install() {
  step "[7/7] Claude Code: skill local-team и правило архитектора"
  if claude_integration_installed; then
    echo "уже подключено"
    return 0
  fi
  echo "claude/install.sh допишет строку @$ROOT/claude/ARCHITECT.md в глобальный ~/.claude/CLAUDE.md"
  echo "и создаст ссылку ~/.claude/skills/local-team. Это меняет поведение всех сессий Claude Code."
  echo "Убрать потом: $ROOT/claude/install.sh --uninstall"
  if ask_yes_no "Подключить?"; then
    "$ROOT/claude/install.sh"
  else
    echo "пропущено. Позже: $ROOT/claude/install.sh"
  fi
}

ws_summary() {
  local ip
  ip="$(tailscale_ipv4)"
  step "Дальше"
  cat <<EOF
На M2 Max:   cd ~/local-ai && ./bootstrap.sh mac-node
На Lenovo:   cd ~/local-ai && ./bootstrap.sh lenovo-node --workstation-ip ${ip:-<tailscale ip -4 на этом Mac>}
Потом здесь: ./bootstrap.sh workstation --skip-setup --mac-host <имя M2 Max> --lenovo-host <имя Lenovo>
             (или просто delegate status, если адреса узлов уже в cluster.env)
Проверка любой машины: ./bootstrap.sh check
EOF
}

# bootstrap_workstation MAC_HOST LENOVO_HOST SKIP_SETUP
bootstrap_workstation() {
  ws_prerequisites
  save_role workstation
  ws_run_setup "$3"
  ws_cluster_env "$1" "$2"
  ws_key_hint
  ws_gateway
  ws_delegate_status
  ws_claude_install
  ws_summary
}
