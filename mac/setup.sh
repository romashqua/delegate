#!/usr/bin/env bash
# Mac-узел (MacBook Pro M2 Max, 32 ГБ): llama.cpp (Metal) не старше закреплённого тега,
# Qwen3.8-27B и исправленный chat template с закреплённых коммитов, проверка ключа кластера.
#   mac/setup.sh                       установка узла
#   mac/setup.sh wired-limit [МБ|off]  по желанию: поднять лимит памяти GPU (по умолчанию RAM − 6 ГБ)
# Модели — в ~/models на NVMe: ~19 ГБ, бюджет 20–45 ГБ. Версии и суммы — в versions.env.
# Совместим с bash 3.2. Повторный запуск безопасен: готовые шаги пропускаются.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
# shellcheck source=SCRIPTDIR/../lib/common.sh
. "$ROOT/lib/common.sh"
load_versions "$ROOT"

MODELS_DIR="${MODELS_DIR:-$HOME/models}"
LLAMA_DIR="${LLAMA_DIR:-$HOME/llama.cpp}"
CONFIG_DIR="$HOME/.config/local-ai"
KEY_FILE="$CONFIG_DIR/api_key"
WIRED_PLIST=/Library/LaunchDaemons/local.local-ai.wired-limit.plist
MACOS_RESERVE_MB=6144
MACOS_MIN_MB=4096
WIRED_MIN_MB=8192

install_llama_cpp() {
  local bin ver
  command -v brew >/dev/null || die "нужен Homebrew: https://brew.sh"
  brew list --formula llama.cpp >/dev/null 2>&1 || brew install llama.cpp
  bin="$(brew --prefix)/bin/llama-server"
  ver="$(llama_version "$bin")"
  if [ -z "$ver" ] || ! version_ge "$ver" "$LLAMA_CPP_MIN_VERSION"; then
    brew upgrade llama.cpp || warn "brew upgrade llama.cpp не удался"
    ver="$(llama_version "$bin")"
  fi
  if [ -n "$ver" ] && version_ge "$ver" "$LLAMA_CPP_MIN_VERSION"; then
    echo "Homebrew llama.cpp $ver (нужно >= $LLAMA_CPP_MIN_VERSION) — подходит"
    return 0
  fi
  warn "Homebrew даёт llama.cpp ${ver:-старой версии}: собираю $LLAMA_CPP_TAG в $LLAMA_DIR (Metal)"
  xcode-select -p >/dev/null 2>&1 || die "нужны Command Line Tools: xcode-select --install"
  command -v cmake >/dev/null || brew install cmake
  build_llama_cpp "$LLAMA_DIR"
  require_llama_version "$LLAMA_DIR/build/bin/llama-server"
}

check_node_key() {
  install -d -m 700 "$CONFIG_DIR"
  chmod 700 "$CONFIG_DIR"
  if [ -e "$KEY_FILE" ]; then
    require_secret_file "$KEY_FILE"
    echo "ключ кластера на месте: $KEY_FILE"
  else
    echo "ключа нет: скопируй его с рабочего места в $KEY_FILE с правами 600 (README, шаг 3)"
  fi
}

show_tailscale() {
  local ip
  if [ -z "$(tailscale_cli)" ]; then
    echo "Поставь Tailscale: App Store или https://tailscale.com/download/mac"
    return 0
  fi
  ip="$(tailscale_ipv4)"
  if [ -n "$ip" ]; then
    echo "Tailscale-адрес узла: $ip — впиши MAC_NODE=$ip:8080 в cluster.env на рабочем месте"
  else
    echo "Tailscale стоит, но не залогинен: открой приложение и войди"
  fi
}

power_hints() {
  cat <<'EOF'
Пока работает mac/node.sh up, caffeinate не даёт Mac уснуть и погасить экран (крышка открыта).
По желанию, чтобы узел не засыпал и сам по себе (нужен sudo):
  sudo pmset -c sleep 0 displaysleep 0 disksleep 0   # от сети: не спать, не гасить экран и диск
  sudo pmset -a disablesleep 1                       # не спать и с закрытой крышкой
ВНИМАНИЕ: с disablesleep 1 закрытый Mac в сумке не уснёт и перегреется. Вернуть: sudo pmset -a disablesleep 0
EOF
}

