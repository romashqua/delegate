# shellcheck shell=bash
# shellcheck disable=SC2034  # переменные читают setup.sh и serve.sh
# Модели GPU-узла (RTX 4090 24 ГБ, общий сервер): Qwen3.8-27B целиком в VRAM. QUANT выбирает файл.
# Размеры сверены с API Hugging Face на закреплённом коммите QWEN27_REV.
# Память (расчёт mac/node.sh, та же модель): KV q8_0 34 КБ/токен, 64K — 2.2 ГБ; DeltaNet 0.15 ГБ/слот; буферы ~0.7 ГБ.
#   q4_k_xl 17.6 ГБ — как на Mac, с 64K ~20.8 ГБ: нужна почти вся 4090.
#   q4_k_s  15.4 ГБ — с 64K ~18.6 ГБ: влезает, когда соседи по серверу держат ~5 ГБ VRAM.
#   iq4_xs  14.3 ГБ — на 1.1 ГБ меньше q4_k_s, это ~+32K контекста; качество сверять на задачах до перехода.
#   q4_k_p  17.9 ГБ — HauhauCS Qwen3.8-27B-Uncensored-Aggressive (Q4_K_M): скачан вручную 22 окт в ~/local-ai,
#           в models/ — симлинк. Не с QWEN27_REPO, поэтому не в GPU_QUANTS: setup.sh его не качает.

GPU_QUANTS="q4_k_xl q4_k_s iq4_xs"
# Qwen4-35B-A3B (MoE, ~3.8B активных): в VRAM только ядро, n-gram-таблица (шард 00002, 10.7 GiB) — в RAM (-ot ...=CPU).
#   qwen4_iq4xs ядро 19.1 GiB — целиком в VRAM при соседях ~2 ГБ; рекомендация unsloth для 24 ГБ.
#   qwen4_q4xl  ядро 23.0 GiB — не влезает: первые N слоёв экспертов на CPU (N_CPU_MOE в serve.sh).
GPU_QWEN4_QUANTS="qwen4_iq4xs qwen4_q4xl"
GPU_QWEN4_SUBDIR=qwen4-35b-a3b
GPU_MODEL_SUBDIR=qwen3.8-27b
GPU_MTP_SPEC="MTP/mtp-Qwen3.8-27B-Q4_0.gguf:1369590656"

# gpu_model_spec QUANT: "файл:размер" выбранного кванта
gpu_model_spec() {
  case "$1" in
    q4_k_xl) echo "Qwen3.8-27B-UD-Q4_K_XL.gguf:17559178144" ;;
    q4_k_s) echo "Qwen3.8-27B-UD-Q4_K_S.gguf:15358213024" ;;
    iq4_xs) echo "Qwen3.8-27B-UD-IQ4_XS.gguf:14252845984" ;;
    q4_k_p) echo "Qwen3.8-27B-Q4_K_P.gguf:17923393664" ;;
    qwen4_iq4xs) echo "UD-IQ4_XS/Qwen4-35B-A3B-UD-IQ4_XS-00001-of-00002.gguf:20516282464" ;;
    qwen4_q4xl) echo "UD-Q4_K_XL/Qwen4-35B-A3B-UD-Q4_K_XL-00001-of-00002.gguf:24719106144" ;;
    *) die "QUANT=$1: нужно одно из: $GPU_QUANTS $GPU_QWEN4_QUANTS" ;;
  esac
}

# is_qwen4 QUANT: квант семейства Qwen4 (другие флаги запуска, свой каталог моделей)
is_qwen4() { case "$1" in qwen4_*) return 0 ;; *) return 1 ;; esac; }
