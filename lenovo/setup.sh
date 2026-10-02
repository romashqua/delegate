#!/usr/bin/env bash
# Lenovo-узел: Ubuntu 22.04/24.04/26.04 + RTX 4050 6 ГБ + 64 ГБ RAM.
# CUDA toolkit, llama.cpp закреплённого тега под sm_89, Tailscale из apt с проверкой ключа, uv по sha256,
# модели и chat template с закреплённых коммитов в ~/models (NVMe), systemd-сервис, файрвол.
# Запуск: lenovo/setup.sh [--ws-ip <Tailscale-IP рабочего места>]
#   LENOVO_MODELS="flash-next fast laguna" — какие модели качать (по умолчанию flash-next)
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
# shellcheck source=SCRIPTDIR/../lib/common.sh
. "$ROOT/lib/common.sh"
load_versions "$ROOT"
# shellcheck source=SCRIPTDIR/models.sh
. "$ROOT/lenovo/models.sh"

LLAMA_DIR="${LLAMA_DIR:-$HOME/llama.cpp}"
MODELS_DIR="${MODELS_DIR:-$HOME/models}"
LENOVO_MODELS="${LENOVO_MODELS:-flash-next}"
UNIT_DIR="$HOME/.config/systemd/user"
KEY_FILE="$HOME/.config/local-ai/api_key"
BIN_DIR="$HOME/.local/bin"
CUDA_ARCH=89 # RTX 4050 Laptop (Ada)
WS_TS_IP="${WS_TS_IP:-}"

parse_args() {
  while [ $# -gt 0 ]; do
    case "$1" in
      --ws-ip)
        [ $# -ge 2 ] || die "--ws-ip: нужен адрес"
        WS_TS_IP="$2"
        shift 2
        ;;
      *) die "usage: $0 [--ws-ip <Tailscale-IP рабочего места>]" ;;
    esac
  done
}

install_cuda() {
  local ver sha_var sha pkg_var pkg deb driver_major
  export PATH="/usr/local/cuda/bin:$PATH"
  if command -v nvcc >/dev/null; then
    nvcc --version | tail -1
    return 0
  fi
  # shellcheck disable=SC1091
  . /etc/os-release
  ver="${VERSION_ID//./}"
  sha_var="CUDA_KEYRING_SHA256_$ver"
  sha="${!sha_var:-}"
  [ -n "$sha" ] || die "Ubuntu $VERSION_ID: нет sha256 cuda-keyring в versions.env (поддержаны 22.04, 24.04, 26.04)"
  pkg_var="CUDA_PKG_$ver"
  pkg="${!pkg_var:-$CUDA_PKG_DEFAULT}"
  driver_major="$(nvidia-smi --query-gpu=driver_version --format=csv,noheader | head -1 | cut -d. -f1)"
  case "$pkg" in
    cuda-toolkit-13-*) [ "$driver_major" -ge 580 ] || die "$pkg требует драйвер NVIDIA >= 580, стоит $driver_major" ;;
  esac
  deb="$(mktemp --suffix=.deb)"
  curl -fsSL -o "$deb" "https://developer.download.nvidia.com/compute/cuda/repos/ubuntu$ver/x86_64/$CUDA_KEYRING_DEB"
  verify_sha256 "$deb" "$sha"
  sudo dpkg -i "$deb"
  rm -f "$deb"
  sudo apt-get update
  sudo apt-get install -y "$pkg"
  nvcc --version | tail -1
}

# Репозиторий Tailscale вместо curl | sh: ключ подписи сверяется по отпечатку.
install_tailscale() {
  local key fpr pubs keyring=/usr/share/keyrings/tailscale-archive-keyring.gpg
  # shellcheck disable=SC1091
  . /etc/os-release
  key="$(mktemp)"
  curl -fsSL -o "$key" "https://pkgs.tailscale.com/stable/ubuntu/${VERSION_CODENAME}.noarmor.gpg"
  pubs="$(gpg --show-keys --with-colons "$key" 2>/dev/null | grep -c '^pub:' || true)"
  fpr="$(gpg --show-keys --with-colons "$key" 2>/dev/null | awk -F: '/^fpr:/ {print $10; exit}')"
  if [ "$pubs" != "1" ] || [ "$fpr" != "$TAILSCALE_APT_KEY_FPR" ]; then
    die "ключ Tailscale не тот: отпечаток ${fpr:-?} (ключей: $pubs), ожидался $TAILSCALE_APT_KEY_FPR"
  fi
  sudo install -m 644 "$key" "$keyring"
  rm -f "$key"
  echo "deb [signed-by=$keyring] https://pkgs.tailscale.com/stable/ubuntu $VERSION_CODENAME main" |
    sudo tee /etc/apt/sources.list.d/tailscale.list >/dev/null
  sudo apt-get update
  sudo apt-get install -y tailscale
  if tailscale status >/dev/null 2>&1; then
    sudo tailscale set --ssh
  else
    sudo tailscale up --ssh
  fi
  echo "Tailscale-адрес Lenovo: $(tailscale ip -4 | head -1) — впиши в LENOVO_NODE в cluster.env на рабочем месте"
}

