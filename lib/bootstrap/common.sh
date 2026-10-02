# shellcheck shell=bash
# Общие функции bootstrap.sh: вопросы, ключ кластера, метка роли, адреса Tailscale, HTTP-проверки.
# Нужны ROOT и lib/common.sh (step, warn, die, file_mode, require_secret_file, read_secret, tailscale_cli).
# Совместимо с bash 3.2. Ключи не печатаются и не попадают в argv других программ.

# shellcheck disable=SC2034  # NVIDIA_KEY_FILE, NODE_PORT и KEY_CHANGED читают workstation.sh, nodes.sh, check.sh
{
  CONFIG_DIR="$HOME/.config/local-ai"
  KEY_FILE="$CONFIG_DIR/api_key"
  NVIDIA_KEY_FILE="$CONFIG_DIR/nvidia_key"
  MARKER_FILE="$CONFIG_DIR/bootstrap.env"
  NODE_PORT="${PORT:-8080}"
  KEY_CHANGED=0
}
# Ключ кластера: одна строка из безопасных символов (workstation/setup.sh создаёт 64 hex)
KEY_PATTERN='^[A-Za-z0-9._~+/=-]{32,}$'
KEY_PASTE_ATTEMPTS=3
HTTP_TIMEOUT_S=10

is_tty() { [ -t 0 ]; }

# Вопрос «да/нет», по умолчанию «нет». Без терминала — всегда «нет».
ask_yes_no() {
  local answer=""
  if ! is_tty; then
    echo "$1 — нет терминала, ответ «нет»"
    return 1
  fi
  printf '%s [y/N]: ' "$1" >&2
  IFS= read -r answer || answer=""
  case "$answer" in
    y | Y | yes | Yes | YES | д | Д | да | Да | ДА) return 0 ;;
    *) return 1 ;;
  esac
}

# Строка с терминала (подсказка в stderr, ответ в stdout). Без терминала — пусто.
ask_line() {
  local answer=""
  is_tty || return 0
  printf '%s' "$1" >&2
  IFS= read -r answer || answer=""
  printf '%s\n' "$answer"
}

# require_cmds "имя:подсказка" ... — нет хотя бы одной программы: отказ со списком
require_cmds() {
  local spec name missing=0
  for spec in "$@"; do
    name="${spec%%:*}"
    if command -v "$name" >/dev/null 2>&1; then
      echo "  есть   $name"
    else
      echo "  НЕТ    $name — ${spec#*:}"
      missing=1
    fi
  done
  [ "$missing" = 0 ] || die "не хватает программ, см. список выше"
}

# KEY=value из файла (последнее значение, без кавычек), пусто — если нет
kv_get() {
  [ -f "$1" ] || return 0
  sed -n "s/^[[:space:]]*$2[[:space:]]*=[[:space:]]*//p" "$1" | tail -1 | sed 's/[[:space:]]*$//' | tr -d "\"'\r"
}

# Новая копия файла с KEY=value (строка заменяется или дописывается), затем атомарная подмена.
kv_set() {
  local file="$1" name="$2" value="$3" tmp
  printf '%s' "$value" | grep -Eq '^[A-Za-z0-9._:/~-]+$' || die "$name: недопустимое значение «${value}»"
  tmp="$(mktemp "$file.XXXXXX")"
  if [ -f "$file" ]; then
    awk -v k="$name" -v v="$value" '
      index($0, k "=") == 1 { if (!done) print k "=" v; done = 1; next }
      { print }
      END { if (!done) print k "=" v }' "$file" >"$tmp"
  else
    printf '%s=%s\n' "$name" "$value" >"$tmp"
  fi
  mv -f "$tmp" "$file"
}

ensure_config_dir() {
  install -d -m 700 "$CONFIG_DIR"
  chmod 700 "$CONFIG_DIR"
}

# Метка роли: по ней ./bootstrap.sh check понимает, что проверять. Чужая роль — отказ, а не тихая перенастройка.
save_role() {
  local have
  ensure_config_dir
  have="$(kv_get "$MARKER_FILE" ROLE)"
  if [ -n "$have" ] && [ "$have" != "$1" ]; then
    die "эта машина уже настроена как $have (метка $MARKER_FILE). Если это ошибка — удали метку и запусти снова"
  fi
  [ "$have" = "$1" ] || kv_set "$MARKER_FILE" ROLE "$1"
}

is_ipv4() { printf '%s' "$1" | grep -Eq '^[0-9]{1,3}(\.[0-9]{1,3}){3}$'; }

