# shellcheck shell=bash
# shellcheck disable=SC2034  # переменные читают setup.sh и serve.sh
# Модели GPU-узла (RTX 4090 24 ГБ, общий сервер): Qwen3.8-27B целиком в VRAM. QUANT выбирает файл.
# Размеры сверены с API Hugging Face на закреплённом коммите QWEN27_REV.
# Память (расчёт mac/node.sh, та же модель): KV q8_0 34 КБ/токен, 64K — 2.2 ГБ; DeltaNet 0.15 ГБ/слот; буферы ~0.7 ГБ.
#   q4_k_xl 17.6 ГБ — как на Mac, с 64K ~20.8 ГБ: нужна почти вся 4090.
#   q4_k_s  15.4 ГБ — с 64K ~18.6 ГБ: влезает, когда соседи по серверу держат ~5 ГБ VRAM.
#   iq4_xs  14.3 ГБ — на 1.1 ГБ меньше q4_k_s, это ~+32K контекста; качество сверять на задачах до перехода.

GPU_QUANTS="q4_k_xl q4_k_s iq4_xs"
GPU_MODEL_SUBDIR=qwen3.8-27b
GPU_MTP_SPEC="MTP/mtp-Qwen3.8-27B-Q4_0.gguf:1369590656"

# gpu_model_spec QUANT: "файл:размер" выбранного кванта
gpu_model_spec() {
  case "$1" in
    q4_k_xl) echo "Qwen3.8-27B-UD-Q4_K_XL.gguf:17559178144" ;;
    q4_k_s) echo "Qwen3.8-27B-UD-Q4_K_S.gguf:15358213024" ;;
    iq4_xs) echo "Qwen3.8-27B-UD-IQ4_XS.gguf:14252845984" ;;
    *) die "QUANT=$1: нужно одно из: $GPU_QUANTS" ;;
  esac
}
