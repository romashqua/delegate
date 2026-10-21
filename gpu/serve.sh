#!/usr/bin/env bash
# GPU-узел: llama-server на адресе сервера в общей сети (прямая связность, без VPN), без ключа API не отвечает.
# Qwen3.8-27B (та же модель, что на Mac) целиком в VRAM RTX 4090. Карта общая: соседи держат ~5 ГБ,
# поэтому --fit сам снимает слои на CPU, если VRAM не хватает, а FIT_TARGET оставляет им запас.
set -euo pipefail
umask 077

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
# shellcheck source=SCRIPTDIR/../lib/common.sh
. "$ROOT/lib/common.sh"
load_versions "$ROOT"
# shellcheck source=SCRIPTDIR/models.sh
. "$ROOT/gpu/models.sh"

LLAMA_SERVER="${LLAMA_SERVER:-$HOME/llama.cpp/build/bin/llama-server}"
MODELS_DIR="${MODELS_DIR:-$HOME/models}"
KEY_FILE="${KEY_FILE:-$HOME/.config/local-ai/api_key}"
ALIAS="${GPU_MODEL:-qwen3.8-27b}" # = GPU_MODEL в cluster.env на рабочем месте
PORT="${PORT:-8080}"
QUANT="${QUANT:-q4_k_s}"
# Делится между слотами; delegate нужно >= ~65K на слот. Замер 21 окт при соседях 4.8 ГБ (генерация, первый
# запрос): 1×64k и 1×80k — 52 ток/с; 1×96k — 34, 1×128k — 17, 2×128k и 2×96k общим пулом — 16–26 (--fit снимает слои на CPU).
# Замер 21 окт после освобождения памяти (соседи 1.7 ГБ, занято 21.8 из 24.5 ГБ): 1×128k — 51.8 ток/с, слои на GPU.
# Соседи снова больше ~4 ГБ — --fit уведёт слои на CPU и скорость упадёт втрое: тогда CTX=81920.
CTX="${CTX:-131072}"
SLOTS="${SLOTS:-1}"
KVU="${KVU:-0}" # 1 — общий KV-пул: каждый слот берёт до CTX, пока сумма слотов в него влезает
KV_TYPE="${KV_TYPE:-q8_0}"
REASONING="${REASONING:-medium}"
THINK_BUDGET="${THINK_BUDGET:-2048}" # потолок рассуждений на ход агента (см. mac/node.sh); -1 — без ограничения
CACHE_RAM="${CACHE_RAM:-8192}"       # МиБ RAM под кэш промптов: на сервере 186 ГБ
CTX_CHECKPOINTS="${CTX_CHECKPOINTS:-8}"
UBATCH="${UBATCH:-2048}"
# Замер 21 окт, новый код (1200 токенов, без рассуждений): MTP=1 — 39 ток/с при 85% принятых черновиков,
# MTP=0 — 52 ток/с; без спекуляции тоже 52, на повторяющемся тексте n-gram даёт до 210. Prefill ~1950 ток/с.
MTP="${MTP:-0}"                 # 1 — draft-mtp, +1.4 ГБ VRAM; на 4090 медленнее
SPEC="${SPEC:-ngram-mod}"       # n-gram-черновик из контекста, ответ не меняется; none — выключить
FIT_TARGET="${FIT_TARGET:-512}" # МиБ VRAM, которые --fit оставляет свободными (соседям по серверу)
HOST="${HOST:-$(lan_ipv4)}"

[ -n "$HOST" ] || die "не нашёл адрес сервера: задай HOST"
[ -x "$LLAMA_SERVER" ] || die "нет $LLAMA_SERVER — запусти gpu/setup.sh"
require_llama_version "$LLAMA_SERVER"
spec="$(gpu_model_spec "$QUANT")"
MODEL="$MODELS_DIR/$GPU_MODEL_SUBDIR/${spec%:*}"
MTP_MODEL="$MODELS_DIR/$GPU_MODEL_SUBDIR/${GPU_MTP_SPEC%:*}"
[ -f "$MODEL" ] || die "нет модели $MODEL — GPU_QUANTS_FETCH=$QUANT gpu/setup.sh"
require_secret_file "$KEY_FILE"
template="$(require_chat_template "$MODELS_DIR")"

# Флаги — как на Mac (mac/node.sh): исправленный шаблон чата, семплинг thinking из карточки Qwen3.8-27B,
# наружу только API (--no-webui, без --tools).
args=(
  -m "$MODEL" --alias "$ALIAS" --tags "qwen3.8-27b-ud-$QUANT"
  --host "$HOST" --port "$PORT" --api-key-file "$KEY_FILE"
  -c "$CTX" -np "$SLOTS" -fa on -ctk "$KV_TYPE" -ctv "$KV_TYPE"
  --load-mode mmap --fit on --fit-target "$FIT_TARGET" -ub "$UBATCH"
  --jinja --chat-template-file "$template" --reasoning-format deepseek --reasoning-effort "$REASONING"
  --reasoning-budget "$THINK_BUDGET" --reasoning-budget-message "Thinking budget reached: stop deliberating and take the next concrete step now."
  --temp 1.0 --top-p 0.95 --top-k 20 --min-p 0 --presence-penalty 0
  --ctx-checkpoints "$CTX_CHECKPOINTS" --cache-ram "$CACHE_RAM"
  --no-webui --cors-origins localhost
)
spec_types=()
if [ "$MTP" = "1" ]; then
  [ -f "$MTP_MODEL" ] || die "нет MTP-головы $MTP_MODEL — запусти gpu/setup.sh"
  spec_types+=(draft-mtp)
  args+=(--spec-draft-n-max 2 -md "$MTP_MODEL")
fi
[ "$SPEC" = "none" ] || spec_types+=("$SPEC")
if [ "${#spec_types[@]}" -gt 0 ]; then
  args+=(--spec-type "$(IFS=,; echo "${spec_types[*]}")")
fi

if [ "$KVU" = "1" ]; then
  args+=(--kv-unified)
fi

echo "local-ai: Qwen3.8-27B $QUANT на $HOST:$PORT как $ALIAS, ctx $CTX × $SLOTS слот(а), KVU=$KVU, MTP=$MTP"
scrub_env
exec "$LLAMA_SERVER" "${args[@]}"