# 100.64.0.0/10: второй октет 64..127
is_tailscale_ipv4() {
  local o2
  is_ipv4 "$1" || return 1
  o2="$(printf '%s' "$1" | cut -d. -f2)"
  [ "$o2" -ge 64 ] && [ "$o2" -le 127 ]
}

# Имя машины в Tailscale или IPv4 -> IPv4
resolve_ts_addr() {
  local name="$1" ts ip
  if is_ipv4 "$name"; then
    printf '%s\n' "$name"
    return 0
  fi
  printf '%s' "$name" | grep -Eq '^[A-Za-z0-9][A-Za-z0-9.-]*$' || die "«${name}» — не имя машины и не IPv4"
  ts="$(tailscale_cli)"
  [ -n "$ts" ] || die "нет Tailscale CLI, адрес «${name}» не узнать. Укажи IP: tailscale ip -4 на той машине"
  ip="$("$ts" ip -4 "$name" 2>/dev/null | head -1 || true)"
  [ -n "$ip" ] || die "Tailscale не знает машину «${name}»: проверь имя в tailscale status"
  printf '%s\n' "$ip"
}

# HTTP-код ответа, 000 — нет соединения. Ключ уходит в curl через stdin (-K -), не через argv.
http_code() {
  local url="$1" key_file="${2:-}" code
  if [ -n "$key_file" ]; then
    code="$(printf 'header = "Authorization: Bearer %s"\n' "$(read_secret "$key_file")" |
      curl -sS -o /dev/null -w '%{http_code}' --max-time "$HTTP_TIMEOUT_S" -K - "$url" 2>/dev/null || true)"
  else
    code="$(curl -sS -o /dev/null -w '%{http_code}' --max-time "$HTTP_TIMEOUT_S" "$url" 2>/dev/null || true)"
  fi
  printf '%s\n' "${code:-000}"
}

key_line_count() { awk 'END { print NR }' "$1"; }

# Файл ключа кластера: обычный, наш, права 600, одна строка из безопасных символов
validate_key_file() {
  require_secret_file "$1"
  [ "$(key_line_count "$1")" -le 1 ] || die "в $1 больше одной строки: нужен один ключ"
  read_secret "$1" | grep -Eq "$KEY_PATTERN" || die "$1: ключ должен быть одной строкой без пробелов, от 32 символов"
}

write_key() {
  local tmp
  tmp="$(mktemp "$CONFIG_DIR/.api_key.XXXXXX")"
  chmod 600 "$tmp"
  printf '%s\n' "$1" >"$tmp"
  mv -f "$tmp" "$KEY_FILE"
}

# Скрытый ввод ключа. Хвост многострочной вставки вычитывается, чтобы не уйти в следующие вопросы.
paste_key() {
  local key="" junk="" extra attempt=1
  echo "На рабочем месте выполни: cat ~/.config/local-ai/api_key — и вставь эту строку сюда."
  while [ "$attempt" -le "$KEY_PASTE_ATTEMPTS" ]; do
    printf 'Ключ кластера (ввод скрыт): ' >&2
    IFS= read -rs key || key=""
    echo >&2
    extra=0
    while IFS= read -rs -t 1 junk; do extra=1; done
    key="${key%$'\r'}"
    if [ "$extra" = 1 ]; then
      warn "вставлено несколько строк, а ключ — одна строка"
    elif printf '%s' "$key" | grep -Eq "$KEY_PATTERN"; then
      write_key "$key"
      key=""
      # shellcheck disable=SC2034  # читает nodes.sh
      KEY_CHANGED=1
      echo "ключ записан: $KEY_FILE (права 600)"
      return 0
    else
      warn "не похоже на ключ: нужна одна строка без пробелов, от 32 символов"
    fi
    key=""
    attempt=$((attempt + 1))
  done
  die "ключ не принят. Запусти снова и вставь вывод cat ~/.config/local-ai/api_key с рабочего места"
}

# Ключ кластера на узле: есть и в порядке — оставить; нет или --replace-key — вставить.
ensure_node_key() {
  ensure_config_dir
  if [ -e "$KEY_FILE" ] && [ "$1" != "1" ]; then
    validate_key_file "$KEY_FILE"
    echo "ключ кластера на месте: $KEY_FILE (права $(file_mode "$KEY_FILE"))"
    return 0
  fi
  [ ! -L "$KEY_FILE" ] || die "$KEY_FILE — симлинк: удали его и запусти снова"
  is_tty || die "нет терминала для ввода ключа: запусти в терминале или положи ключ в $KEY_FILE (одна строка, права 600)"
  paste_key
}

tailscale_hint() {
  if [ -z "$(tailscale_cli)" ]; then
    echo "нет Tailscale"
  else
    echo "Tailscale не подключён: войди в Tailscale"
  fi
}