# uv из релизного архива с проверкой sha256 вместо curl | sh.
install_uv() {
  local tmp name=uv-x86_64-unknown-linux-gnu
  mkdir -p "$BIN_DIR"
  export PATH="$BIN_DIR:$PATH"
  if command -v uv >/dev/null && [ "$(uv --version | awk '{print $2}')" = "$UV_VERSION" ]; then
    echo "uv $UV_VERSION уже стоит"
    return 0
  fi
  [ "$(uname -m)" = "x86_64" ] || die "в versions.env только sha256 для x86_64"
  tmp="$(mktemp -d)"
  curl -fsSL -o "$tmp/$name.tar.gz" "https://github.com/astral-sh/uv/releases/download/$UV_VERSION/$name.tar.gz"
  verify_sha256 "$tmp/$name.tar.gz" "$UV_LINUX_X86_64_SHA256"
  tar -xzf "$tmp/$name.tar.gz" -C "$tmp"
  install -m 755 "$tmp/$name/uv" "$tmp/$name/uvx" "$BIN_DIR/"
  rm -rf "$tmp"
  uv --version
}

download_models() {
  local choice
  for choice in $LENOVO_MODELS; do
    select_lenovo_model "$choice"
    step "Модель $choice: $MODEL_REPO@${MODEL_REV:0:12}"
    fetch_model "$MODEL_REPO" "$MODEL_REV" "$MODELS_DIR/$MODEL_SUBDIR" "${MODEL_SPECS[@]}"
  done
}

install_service() {
  mkdir -p "$UNIT_DIR"
  cp "$ROOT/lenovo/local-ai-node.service" "$UNIT_DIR/"
  systemctl --user daemon-reload
  sudo loginctl enable-linger "$USER"
}

check_key() {
  if [ -e "$KEY_FILE" ]; then
    require_secret_file "$KEY_FILE"
    echo "ключ кластера на месте: $KEY_FILE"
  else
    echo "ключа кластера нет: скопируй его с рабочего места в $KEY_FILE (README, шаг 3)"
  fi
}

parse_args "$@"

step "GPU и драйвер"
command -v nvidia-smi >/dev/null || die "нет драйвера NVIDIA: sudo ubuntu-drivers install && sudo reboot, потом запусти скрипт снова"
nvidia-smi --query-gpu=name,memory.total,driver_version --format=csv,noheader

step "Пакеты"
sudo apt-get update
sudo apt-get install -y build-essential cmake git curl ca-certificates gnupg ufw

step "CUDA toolkit"
install_cuda

step "llama.cpp $LLAMA_CPP_TAG с CUDA (sm_$CUDA_ARCH)"
build_llama_cpp "$LLAMA_DIR" -DGGML_CUDA=ON -DCMAKE_CUDA_ARCHITECTURES="$CUDA_ARCH"
require_llama_version "$LLAMA_DIR/build/bin/llama-server"

step "Tailscale (сеть кластера и SSH с рабочего места)"
install_tailscale

step "uv $UV_VERSION"
install_uv

download_models

step "Chat template $CHAT_TEMPLATE_REPO@${CHAT_TEMPLATE_REV:0:12}"
fetch_chat_template "$MODELS_DIR"

step "systemd-сервис (пользовательский, стартует без входа в систему)"
install_service

"$ROOT/lenovo/power.sh" apply

step "Ключ кластера"
check_key

if [ -n "$WS_TS_IP" ]; then
  "$ROOT/lenovo/firewall.sh" "$WS_TS_IP"
else
  step "Файрвол пропущен"
  echo "Запусти, когда знаешь Tailscale-адрес рабочего места: $ROOT/lenovo/firewall.sh <IP>"
fi

printf '\nГотово. Когда ключ скопирован с рабочего места:\n  systemctl --user enable --now local-ai-node\n'
