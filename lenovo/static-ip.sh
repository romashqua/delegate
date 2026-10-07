#!/usr/bin/env bash
# Lenovo: закрепить нынешний адрес в домашней сети вручную — без Tailscale и без резерва на роутере.
# Меняется только профиль текущей Wi-Fi-сети: в чужих сетях ноутбук по-прежнему берёт адрес по DHCP.
# Запуск с рабочего места: ssh -t romashqua@<адрес Lenovo> local-ai/lenovo/static-ip.sh
# Если после смены шлюз не отвечает, профиль возвращается на DHCP. Вернуть DHCP вручную: $0 --dhcp
set -euo pipefail
# Обрыв SSH не должен убить скрипт между сменой профиля и проверкой шлюза
trap '' HUP

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
# shellcheck source=SCRIPTDIR/../lib/common.sh
. "$ROOT/lib/common.sh"

PING_TRIES=3

command -v nmcli >/dev/null || die "нет nmcli: адрес закрепляется через NetworkManager"
DEV="$(lan_iface)"
[ -n "$DEV" ] || die "нет маршрута по умолчанию: ноутбук не в сети"
CON="$(nmcli -g GENERAL.CONNECTION device show "$DEV")"
[ -n "$CON" ] || die "у $DEV нет профиля NetworkManager"
# Профиль Wi-Fi привязан к одной сети; проводной профиль часто общий для всех сетей — его не трогаем
[ "$(nmcli -g connection.type connection show "$CON")" = 802-11-wireless ] ||
  die "профиль «$CON» не Wi-Fi: ручной адрес действовал бы во всех сетях"

to_dhcp() {
  sudo nmcli connection modify "$CON" ipv4.method auto ipv4.addresses "" ipv4.gateway "" ipv4.dns ""
  sudo nmcli device reapply "$DEV"
}

if [ "${1:-}" = "--dhcp" ]; then
  step "$CON ($DEV): обратно на DHCP"
  to_dhcp
  exit 0
fi

IP="$(lan_ipv4)"
GW="$(ip -4 route show default | awk '{print $3; exit}')"
PREFIX="$(ip -4 -o addr show dev "$DEV" | awk -v ip="$IP" '{split($4, a, "/"); if (a[1] == ip) {print a[2]; exit}}')"
# Несколько DNS nmcli печатает через « | », а принимает через запятую
DNS="$(nmcli -g IP4.DNS device show "$DEV" | head -1 | sed 's/ *| */,/g')"
[ -n "$IP" ] && [ -n "$GW" ] && [ -n "$PREFIX" ] || die "не разобрал адрес $DEV: ip=$IP gw=$GW prefix=$PREFIX"
DNS="${DNS:-$GW}"

step "$CON ($DEV): $IP/$PREFIX вручную, шлюз $GW, DNS $DNS"
# Сначала откат, потом сообщение: в оборванный терминал запись падает, и set -e вышел бы раньше отката
trap 'to_dhcp; warn "ошибка — вернул DHCP"' ERR
sudo nmcli connection modify "$CON" ipv4.method manual ipv4.addresses "$IP/$PREFIX" ipv4.gateway "$GW" ipv4.dns "$DNS"
# reapply применяет профиль без переподключения к Wi-Fi: адрес тот же, SSH-сессия не рвётся
sudo nmcli device reapply "$DEV"

if ! ping -c "$PING_TRIES" -W 2 "$GW" >/dev/null 2>&1; then
  trap - ERR
  to_dhcp
  die "шлюз $GW не отвечает — вернул DHCP, адрес не закреплён"
fi
trap - ERR
nmcli -g ipv4.method,ipv4.addresses,ipv4.gateway,ipv4.dns connection show "$CON"
echo "готово: $IP закреплён за профилем «$CON»"
