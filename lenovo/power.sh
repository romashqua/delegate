#!/usr/bin/env bash
# Lenovo: ноутбук-узел не засыпает и не гасит экран. Команды: apply | undo | status.
# Повторный запуск безопасен. apply вызывает lenovo/setup.sh.
#   - sleep/suspend/hibernate/hybrid-sleep замаскированы: систему не усыпит ни простой, ни крышка, ни root;
#   - закрытие крышки игнорируется (drop-in logind);
#   - GNOME не гасит и не затемняет экран и не усыпляет по простою;
#   - долговременный лимит мощности CPU (PL1) поднят до CPU_PL1_W ватт.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
# shellcheck source=SCRIPTDIR/../lib/common.sh
. "$ROOT/lib/common.sh"

SLEEP_TARGETS=(sleep.target suspend.target hibernate.target hybrid-sleep.target)
LOGIND_DROPIN=/etc/systemd/logind.conf.d/local-ai.conf
LOGIND_SIGHUP_MIN=249 # с этой версии logind перечитывает настройки по SIGHUP (Ubuntu 22.04 и новее)
GNOME_POWER=org.gnome.settings-daemon.plugins.power

# Прошивка ThinkPad T14p ставит PL1 25 Вт через MMIO RAPL (MSR RAPL при этом показывает 80 Вт), а nvidia-powerd
# (Dynamic Boost) возвращает 25 Вт, когда отдаёт бюджет GPU. Под генерацией P-ядра тогда сидят на 2.6 ГГц вместо 4.8.
# При 45 Вт генерация Flash-Next 7.3 -> 8.6 ток/с, CPU до 78°C (замер 2026-10-02). От перегрева CPU защищает себя сам.
CPU_PL1_W="${CPU_PL1_W:-45}" # нижняя граница: выше 45 Вт лимит может поднять сама система
RAPL_MMIO_PL1=/sys/class/powercap/intel-rapl-mmio:0/constraint_0_power_limit_uw
PL1_CHECK_SEC=30
PL1_UNIT=local-ai-cpu-power
PL1_UNIT_FILE=/etc/systemd/system/$PL1_UNIT.service

pl1_now() { echo "$(($(cat "$RAPL_MMIO_PL1") / 1000000)) Вт"; }

# Сервис раз в PL1_CHECK_SEC секунд поднимает лимит до CPU_PL1_W, если его опустили ниже. Выше не трогает:
# nvidia-powerd сам ставит то 25, то 80 Вт.
# В юните $$ — это $ для systemd, \$ — для sh.
apply_cpu_power() {
  local unit uw
  step "CPU: долговременный лимит мощности $CPU_PL1_W Вт ($PL1_UNIT)"
  if [ ! -e "$RAPL_MMIO_PL1" ]; then
    echo "нет $RAPL_MMIO_PL1 (не Intel или старое ядро): пропускаю"
    return 0
  fi
  printf '%s' "$CPU_PL1_W" | grep -Eq '^[1-9][0-9]$' || die "CPU_PL1_W=$CPU_PL1_W: нужно число ватт от 10 до 99"
  uw=$((CPU_PL1_W * 1000000))
  unit="$(mktemp)"
  cat >"$unit" <<EOF
# local-ai: держит PL1 процессора не ниже $CPU_PL1_W Вт (прошивка и nvidia-powerd опускают до 25). Убрать: lenovo/power.sh undo
[Unit]
Description=local-ai: keep CPU long-term power limit at least $CPU_PL1_W W

[Service]
ExecStart=/bin/sh -c 'while :; do [ "\$\$(cat $RAPL_MMIO_PL1)" -ge $uw ] || echo $uw > $RAPL_MMIO_PL1; sleep $PL1_CHECK_SEC; done'
Restart=always

[Install]
WantedBy=multi-user.target
EOF
  sudo install -m 644 "$unit" "$PL1_UNIT_FILE"
  rm -f "$unit"
  sudo systemctl daemon-reload
  sudo systemctl enable "$PL1_UNIT.service"
  sudo systemctl restart "$PL1_UNIT.service"
  sleep 1
  echo "сейчас: $(pl1_now)"
}

undo_cpu_power() {
  step "CPU: убираю $PL1_UNIT (лимит прошивки вернётся после перезагрузки)"
  if [ -e "$PL1_UNIT_FILE" ]; then
    sudo systemctl disable --now "$PL1_UNIT.service"
    sudo rm -f "$PL1_UNIT_FILE"
    sudo systemctl daemon-reload
  else
    echo "не установлен"
  fi
}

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

  apply_cpu_power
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

  undo_cpu_power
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
  if [ -e "$RAPL_MMIO_PL1" ]; then
    echo "CPU PL1: $(pl1_now), сервис $PL1_UNIT: $(systemctl is-active "$PL1_UNIT.service" 2>/dev/null || true)"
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
