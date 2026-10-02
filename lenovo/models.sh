# shellcheck shell=bash
# shellcheck disable=SC2034  # переменные читают setup.sh и serve.sh
# Каталог моделей Lenovo (RTX 4050 6 ГБ + 64 ГБ RAM). MODEL_CHOICE выбирает модель.
# Файлы: "путь в репозитории:размер в байтах" — размеры сверены с API Hugging Face на закреплённом коммите.
# Диск: flash-next 75.8 ГБ + laguna 57.6 ГБ + fast 22.4 ГБ = 155.8 ГБ в ~/models на NVMe.

LENOVO_MODEL_CHOICES="flash-next fast laguna"

# select_lenovo_model CHOICE: заполняет MODEL_* и SAMPLING
select_lenovo_model() {
  case "$1" in
    flash-next)
      # Qwen3.8-Flash-Next: 125B MoE, 6B активных. Шард 1 (47.0 ГБ) — веса, должен жить в RAM;
      # шард 2 (28.8 ГБ) — n-gram-таблица, читается построчно с NVMe (mmap + lazy).
      MODEL_REPO="$FLASH_NEXT_REPO"
      MODEL_REV="$FLASH_NEXT_REV"
      MODEL_SUBDIR=qwen3.8-flash-next
      MODEL_SPECS=(
        "IQ3_XXS/Qwen3.8-Flash-Next-GSQ-RCO-IQ3_XXS-00001-of-00002.gguf:47039860096"
        "IQ3_XXS/Qwen3.8-Flash-Next-GSQ-RCO-IQ3_XXS-00002-of-00002.gguf:28800138432"
      )
      MODEL_TAG=qwen3.8-flash-next-gsq-rco-iq3_xxs
      MODEL_RESIDENT_GB=47
      MODEL_QWEN38=1
      # карточка Qwen/Qwen3.8-Flash-Next, режим thinking
      SAMPLING=(--temp 1.0 --top-p 0.95 --top-k 20 --min-p 0 --presence-penalty 0)
      ;;
    fast)
      # Qwen3.6-35B-A3B: быстрая модель для поиска и мелких правок.
      MODEL_REPO="$QWEN36_REPO"
      MODEL_REV="$QWEN36_REV"
      MODEL_SUBDIR=qwen3.6-35b-a3b
      MODEL_SPECS=("Qwen3.6-35B-A3B-UD-Q4_K_XL.gguf:22360456160")
      MODEL_TAG=qwen3.6-35b-a3b-ud-q4_k_xl
      MODEL_RESIDENT_GB=22
      MODEL_QWEN38=0
      # Qwen 3.6, thinking, точный кодинг
      SAMPLING=(--temp 0.6 --top-p 0.95 --top-k 20 --min-p 0 --presence-penalty 0)
      ;;
    laguna)
      # Laguna S 2.1 (118B-A8B): запасной вариант. Свой шаблон чата уже принимает системные
      # сообщения посреди диалога, поэтому исправленный шаблон Qwen ему не нужен.
      MODEL_REPO="$LAGUNA_REPO"
      MODEL_REV="$LAGUNA_REV"
      MODEL_SUBDIR=laguna-s-2.1
      MODEL_SPECS=(
        "UD-IQ4_XS/Laguna-S-2.1-UD-IQ4_XS-00001-of-00003.gguf:3683648"
        "UD-IQ4_XS/Laguna-S-2.1-UD-IQ4_XS-00002-of-00003.gguf:49820135904"
        "UD-IQ4_XS/Laguna-S-2.1-UD-IQ4_XS-00003-of-00003.gguf:7742884768"
      )
      MODEL_TAG=laguna-s-2.1-ud-iq4_xs
      MODEL_RESIDENT_GB=56
      MODEL_QWEN38=0
      # generation_config.json poolside/Laguna-S-2.1
      SAMPLING=(--temp 1.0 --top-p 1.0 --top-k 20 --min-p 0)
      ;;
    *) die "MODEL_CHOICE=$1: нужно одно из: $LENOVO_MODEL_CHOICES" ;;
  esac
}

# путь к первому шарду: llama.cpp сам подхватывает остальные
model_main_file() { printf '%s/%s/%s\n' "$1" "$MODEL_SUBDIR" "${MODEL_SPECS[0]%:*}"; }

model_uses_qwen_template() { [ "$MODEL_SUBDIR" != "laguna-s-2.1" ]; }
