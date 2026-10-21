# shellcheck shell=bash
# Общие функции скриптов local-ai. Совместимы с bash 3.2 (macOS) и bash 5 (Ubuntu).
# Подключение: ROOT=<корень проекта>; . "$ROOT/lib/common.sh"; load_versions "$ROOT"

GIB=1073741824
DISK_HEADROOM_BYTES=$((5 * GIB))

step() { printf '\n== %s\n' "$*"; }
warn() { printf 'ВНИМАНИЕ: %s\n' "$*" >&2; }
die() {
  printf 'ОШИБКА: %s\n' "$*" >&2
  exit 1
}

load_versions() {
  local file="$1/versions.env"
  [ -f "$file" ] || die "нет $file"
  # shellcheck source=SCRIPTDIR/../versions.env
  . "$file"
}

is_macos() { [ "$(uname -s)" = "Darwin" ]; }

cpu_count() {
  if is_macos; then sysctl -n hw.ncpu; else nproc; fi
}

file_mode() {
  if is_macos; then stat -f '%Lp' "$1"; else stat -c '%a' "$1"; fi
}

file_uid() {
  if is_macos; then stat -f '%u' "$1"; else stat -c '%u' "$1"; fi
}

file_size() {
  if [ ! -f "$1" ]; then
    echo 0
  elif is_macos; then
    stat -f '%z' "$1"
  else
    stat -c '%s' "$1"
  fi
}

sha256_of() {
  if command -v sha256sum >/dev/null 2>&1; then
    sha256sum "$1" | awk '{print $1}'
  else
    shasum -a 256 "$1" | awk '{print $1}'
  fi
}

verify_sha256() {
  local file="$1" expected="$2" actual
  actual="$(sha256_of "$file")"
  [ "$actual" = "$expected" ] || die "sha256 не совпал: $file
  ожидался $expected
  получен  $actual"
}

# ~/x -> $HOME/x (так пишут пути в cluster.env)
expand_home() {
  case "$1" in
    \~) printf '%s\n' "$HOME" ;;
    \~/*) printf '%s/%s\n' "$HOME" "${1#\~/}" ;;
    *) printf '%s\n' "$1" ;;
  esac
}

# Значение из cluster.env (KEY=value, комментарии на отдельных строках) или значение по умолчанию.
cluster_env_get() {
  local file="$1/cluster.env" name="$2" fallback="$3" value=""
  if [ -f "$file" ]; then
    value="$(sed -n "s/^[[:space:]]*${name}[[:space:]]*=[[:space:]]*//p" "$file" | tail -1 |
      sed 's/[[:space:]]*$//' | tr -d "\"'\r")"
  fi
  printf '%s\n' "${value:-$fallback}"
}

# Файл ключа: обычный файл, не пустой, наш, права 600 (или 400). Иначе отказ.
require_secret_file() {
  local path="$1" mode
  [ -e "$path" ] || die "нет файла ключа $path"
  [ ! -L "$path" ] || die "$path — симлинк, нужен обычный файл"
  [ -f "$path" ] || die "$path — не обычный файл"
  [ -s "$path" ] || die "пустой файл ключа $path"
  [ "$(file_uid "$path")" = "$(id -u)" ] || die "$path принадлежит другому пользователю"
  mode="$(file_mode "$path")"
  case "$mode" in
    600 | 400) ;;
    *) die "у $path права $mode, а нужно 600. Исправь: chmod 600 $path" ;;
  esac
}

read_secret() { tr -d '\r\n' <"$1"; }

# CLI Tailscale: в PATH или внутри приложения из App Store на macOS
tailscale_cli() {
  if command -v tailscale >/dev/null 2>&1; then
    command -v tailscale
  elif [ -x /Applications/Tailscale.app/Contents/MacOS/Tailscale ]; then
    echo /Applications/Tailscale.app/Contents/MacOS/Tailscale
  fi
}

tailscale_ipv4() {
  local ts
  ts="$(tailscale_cli)"
  [ -n "$ts" ] || return 0
  "$ts" ip -4 2>/dev/null | head -1 || true
}

# Адрес в домашней сети. Linux: адрес, с которого идёт трафик к шлюзу маршрута по умолчанию.
# macOS: адрес LAN_IF (en0 — Wi-Fi), потому что маршрут по умолчанию на рабочем месте может идти через VPN (utun).
lan_ipv4() {
  local gw
  if [ "$(uname -s)" = Darwin ]; then
    ipconfig getifaddr "${LAN_IF:-en0}" 2>/dev/null || true
    return 0
  fi
  gw="$(ip -4 route show default 2>/dev/null | awk '{print $3; exit}')"
  [ -n "$gw" ] || return 0
  ip -4 -o route get "$gw" 2>/dev/null | sed -n 's/.* src \([0-9.]*\).*/\1/p'
}

