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
PORT="${PORT:-8080}"
QUANT="${QUANT:-qwen4_iq4xs}" # qwen4_* — Qwen4-35B-A3B (gpu/models.sh), остальные — Qwen3.8-27B
if is_qwen4 "$QUANT"; then QWEN4=1; else QWEN4=0; fi
DEFAULT_ALIAS=qwen3.8-27b
[ "$QWEN4" = 1 ] && DEFAULT_ALIAS=qwen4-35b-a3b
ALIAS="${GPU_MODEL:-$DEFAULT_ALIAS}" # = GPU_MODEL в cluster.env на рабочем месте
# Qwen4 + qwen4_q4xl: экспертов первых N слоёв держать в RAM (ядро 23 GiB в 24 ГБ карты не влезает)
N_CPU_MOE="${N_CPU_MOE:-0}"
QWEN4_ENGRAM="${QWEN4_ENGRAM:-lazy}"
# Делится между слотами; delegate нужно >= ~65K на слот. Замер 21 окт при соседях 4.8 ГБ (генерация, первый
# запрос): 1×64k и 1×80k — 52 ток/с; 1×96k — 34, 1×128k — 17, 2×128k и 2×96k общим пулом — 16–26 (--fit снимает слои на CPU).
# Замер 21 окт после освобождения памяти (соседи 1.7 ГБ, занято 21.8 из 24.5 ГБ): 1×128k — 51.8 ток/с, слои на GPU.
# Соседи снова больше ~4 ГБ — --fit уведёт слои на CPU и скорость упадёт втрое: тогда CTX=81920.
CTX="${CTX:-131072}"
SLOTS="${SLOTS:-1}"
KVU="${KVU:-0}" # 1 — общий KV-пул: каждый слот берёт до CTX, пока сумма слотов в него влезает
KV_TYPE="${KV_TYPE:-q8_0}"
DEFAULT_REASONING=medium
[ "$QWEN4" = 1 ] && DEFAULT_REASONING=high # у Qwen4 уровни xhigh/high/low/off, high — его умолчание
REASONING="${REASONING:-$DEFAULT_REASONING}"
THINK_BUDGET="${THINK_BUDGET:-2048}" # потолок рассуждений на ход агента (см. mac/node.sh); -1 — без ограничения
# МиБ RAM под кэш промптов: половина RAM сервера (186 ГБ). Запись длинного диалога весит 3–4 ГБ, при 8 ГБ кэш
# держал два таких диалога и при чередовании агентов узел заново считал 50–90K промпта (лог 22 окт).
CACHE_RAM="${CACHE_RAM:-$(awk '/^MemTotal:/ {print int($2 / 2048)}' /proc/meminfo)}"
CTX_CHECKPOINTS="${CTX_CHECKPOINTS:-8}"
UBATCH="${UBATCH:-2048}"
# Замер 21 окт, новый код (1200 токенов, без рассуждений): MTP=1 — 39 ток/с при 85% принятых черновиков,
# MTP=0 — 52 ток/с; без спекуляции тоже 52, на повторяющемся тексте n-gram даёт до 210. Prefill ~1950 ток/с.
# Qwen4 (MTP-голова внутри GGUF, без -md). Замер 04.12, 128k × 1, n-gram on, первые прогоны,
# генерация 1.5k токенов кода / 1k токенов на 30k контекста:
#   qwen4_iq4xs MTP=0 — 135 / 119 ток/с, prefill 7127; MTP=1 (n-max 2) — 114 / 105, prefill 4330;
#   qwen4_q4xl  MTP=0 (--fit уводит часть на CPU) — 90 / 83, prefill 3817.
# Для сравнения Qwen3.8-27B Q4_K_P: ~45–52 ток/с, prefill ~2000–2600.
MTP="${MTP:-0}"                 # 1 — draft-mtp; на 4090 медленнее и для Qwen3.8, и для Qwen4
MTP_DRAFT_MAX="${MTP_DRAFT_MAX:-2}" # токенов черновика MTP на шаг (--spec-draft-n-max)
SPEC="${SPEC:-ngram-mod}"       # n-gram-черновик из контекста, ответ не меняется; none — выключить
FIT_TARGET="${FIT_TARGET:-512}" # МиБ VRAM, которые --fit оставляет свободными (соседям по серверу)
HOST="${HOST:-$(lan_ipv4)}"

