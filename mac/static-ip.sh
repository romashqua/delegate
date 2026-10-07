#!/bin/bash
# macOS (рабочее место и Mac-узел): закрепить нынешний адрес Wi-Fi в отдельной сетевой локации, без Tailscale
# и без резерва на роутере. Ручной адрес на macOS действует во всех сетях, поэтому он живёт в своей локации,
# а «Automatic» остаётся для чужих сетей. Вне дома: sudo networksetup -switchtolocation Automatic
# (или Настройки → Сеть → «…» → Локации).
#
# VPN-сервисы привязаны к локации, и networksetup -createlocation их не копирует. Если VPN нужен в новой
# локации (на рабочем месте через него идёт весь трафик), сначала продублируй текущую локацию в Настройках
# (Сеть → «…» → Локации → Редактировать → «…» → Дублировать) и назови копию local-ai — скрипт возьмёт её.
# Без копии скрипт создаёт локацию сам, но только если не подключён ни один VPN, кроме Tailscale.
#
# Запуск от root, отвязанно от терминала: переключение локации может оборвать SSH-сессию.
#   ssh -t <узел> 'sudo -b local-ai/mac/static-ip.sh >/tmp/local-ai-static-ip.log 2>&1'
#   на самом Mac: sudo mac/static-ip.sh
# Если что-то пошло не так или шлюз не отвечает: Wi-Fi обратно на DHCP и прежняя локация.
# Работает от root, поэтому не подключает файлы репозитория и берёт только системные программы.
set -euo pipefail
trap '' HUP
PATH=/usr/bin:/bin:/usr/sbin:/sbin
export PATH

LOCATION="${LOCATION:-local-ai}"
LAN_IF="${LAN_IF:-en0}"
PING_WAIT_S=30

die() { echo "ОШИБКА: $*" >&2; exit 1; }
step() { echo "==> $*"; }

[ "$(id -u)" -eq 0 ] || die "нужен root: sudo $0"
printf '%s' "$LAN_IF" | grep -Eq '^[a-z]+[0-9]+$' || die "LAN_IF=$LAN_IF — не имя интерфейса"

# Имя сетевого сервиса интерфейса в текущей локации («Wi-Fi»)
service_for_device() {
  networksetup -listnetworkserviceorder |
    awk -v dev="$1" '/^\([0-9*]+\) / {sub(/^\([0-9*]+\) /, ""); name = $0} index($0, "Device: " dev ")") {print name; exit}'
}

wait_for_gateway() {
  local waited=0
  until ping -c 1 -t 2 "$1" >/dev/null 2>&1; do
    [ "$waited" -lt "$PING_WAIT_S" ] || return 1
    sleep 2
    waited=$((waited + 2))
  done
}

SERVICE=""
# Сначала откат, потом сообщение: в оборванный терминал запись падает, и set -e вышел бы раньше отката
rollback() {
  trap - ERR
  [ -z "$SERVICE" ] || networksetup -setdhcp "$SERVICE" || true
  [ "$PREV" = "$LOCATION" ] || networksetup -switchtolocation "$PREV" || true
  die "$1 — вернул DHCP${PREV:+ и локацию $PREV}"
}

IP="$(ipconfig getifaddr "$LAN_IF" || true)"
MASK="$(ipconfig getoption "$LAN_IF" subnet_mask || true)"
GW="$(ipconfig getoption "$LAN_IF" router || true)"
DNS="$(ipconfig getoption "$LAN_IF" domain_name_server || true)"
[ -n "$IP" ] && [ -n "$MASK" ] && [ -n "$GW" ] || die "у $LAN_IF нет адреса по DHCP (ip=$IP mask=$MASK gw=$GW): запусти, пока Mac в домашней сети"
DNS="${DNS:-$GW}"
PREV="$(networksetup -getcurrentlocation)"

if ! networksetup -listlocations | grep -qxF "$LOCATION"; then
  vpn="$(scutil --nc list | grep '(Connected)' | grep -v 'io.tailscale' || true)"
  [ -z "$vpn" ] || die "подключён VPN, а новая локация будет без него:
$vpn
Продублируй локацию $PREV в Настройках и назови копию $LOCATION, потом запусти снова."
  step "локация $LOCATION (без VPN-сервисов — они остались в $PREV)"
  networksetup -createlocation "$LOCATION" populate
fi

trap 'rollback "ошибка в строке $LINENO"' ERR
if [ "$PREV" != "$LOCATION" ]; then
  step "локация $PREV -> $LOCATION"
  networksetup -switchtolocation "$LOCATION"
fi
SERVICE="$(service_for_device "$LAN_IF")"
[ -n "$SERVICE" ] || rollback "в $LOCATION нет сервиса для $LAN_IF"

step "$SERVICE ($LAN_IF): $IP/$MASK вручную, шлюз $GW, DNS $DNS"
networksetup -setmanual "$SERVICE" "$IP" "$MASK" "$GW"
# shellcheck disable=SC2086 # несколько DNS-серверов идут отдельными аргументами
networksetup -setdnsservers "$SERVICE" $DNS

wait_for_gateway "$GW" || rollback "шлюз $GW не ответил за ${PING_WAIT_S} с"
trap - ERR
networksetup -getinfo "$SERVICE"
echo "готово: $IP закреплён в локации $LOCATION (прежняя: $PREV)"