# Интерфейс, через который идёт lan_ipv4 (Linux): для правил ufw
lan_iface() {
  local gw
  gw="$(ip -4 route show default 2>/dev/null | awk '{print $3; exit}')"
  [ -n "$gw" ] || return 0
  ip -4 -o route get "$gw" 2>/dev/null | sed -n 's/.* dev \([^ ]*\).*/\1/p'
}

# Оставляет в окружении дочерних процессов только безопасный минимум. Так LLAMA_ARG_*, LITELLM_*,
# DATABASE_URL и облачные ключи из профиля не попадут в серверы. export -n, а не unset:
# переменные скрипта (PORT, KEY_FILE...) сохраняют значения, даже если пользователь их экспортировал.
scrub_env() {
  local name
  for name in $(compgen -e); do
    case "$name" in
      PATH | HOME | USER | LOGNAME | SHELL | TERM | TMPDIR | TZ | LANG | LC_* | XDG_RUNTIME_DIR) ;;
      CUDA_VISIBLE_DEVICES | CUDA_DEVICE_ORDER) ;;
      HTTPS_PROXY | HTTP_PROXY | NO_PROXY | ALL_PROXY | https_proxy | http_proxy | no_proxy | all_proxy) ;;
      *)
        # shellcheck disable=SC2163  # снимаем экспорт с переменной, чьё имя лежит в $name
        export -n "$name" 2>/dev/null || true
        ;;
    esac
  done
}

# version_ge A B: A >= B для версий вида X.Y.Z
version_ge() {
  local i x y
  for i in 1 2 3; do
    x="$(printf '%s' "$1" | cut -d. -f"$i")"
    y="$(printf '%s' "$2" | cut -d. -f"$i")"
    x="${x:-0}"
    y="${y:-0}"
    if [ "$x" -gt "$y" ]; then return 0; fi
    if [ "$x" -lt "$y" ]; then return 1; fi
  done
  return 0
}

# "version: 0.5.0 (build N, commit abc)" -> 0.5.0. Старые сборки печатают номер сборки: пусто = слишком старая.
llama_version() {
  "$1" --version 2>&1 | sed -n 's/^version: \([0-9][0-9]*\.[0-9][0-9]*\.[0-9][0-9]*\).*/\1/p' | head -1
}

require_llama_version() {
  local ver
  ver="$(llama_version "$1")"
  if [ -z "$ver" ] || ! version_ge "$ver" "$LLAMA_CPP_MIN_VERSION"; then
    die "$1: llama.cpp ${ver:-старой версии} < $LLAMA_CPP_MIN_VERSION — запусти setup.sh"
  fi
}

# Сборка llama-server из закреплённого тега; коммит сверяется с versions.env. Доп. аргументы идут в cmake.
build_llama_cpp() {
  local dir="$1" head
  shift
  if [ -d "$dir/.git" ]; then
    git -C "$dir" fetch --depth 1 --force origin "refs/tags/$LLAMA_CPP_TAG:refs/tags/$LLAMA_CPP_TAG"
    head="$(git -C "$dir" rev-parse "refs/tags/$LLAMA_CPP_TAG^{commit}")"
    [ "$head" = "$LLAMA_CPP_COMMIT" ] || die "тег $LLAMA_CPP_TAG указывает на $head, ожидался $LLAMA_CPP_COMMIT"
    git -C "$dir" -c advice.detachedHead=false checkout --detach "$LLAMA_CPP_COMMIT"
  else
    git -c advice.detachedHead=false clone --depth 1 --branch "$LLAMA_CPP_TAG" "$LLAMA_CPP_REPO" "$dir"
  fi
  head="$(git -C "$dir" rev-parse 'HEAD^{commit}')"
  [ "$head" = "$LLAMA_CPP_COMMIT" ] || die "llama.cpp: HEAD $head, ожидался $LLAMA_CPP_COMMIT ($LLAMA_CPP_TAG)"
  echo "llama.cpp $LLAMA_CPP_TAG, коммит $head сверен"
  # Без веб-интерфейса: сборка не тянет незакреплённые файлы UI с Hugging Face, а сервер запускается с --no-webui.
  cmake -S "$dir" -B "$dir/build" -DCMAKE_BUILD_TYPE=Release -DLLAMA_BUILD_IS_DEV=OFF \
    -DLLAMA_BUILD_TESTS=OFF -DLLAMA_BUILD_EXAMPLES=OFF -DLLAMA_BUILD_UI=OFF -DLLAMA_USE_PREBUILT_UI=OFF \
    -DLLAMA_OPENSSL=OFF "$@"
  cmake --build "$dir/build" --target llama-server -j "$(cpu_count)"
}

