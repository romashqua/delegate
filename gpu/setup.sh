#!/usr/bin/env bash
# GPU-узел: общий Linux-сервер с RTX 4090 24 ГБ (Ubuntu 22.04, CUDA toolkit уже стоит в /usr/local/cuda).
# Сервер общий, поэтому скрипт не трогает систему: без apt, CUDA, VPN, файрвола и настроек питания.
# Всё ставится в $HOME: llama.cpp закреплённого тега под sm_89, uv по sha256, модели и chat template
# с закреплённых коммитов, пользовательский systemd-сервис. Сеть — прямая, узел слушает адрес сервера.
# Запуск: gpu/setup.sh   (GPU_QUANTS_FETCH="q4_k_xl q4_k_s" — какие кванты качать, по умолчанию оба)
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
# shellcheck source=SCRIPTDIR/../lib/common.sh
. "$ROOT/lib/common.sh"
load_versions "$ROOT"
# shellcheck source=SCRIPTDIR/models.sh
. "$ROOT/gpu/models.sh"

LLAMA_DIR="${LLAMA_DIR:-$HOME/llama.cpp}"
MODELS_DIR="${MODELS_DIR:-$HOME/models}"
GPU_QUANTS_FETCH="${GPU_QUANTS_FETCH:-$GPU_QUANTS}"
UNIT_DIR="$HOME/.config/systemd/user"
KEY_FILE="$HOME/.config/local-ai/api_key"
BIN_DIR="$HOME/.local/bin"
CUDA_HOME="${CUDA_HOME:-/usr/local/cuda}"
CUDA_ARCH=89 # RTX 4090 (Ada)

step "GPU и CUDA"
command -v nvidia-smi >/dev/null || die "нет драйвера NVIDIA"
nvidia-smi --query-gpu=name,memory.total,memory.used,driver_version --format=csv,noheader
[ -x "$CUDA_HOME/bin/nvcc" ] || die "нет $CUDA_HOME/bin/nvcc: укажи CUDA_HOME"
"$CUDA_HOME/bin/nvcc" --version | tail -1
for tool in cmake git g++ curl; do
  command -v "$tool" >/dev/null || die "нет $tool: попроси администратора сервера поставить"
done

step "llama.cpp $LLAMA_CPP_TAG с CUDA (sm_$CUDA_ARCH)"
export CUDACXX="$CUDA_HOME/bin/nvcc"
build_llama_cpp "$LLAMA_DIR" -DGGML_CUDA=ON -DCMAKE_CUDA_ARCHITECTURES="$CUDA_ARCH"
require_llama_version "$LLAMA_DIR/build/bin/llama-server"

step "uv $UV_VERSION"
install_uv "$BIN_DIR"

for quant in $GPU_QUANTS_FETCH; do
  step "Модель $QWEN27_REPO@${QWEN27_REV:0:12}: $quant"
  fetch_model "$QWEN27_REPO" "$QWEN27_REV" "$MODELS_DIR/$GPU_MODEL_SUBDIR" "$(gpu_model_spec "$quant")"
done
step "MTP-голова"
fetch_model "$QWEN27_REPO" "$QWEN27_REV" "$MODELS_DIR/$GPU_MODEL_SUBDIR" "$GPU_MTP_SPEC"

step "Chat template $CHAT_TEMPLATE_REPO@${CHAT_TEMPLATE_REV:0:12}"
fetch_chat_template "$MODELS_DIR"

step "systemd-сервис (пользовательский)"
mkdir -p "$UNIT_DIR"
cp "$ROOT/gpu/local-ai-node.service" "$UNIT_DIR/"
systemctl --user daemon-reload
if [ "$(loginctl show-user "$USER" -p Linger --value 2>/dev/null)" != yes ]; then
  echo "Чтобы узел жил без входа по SSH, один раз выполни: sudo loginctl enable-linger $USER"
fi

step "Ключ кластера"
if [ -e "$KEY_FILE" ]; then
  require_secret_file "$KEY_FILE"
  echo "ключ кластера на месте: $KEY_FILE"
else
  echo "ключа кластера нет: скопируй его с рабочего места в $KEY_FILE (chmod 600)"
fi
echo "Запуск: systemctl --user enable --now local-ai-node; адрес узла впиши в GPU_NODE в cluster.env"