wired_limit_hint() {
  local total_mb
  total_mb=$(($(sysctl -n hw.memsize) / 1048576))
  echo "RAM: $total_mb МБ. С CTX=65536 (2 × 32K) Qwen3.8-27B влезает в лимит GPU macOS по умолчанию."
  echo "Для CTX=131072 (2 × 64K) или MTP=1 подними лимит: $0 wired-limit  (вернуть: $0 wired-limit off)"
}

# Лимит памяти, которую GPU может закрепить за собой. sysctl сбрасывается при перезагрузке,
# поэтому значение закрепляет LaunchDaemon. Только по явной команде.
wired_limit() {
  local arg="${1:-}" total_mb mb tmp
  total_mb=$(($(sysctl -n hw.memsize) / 1048576))
  if [ "$arg" = "off" ]; then
    sudo rm -f "$WIRED_PLIST"
    sudo sysctl iogpu.wired_limit_mb=0
    echo "лимит GPU возвращён к значению macOS по умолчанию, LaunchDaemon удалён"
    return 0
  fi
  mb="${arg:-$((total_mb - MACOS_RESERVE_MB))}"
  case "$mb" in
    '' | *[!0-9]*) die "wired-limit: нужно число МБ или off" ;;
  esac
  if [ "$mb" -lt "$WIRED_MIN_MB" ] || [ "$mb" -gt $((total_mb - MACOS_MIN_MB)) ]; then
    die "wired-limit $mb МБ вне $WIRED_MIN_MB..$((total_mb - MACOS_MIN_MB)): macOS нужно не меньше 4 ГБ"
  fi
  echo "GPU сможет занять до $mb МБ из $total_mb МБ, остальным программам останется $((total_mb - mb)) МБ."
  echo "При нехватке macOS начнёт сжимать и выгружать память. Вернуть: $0 wired-limit off"
  sudo sysctl iogpu.wired_limit_mb="$mb"
  tmp="$(mktemp)"
  cat >"$tmp" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>local.local-ai.wired-limit</string>
  <key>ProgramArguments</key>
  <array>
    <string>/usr/sbin/sysctl</string>
    <string>iogpu.wired_limit_mb=$mb</string>
  </array>
  <key>RunAtLoad</key>
  <true/>
</dict>
</plist>
EOF
  plutil -lint "$tmp" >/dev/null
  sudo install -m 644 -o root -g wheel "$tmp" "$WIRED_PLIST"
  rm -f "$tmp"
  echo "закреплено после перезагрузки: $WIRED_PLIST"
}

setup_node() {
  step "llama.cpp >= $LLAMA_CPP_MIN_VERSION"
  install_llama_cpp

  step "uv (для hf CLI)"
  command -v uv >/dev/null || brew install uv
  uv --version

  step "Модель $QWEN27_REPO@${QWEN27_REV:0:12}: UD-Q4_K_XL (17.6 ГБ) и MTP-голова (1.4 ГБ)"
  fetch_model "$QWEN27_REPO" "$QWEN27_REV" "$MODELS_DIR/qwen3.8-27b" \
    "Qwen3.8-27B-UD-Q4_K_XL.gguf:17559178144" \
    "MTP/mtp-Qwen3.8-27B-Q4_0.gguf:1369590656"

  step "Chat template $CHAT_TEMPLATE_REPO@${CHAT_TEMPLATE_REV:0:12}"
  fetch_chat_template "$MODELS_DIR"

  step "Ключ кластера"
  check_node_key

  step "Память GPU"
  wired_limit_hint

  step "Сон и экран"
  power_hints

  step "Tailscale"
  show_tailscale

  printf '\nГотово. Запуск узла: %s/mac/node.sh up\n' "$ROOT"
}

[ "$(uname -s)" = "Darwin" ] || die "этот скрипт для macOS"
[ "$(uname -m)" = "arm64" ] || die "нужен Mac на Apple Silicon"
case "${1:-}" in
  "") setup_node ;;
  wired-limit) wired_limit "${2:-}" ;;
  *) die "usage: $0 | $0 wired-limit [МБ|off]" ;;
esac
