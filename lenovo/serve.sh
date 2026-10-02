#!/usr/bin/env bash
# Lenovo-узел: llama-server на Tailscale-адресе, без ключа API не отвечает.
# По умолчанию Qwen3.8-Flash-Next; MODEL_CHOICE=fast — Qwen3.6-35B-A3B, MODEL_CHOICE=laguna — Laguna S 2.1.
# Внимание, плотные слои и KV-кэш — на RTX 4050 (--fit раскладывает сам), эксперты MoE — в RAM.
set -euo pipefail
umask 077

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
# shellcheck source=SCRIPTDIR/../lib/common.sh
. "$ROOT/lib/common.sh"
load_versions "$ROOT"
# shellcheck source=SCRIPTDIR/models.sh
. "$ROOT/lenovo/models.sh"

LLAMA_SERVER="${LLAMA_SERVER:-$HOME/llama.cpp/build/bin/llama-server}"
MODELS_DIR="${MODELS_DIR:-$HOME/models}"
MODEL_CHOICE="${MODEL_CHOICE:-flash-next}"
KEY_FILE="${KEY_FILE:-$HOME/.config/local-ai/api_key}"
ALIAS="${LENOVO_MODEL:-qwen3.8-flash-next}" # = LENOVO_MODEL в cluster.env на рабочем месте
PORT="${PORT:-8080}"
CTX="${CTX:-131072}" # делится между слотами: 2 × 64K
SLOTS="${SLOTS:-2}"
KV_TYPE="${KV_TYPE:-q8_0}"
REASONING="${REASONING:-medium}"
CACHE_RAM="${CACHE_RAM:-2048}" # МиБ RAM под кэш промптов; RAM нужна весам и n-gram-таблице
CTX_CHECKPOINTS="${CTX_CHECKPOINTS:-8}"
HOST="${HOST:-$(tailscale ip -4 2>/dev/null | head -1 || true)}"

[ -n "$HOST" ] || die "нет Tailscale-адреса: sudo tailscale up"
[ -x "$LLAMA_SERVER" ] || die "нет $LLAMA_SERVER — запусти lenovo/setup.sh"
require_llama_version "$LLAMA_SERVER"
select_lenovo_model "$MODEL_CHOICE"
MODEL="$(model_main_file "$MODELS_DIR")"
[ -f "$MODEL" ] || die "нет модели $MODEL — LENOVO_MODELS=$MODEL_CHOICE lenovo/setup.sh"
require_secret_file "$KEY_FILE"

if [ -r /proc/meminfo ]; then
  available_gb=$(($(awk '/^MemAvailable:/ {print $2}' /proc/meminfo) / 1048576))
  if [ "$available_gb" -lt "$MODEL_RESIDENT_GB" ]; then
    warn "свободно ${available_gb} ГБ RAM, а $MODEL_CHOICE держит в памяти ~${MODEL_RESIDENT_GB} ГБ: будет подкачка с NVMe"
  fi
fi

# Загрузка весов:
# --load-mode mmap — веса отображаются из файла, а не копируются в RAM. --no-mmap (в этой версии
#   --load-mode none) НЕ ставить: тогда n-gram-шард Flash-Next (28.8 ГБ) целиком ляжет в RAM,
#   и вместе с 47 ГБ весов это больше 64 ГБ. mlock тоже нельзя: он закрепил бы оба шарда.
# --lazy-mode on — строки n-gram-таблицы читаются с NVMe по требованию (нужен mmap).
# --fit on — сам делит слои и экспертов между 6 ГБ VRAM и RAM при заданном -c.
args=(
  -m "$MODEL" --alias "$ALIAS" --tags "$MODEL_TAG"
  --host "$HOST" --port "$PORT" --api-key-file "$KEY_FILE"
  -c "$CTX" -np "$SLOTS" -fa on -ctk "$KV_TYPE" -ctv "$KV_TYPE"
  --load-mode mmap --lazy-mode on --fit on
  --jinja "${SAMPLING[@]}"
  --ctx-checkpoints "$CTX_CHECKPOINTS" --cache-ram "$CACHE_RAM"
  --no-webui --cors-origins localhost
)
if model_uses_qwen_template; then
  # Системные сообщения посреди диалога (Claude Code >= 2.1.208) ломают штатный шаблон Qwen: llama.cpp #27367.
  template="$(require_chat_template "$MODELS_DIR")"
  args+=(--chat-template-file "$template" --reasoning-format deepseek)
fi
if [ "$MODEL_QWEN38" = "1" ]; then
  args+=(--reasoning-effort "$REASONING")
fi
# Ручная раскладка вместо --fit: N_CPU_MOE=48 (все эксперты в RAM), затем уменьшай, пока хватает VRAM.
if [ -n "${N_CPU_MOE:-}" ]; then
  args+=(-ngl all --n-cpu-moe "$N_CPU_MOE")
fi
if [ -n "${THREADS:-}" ]; then
  args+=(--threads "$THREADS")
fi
if [ -n "${UBATCH:-}" ]; then
  args+=(-ub "$UBATCH")
fi

echo "local-ai: $MODEL_CHOICE ($MODEL_TAG) на $HOST:$PORT как $ALIAS, ctx $CTX × $SLOTS слота"
scrub_env
exec "$LLAMA_SERVER" "${args[@]}"