[ -n "$HOST" ] || die "не нашёл адрес сервера: задай HOST"
[ -x "$LLAMA_SERVER" ] || die "нет $LLAMA_SERVER — запусти gpu/setup.sh"
require_llama_version "$LLAMA_SERVER"
spec="$(gpu_model_spec "$QUANT")"
if [ "$QWEN4" = 1 ]; then
  MODEL="$MODELS_DIR/$GPU_QWEN4_SUBDIR/${spec%:*}"
else
  MODEL="$MODELS_DIR/$GPU_MODEL_SUBDIR/${spec%:*}"
fi
MTP_MODEL="$MODELS_DIR/$GPU_MODEL_SUBDIR/${GPU_MTP_SPEC%:*}"
[ -f "$MODEL" ] || die "нет модели $MODEL — GPU_QUANTS_FETCH=$QUANT gpu/setup.sh"
require_secret_file "$KEY_FILE"
template=""
# froggeric-шаблон — только для Qwen3.x; у Qwen4 свой jinja внутри GGUF
[ "$QWEN4" = 1 ] || template="$(require_chat_template "$MODELS_DIR")"

# Флаги — как на Mac (mac/node.sh): исправленный шаблон чата, семплинг thinking из карточки Qwen3.8-27B,
# наружу только API (--no-webui, без --tools).
args=(
  -m "$MODEL" --alias "$ALIAS" --tags "qwen3.8-27b-ud-$QUANT"
  --host "$HOST" --port "$PORT" --api-key-file "$KEY_FILE"
  -c "$CTX" -np "$SLOTS" -fa on -ctk "$KV_TYPE" -ctv "$KV_TYPE"
  --load-mode mmap --fit on --fit-target "$FIT_TARGET" -ub "$UBATCH"
  --jinja --reasoning-format deepseek --reasoning-effort "$REASONING"
  --reasoning-budget "$THINK_BUDGET" --reasoning-budget-message "Thinking budget reached: stop deliberating and take the next concrete step now."
  --temp 1.0 --top-p 0.95 --top-k 20 --min-p 0 --presence-penalty 0
  --ctx-checkpoints "$CTX_CHECKPOINTS" --cache-ram "$CACHE_RAM"
  --no-webui --cors-origins localhost
)
if [ -n "$template" ]; then
  args+=(--chat-template-file "$template")
fi
if [ "$QWEN4" = 1 ]; then
  # n-gram-таблица (Engram, 10.7 GiB) — мимо VRAM. lazy: строки читаются из файла по требованию (оседают в page cache,
  # RAM 186 ГБ), --fit продолжает работать; cpu: -ot ...=CPU, но тогда --fit отключается («overrides set by user»).
  case "$QWEN4_ENGRAM" in
    lazy) args+=(--lazy-mode on) ;;
    cpu) args+=(-ot "per_layer_token_embd=CPU") ;;
    *) die "QWEN4_ENGRAM=$QWEN4_ENGRAM: нужно lazy или cpu" ;;
  esac
  [ "$N_CPU_MOE" = 0 ] || args+=(--n-cpu-moe "$N_CPU_MOE")
fi
spec_types=()
if [ "$MTP" = "1" ] && [ "$QWEN4" = 1 ]; then
  spec_types+=(draft-mtp)
  args+=(--spec-draft-n-max "$MTP_DRAFT_MAX")
elif [ "$MTP" = "1" ]; then
  [ -f "$MTP_MODEL" ] || die "нет MTP-головы $MTP_MODEL — запусти gpu/setup.sh"
  spec_types+=(draft-mtp)
  args+=(--spec-draft-n-max "$MTP_DRAFT_MAX" -md "$MTP_MODEL")
fi
[ "$SPEC" = "none" ] || spec_types+=("$SPEC")
if [ "${#spec_types[@]}" -gt 0 ]; then
  args+=(--spec-type "$(IFS=,; echo "${spec_types[*]}")")
fi

if [ "$KVU" = "1" ]; then
  args+=(--kv-unified)
fi

echo "local-ai: $ALIAS $QUANT на $HOST:$PORT как $ALIAS, ctx $CTX × $SLOTS слот(а), KVU=$KVU, MTP=$MTP"
scrub_env
exec "$LLAMA_SERVER" "${args[@]}"
