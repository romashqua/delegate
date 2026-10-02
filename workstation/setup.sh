#!/usr/bin/env bash
# Рабочее место — Mac, на котором работают Claude Code и delegate (сам моделей не запускает):
# uv, LiteLLM-прокси закреплённой версии, ключ кластера, ключ NVIDIA, cluster.env, команда delegate.
# Совместим с bash 3.2. Повторный запуск безопасен: готовые шаги пропускаются.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
# shellcheck source=SCRIPTDIR/../lib/common.sh
. "$ROOT/lib/common.sh"
load_versions "$ROOT"

CONFIG_DIR="$HOME/.config/local-ai"
KEY_FILE="$CONFIG_DIR/api_key"
BIN_DIR="$HOME/.local/bin"

install_uv() {
  command -v uv >/dev/null || brew install uv
  uv --version
}

remove_aider() {
  if uv tool list 2>/dev/null | grep -q '^aider-chat '; then
    uv tool uninstall aider-chat
  else
    echo "aider не установлен"
  fi
}

install_litellm() {
  local have
  have="$(uv tool list 2>/dev/null | sed -n 's/^litellm v\([0-9.]*\).*/\1/p')"
  if [ "$have" = "$LITELLM_VERSION" ]; then
    echo "litellm $have уже стоит"
    return 0
  fi
  uv tool install --force --python "$PYTHON_VERSION" --exclude-newer "$PY_EXCLUDE_NEWER" \
    "litellm[proxy]==$LITELLM_VERSION"
}

# Ключ кластера создаётся здесь один раз и копируется на оба узла.
ensure_cluster_key() {
  install -d -m 700 "$CONFIG_DIR"
  chmod 700 "$CONFIG_DIR"
  if [ -e "$KEY_FILE" ]; then
    require_secret_file "$KEY_FILE"
    echo "ключ кластера уже есть: $KEY_FILE"
  else
    (umask 077 && openssl rand -hex 32 >"$KEY_FILE")
    echo "создан $KEY_FILE — скопируй его на M2 Max и Lenovo (README, шаг 3)"
  fi
}

# Необязательный ключ NVIDIA: спрашиваем скрыто, только в терминале; пустой ввод — пропуск.
ask_optional_key() {
  local file="$CONFIG_DIR/$1" label="$2" key=""
  if [ -e "$file" ]; then
    require_secret_file "$file"
    echo "$label: ключ есть ($file)"
    return 0
  fi
  if [ ! -t 0 ]; then
    echo "$label: ключа нет. Положи его в $file с правами 600"
    return 0
  fi
  printf '%s: вставь ключ (ввод скрыт, Enter — пропустить): ' "$label"
  IFS= read -rs key || true
  echo
  if [ -z "$key" ]; then
    echo "пропущено. Позже: положи ключ в $file с правами 600"
    return 0
  fi
  (umask 077 && printf '%s\n' "$key" >"$file")
  echo "сохранён $file"
}

# Новый cluster.env из примера; в существующий дописываются только недостающие переменные.
sync_cluster_env() {
  local env_file="$ROOT/cluster.env" example="$ROOT/cluster.env.example" line name
  if [ ! -f "$env_file" ]; then
    cp "$example" "$env_file"
    echo "создан $env_file — впиши Tailscale-адреса узлов в MAC_NODE и LENOVO_NODE"
    return 0
  fi
  while IFS= read -r line; do
    case "$line" in
      [A-Z]*=*) ;;
      *) continue ;;
    esac
    name="${line%%=*}"
    if ! grep -q "^$name=" "$env_file"; then
      printf '%s\n' "$line" >>"$env_file"
      echo "добавлено в cluster.env: $line"
    fi
  done <"$example"
  echo "cluster.env: $env_file"
}

link_delegate() {
  local entry="$ROOT/delegate/delegate.py"
  [ -f "$entry" ] || die "нет $entry"
  chmod +x "$entry"
  mkdir -p "$BIN_DIR"
  ln -sf "$entry" "$BIN_DIR/delegate"
  case ":$PATH:" in
    *":$BIN_DIR:"*) echo "delegate -> $entry" ;;
    *) echo "delegate -> $entry. Добавь $BIN_DIR в PATH" ;;
  esac
}

show_tailscale() {
  local ip
  if [ -z "$(tailscale_cli)" ]; then
    echo "Поставь Tailscale: App Store или https://tailscale.com/download/mac"
    return 0
  fi
  ip="$(tailscale_ipv4)"
  if [ -n "$ip" ]; then
    echo "Tailscale-адрес рабочего места: $ip — нужен для ACL и файрвола Lenovo (lenovo/firewall.sh $ip)"
  else
    echo "Tailscale стоит, но не залогинен: открой приложение и войди"
  fi
}

[ "$(uname -s)" = "Darwin" ] || die "этот скрипт для macOS"

step "uv"
install_uv

step "aider больше не используется — удаляю"
remove_aider

step "LiteLLM $LITELLM_VERSION (прокси Anthropic -> NVIDIA)"
install_litellm

step "Ключ кластера"
ensure_cluster_key

step "Ключ NVIDIA Build — бесплатное облако (~/.config/local-ai, права 600)"
ask_optional_key nvidia_key "NVIDIA Build (build.nvidia.com -> API Key, ключ nvapi-...)"

step "cluster.env"
sync_cluster_env

step "Команда delegate в $BIN_DIR"
link_delegate

step "Tailscale"
show_tailscale

cat <<EOF

Готово. Дальше (README, «Быстрый старт»):
  прокси NVIDIA:        $ROOT/workstation/gateway.sh up
  проверка кластера:    delegate status
  Claude Code:          $ROOT/claude/install.sh
EOF
