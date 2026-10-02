#!/usr/bin/env bash
# Lenovo: ноутбук-узел не засыпает и не гасит экран. Команды: apply | undo | status.
# Повторный запуск безопасен. apply вызывает lenovo/setup.sh.
#   - sleep/suspend/hibernate/hybrid-sleep замаскированы: систему не усыпит ни простой, ни крышка, ни root;
#   - закрытие крышки игнорируется (drop-in logind);
#   - GNOME не гасит и не затемняет экран и не усыпляет по простою.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
# shellcheck source=SCRIPTDIR/../lib/common.sh
. "$ROOT/lib/common.sh"

SLEEP_TARGETS=(sleep.target suspend.target hibernate.target hybrid-sleep.target)
LOGIND_DROPIN=/etc/systemd/logind.conf.d/local-ai.conf
LOGIND_SIGHUP_MIN=249 # с этой версии logind перечитывает настройки по SIGHUP (Ubuntu 22.04 и новее)
GNOME_POWER=org.gnome.settings-daemon.plugins.power

# logind перечитывает конфиг по SIGHUP. Перезапускать его нельзя: это завершит сессии пользователя.
logind_reload() {
  local ver
  ver="$(systemctl --version | awk 'NR == 1 {print $2}')"
  if [ "$ver" -ge "$LOGIND_SIGHUP_MIN" ]; then
    sudo systemctl kill -s HUP systemd-logind
  else
    warn "systemd $ver: настройки крышки вступят в силу после перезагрузки"
  fi
}

# gsettings пишет в dconf через сессионную шину. По SSH её адрес не задан, но при linger шина есть.
gnome_available() {
  local bus
  bus="/run/user/$(id -u)/bus"
  if [ -z "${DBUS_SESSION_BUS_ADDRESS:-}" ] && [ -S "$bus" ]; then
    export DBUS_SESSION_BUS_ADDRESS="unix:path=$bus"
  fi
  [ -n "${DBUS_SESSION_BUS_ADDRESS:-}" ] || return 1
  command -v gsettings >/dev/null || return 1
  gsettings list-schemas 2>/dev/null | grep -qx "$GNOME_POWER"
}

gnome_manual() {
  cat <<EOF
GNOME недоступен (нет сессионной шины или схем). Выполни в графической сессии на ноутбуке:
  gsettings set org.gnome.desktop.session idle-delay 0
  gsettings set $GNOME_POWER idle-dim false
  gsettings set $GNOME_POWER sleep-inactive-ac-type 'nothing'
  gsettings set $GNOME_POWER sleep-inactive-battery-type 'nothing'
EOF
}

apply() {
  local tmp
  step "Сон: маскирую ${SLEEP_TARGETS[*]}"
  sudo systemctl mask "${SLEEP_TARGETS[@]}"

  step "Крышка: игнорировать закрытие ($LOGIND_DROPIN)"
  tmp="$(mktemp)"
  cat >"$tmp" <<'EOF'
# local-ai: ноутбук-узел не реагирует на закрытие крышки. Убрать: lenovo/power.sh undo
[Login]
HandleLidSwitch=ignore
HandleLidSwitchExternalPower=ignore
HandleLidSwitchDocked=ignore
EOF
  if sudo cmp -s "$tmp" "$LOGIND_DROPIN"; then
    echo "уже настроено"
  else
    sudo install -d -m 755 "$(dirname "$LOGIND_DROPIN")"
    sudo install -m 644 "$tmp" "$LOGIND_DROPIN"
    logind_reload
  fi
  rm -f "$tmp"

  step "Экран GNOME: не гасить, не затемнять, не усыплять по простою"
  if gnome_available; then
    gsettings set org.gnome.desktop.session idle-delay 0
    gsettings set "$GNOME_POWER" idle-dim false
    gsettings set "$GNOME_POWER" sleep-inactive-ac-type 'nothing'
    gsettings set "$GNOME_POWER" sleep-inactive-battery-type 'nothing'
    echo "готово"
  else
    gnome_manual
  fi
}

undo() {
  step "Сон: снимаю маскировку"
  sudo systemctl unmask "${SLEEP_TARGETS[@]}"

  step "Крышка: удаляю $LOGIND_DROPIN"
  if [ -e "$LOGIND_DROPIN" ]; then
    sudo rm -f "$LOGIND_DROPIN"
    logind_reload
  else
    echo "файла нет"
  fi

  step "Экран GNOME: настройки по умолчанию"
  if gnome_available; then
    gsettings reset org.gnome.desktop.session idle-delay
    gsettings reset "$GNOME_POWER" idle-dim
    gsettings reset "$GNOME_POWER" sleep-inactive-ac-type
    gsettings reset "$GNOME_POWER" sleep-inactive-battery-type
    echo "готово"
  else
    echo "GNOME недоступен: в графической сессии выполни gsettings reset для idle-delay, idle-dim, sleep-inactive-*"
  fi
}

status() {
  local target
  for target in "${SLEEP_TARGETS[@]}"; do
    printf '%s: %s\n' "$target" "$(systemctl is-enabled "$target" 2>/dev/null || true)"
  done
  if [ -e "$LOGIND_DROPIN" ]; then echo "крышка: игнорируется ($LOGIND_DROPIN)"; else echo "крышка: по умолчанию"; fi
  if gnome_available; then
    echo "GNOME idle-delay: $(gsettings get org.gnome.desktop.session idle-delay)," \
      "сон от сети: $(gsettings get "$GNOME_POWER" sleep-inactive-ac-type)"
  fi
}

case "${1:-}" in
  apply) apply ;;
  undo) undo ;;
  status) status ;;
  *)
    echo "usage: $0 apply|undo|status" >&2
    exit 2
    ;;
esac
