#!/usr/bin/env bash
# Lenovo-узел: llama-server на адресе в домашней сети (BIND=lan), без ключа API не отвечает.
# BIND=tailscale — прежняя схема на Tailscale-адресе; HOST=<адрес> перекрывает BIND.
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
THINK_BUDGET="${THINK_BUDGET:-2048}" # потолок рассуждений на ход агента (см. mac/node.sh); -1 — без ограничения
CACHE_RAM="${CACHE_RAM:-2048}" # МиБ RAM под кэш промптов; RAM нужна весам и n-gram-таблице
CTX_CHECKPOINTS="${CTX_CHECKPOINTS:-8}"
# Замер Flash-Next на T14p (CPU 45 Вт, P-ядра): ubatch 512 — prefill 104, генерация 8.7 ток/с; 1024 — 154 и 8.25;
# 2048 — 214 и 7.2 (буфер съедает VRAM экспертов). 1024 — баланс для агентов: тысячи новых токенов на ход.
# На промпте 24K: prefill 135 ток/с, генерация 5.7, CUDA не падает (llama.cpp #29847 при 1024 не проявился).
UBATCH="${UBATCH:-1024}"
# N-gram-спекуляция: черновик берётся из уже прочитанного контекста, своей модели не нужно, ответ не меняется.
# Замер 04 окт на Flash-Next: правка файла (агентский Edit копирует old_string) 6.2 -> 15.9 ток/с, принято 85%;
# новый код без черновиков 6.6 -> 7.4. n-match 12 хуже (13.8 и 6.3). SPEC=none — выключить.
SPEC="${SPEC:-ngram-mod}"
# Запас VRAM для --fit, МиБ: по умолчанию 1024 оставляет 1.5 ГБ пустыми; 128 — больше экспертов на GPU, генерация +11%.
FIT_TARGET="${FIT_TARGET:-128}"
BIND="${BIND:-lan}"
case "$BIND" in
  lan) HOST="${HOST:-$(lan_ipv4)}" ;;
  tailscale) HOST="${HOST:-$(tailscale_ipv4)}" ;;
  *) die "BIND=$BIND: нужно lan или tailscale" ;;
esac
# По потоку на каждое P-ядро гибридного Intel, с жёсткой привязкой: E-ядра тормозят общий шаг генерации.
# Замер на Core Ultra 9 185H: prefill +10%; 12 потоков (с HT) или 14 (с E-ядрами) генерируют на 8% медленнее.
CPU_PIN="${CPU_PIN:-1}"

# expand_cpu_list "0-3,8": по номеру CPU на строку
expand_cpu_list() {
  local part
  for part in ${1//,/ }; do
    case "$part" in
      *-*) seq "${part%-*}" "${part#*-}" ;;
      *) echo "$part" ;;
    esac
  done
}

# Логические CPU, по одному на физическое P-ядро; пусто, если CPU не гибридный.
p_core_cpus() {
  local cpu first
  [ -r /sys/devices/cpu_core/cpus ] || return 0
  expand_cpu_list "$(cat /sys/devices/cpu_core/cpus)" | while read -r cpu; do
    first="$(cut -d, -f1 </sys/devices/system/cpu/cpu"$cpu"/topology/thread_siblings_list)"
    [ "${first%-*}" != "$cpu" ] || echo "$cpu"
  done
}

# cpu_mask 0 1 3: шестнадцатеричная маска для --cpu-mask
cpu_mask() {
  local cpu mask=0
  for cpu in "$@"; do mask=$((mask | (1 << cpu))); done
  printf '%X\n' "$mask"
}

[ -n "$HOST" ] || die "BIND=$BIND: не нашёл адрес — нет сети или Tailscale не поднят"
# LAN_ADDR — домашний адрес: в чужой сети узел не слушает (systemd перезапустит его, когда ноутбук вернётся домой)
[ "$BIND" != lan ] || [ -z "${LAN_ADDR:-}" ] || [ "$HOST" = "$LAN_ADDR" ] ||
  die "BIND=lan: адрес $HOST, а не домашний $LAN_ADDR — в чужой сети узел не слушает"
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
  --load-mode mmap --lazy-mode on --fit on --fit-target "$FIT_TARGET" -ub "$UBATCH"
  --jinja "${SAMPLING[@]}"
  --ctx-checkpoints "$CTX_CHECKPOINTS" --cache-ram "$CACHE_RAM"
  --no-webui --cors-origins localhost
)
if model_uses_qwen_template; then
  # Системные сообщения посреди диалога (Claude Code >= 2.1.208) ломают штатный шаблон Qwen: llama.cpp #27367.
  template="$(require_chat_template "$MODELS_DIR")"
  args+=(--chat-template-file "$template" --reasoning-format deepseek)
  args+=(--reasoning-budget "$THINK_BUDGET" --reasoning-budget-message "Thinking budget reached: stop deliberating and take the next concrete step now.")
fi
if [ "$MODEL_QWEN38" = "1" ]; then
  args+=(--reasoning-effort "$REASONING")
fi
if [ "$SPEC" != "none" ]; then
  args+=(--spec-type "$SPEC")
fi
# Ручная раскладка вместо --fit: N_CPU_MOE=48 (все эксперты в RAM), затем уменьшай, пока хватает VRAM.
if [ -n "${N_CPU_MOE:-}" ]; then
  args+=(-ngl all --n-cpu-moe "$N_CPU_MOE")
fi
if [ -n "${THREADS:-}" ]; then
  args+=(--threads "$THREADS")
elif [ "$CPU_PIN" = "1" ]; then
  read -r -a pin <<<"$(p_core_cpus | tr '\n' ' ')"
  if [ "${#pin[@]}" -gt 0 ]; then
    args+=(--threads "${#pin[@]}" --cpu-mask "$(cpu_mask "${pin[@]}")" --cpu-strict 1)
  fi
fi

echo "local-ai: $MODEL_CHOICE ($MODEL_TAG) на $HOST:$PORT как $ALIAS, ctx $CTX × $SLOTS слота"
scrub_env
exec "$LLAMA_SERVER" "${args[@]}"