# install_uv BIN_DIR: uv из релизного архива (Linux x86_64) с проверкой sha256 вместо curl | sh.
install_uv() {
  local bin_dir="$1" tmp name=uv-x86_64-unknown-linux-gnu
  mkdir -p "$bin_dir"
  export PATH="$bin_dir:$PATH"
  if command -v uv >/dev/null && [ "$(uv --version | awk '{print $2}')" = "$UV_VERSION" ]; then
    echo "uv $UV_VERSION уже стоит"
    return 0
  fi
  [ "$(uname -m)" = "x86_64" ] || die "в versions.env только sha256 для x86_64"
  tmp="$(mktemp -d)"
  curl -fsSL -o "$tmp/$name.tar.gz" "https://github.com/astral-sh/uv/releases/download/$UV_VERSION/$name.tar.gz"
  verify_sha256 "$tmp/$name.tar.gz" "$UV_LINUX_X86_64_SHA256"
  tar -xzf "$tmp/$name.tar.gz" -C "$tmp"
  install -m 755 "$tmp/$name/uv" "$tmp/$name/uvx" "$bin_dir/"
  rm -rf "$tmp"
  uv --version
}

# Свободное место для загрузки need_bytes (+5 ГБ запаса) в каталоге dir или ближайшем существующем родителе.
ensure_free_space() {
  local dir="$1" need_bytes="$2" free_kb need_kb
  while [ ! -d "$dir" ]; do dir="$(dirname "$dir")"; done
  free_kb="$(df -Pk "$dir" | awk 'NR == 2 {print $4}')"
  need_kb=$(((need_bytes + DISK_HEADROOM_BYTES) / 1024))
  if [ "$free_kb" -lt "$need_kb" ]; then
    die "мало места в $dir: свободно $((free_kb / 1048576)) ГиБ, нужно $((need_kb / 1048576)) ГиБ (с запасом 5 ГиБ)"
  fi
  echo "место: свободно $((free_kb / 1048576)) ГиБ, нужно $((need_kb / 1048576)) ГиБ"
}

# hf CLI закреплённой версии; транзитивные зависимости ограничены датой PY_EXCLUDE_NEWER.
hf_cli() {
  HF_HUB_DISABLE_TELEMETRY=1 uvx --python "$PYTHON_VERSION" --exclude-newer "$PY_EXCLUDE_NEWER" \
    --from "huggingface_hub==$HF_HUB_VERSION" hf "$@"
}

# fetch_model REPO REV DEST "путь/в/репо:размер_в_байтах"...
# Качает только недостающие файлы с закреплённого коммита, до загрузки проверяет место, после — размеры.
fetch_model() {
  local repo="$1" rev="$2" dest="$3" spec rel size have missing=0
  local -a files=()
  shift 3
  for spec in "$@"; do
    rel="${spec%:*}"
    size="${spec##*:}"
    have="$(file_size "$dest/$rel")"
    if [ "$have" != "$size" ]; then
      if [ "$have" -lt "$size" ]; then missing=$((missing + size - have)); else missing=$((missing + size)); fi
      files+=("$rel")
    fi
  done
  if [ "${#files[@]}" -eq 0 ]; then
    echo "уже скачано: $repo@${rev:0:12}"
    return 0
  fi
  ensure_free_space "$dest" "$missing"
  mkdir -p "$dest"
  hf_cli download "$repo" "${files[@]}" --revision "$rev" --local-dir "$dest"
  for spec in "$@"; do
    rel="${spec%:*}"
    size="${spec##*:}"
    [ "$(file_size "$dest/$rel")" = "$size" ] || die "размер $dest/$rel не совпал с $size байт: удали файл и запусти снова"
  done
}

chat_template_path() { printf '%s/templates/froggeric-%s/%s\n' "$1" "${CHAT_TEMPLATE_REV:0:12}" "$CHAT_TEMPLATE_FILE"; }

# Шаблон чата с закреплённого коммита; sha256 проверяется здесь и при каждом запуске узла.
fetch_chat_template() {
  local file
  file="$(chat_template_path "$1")"
  if [ -f "$file" ] && [ "$(sha256_of "$file")" = "$CHAT_TEMPLATE_SHA256" ]; then
    echo "шаблон уже есть: $file"
    return 0
  fi
  mkdir -p "$(dirname "$file")"
  hf_cli download "$CHAT_TEMPLATE_REPO" "$CHAT_TEMPLATE_FILE" --revision "$CHAT_TEMPLATE_REV" \
    --local-dir "$(dirname "$file")" >/dev/null
  verify_sha256 "$file" "$CHAT_TEMPLATE_SHA256"
  chmod 444 "$file"
  echo "шаблон: $file"
}

require_chat_template() {
  local file
  file="$(chat_template_path "$1")"
  [ -f "$file" ] || die "нет шаблона $file — запусти setup.sh"
  verify_sha256 "$file" "$CHAT_TEMPLATE_SHA256"
  printf '%s\n' "$file"
}
