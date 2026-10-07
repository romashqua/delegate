#!/usr/bin/env bash
# Lenovo: порт llama-server открыт только рабочему месту (Mac с Claude Code и delegate).
# Запуск: lenovo/firewall.sh <IP рабочего места> (или WS_IP=<IP>). Повтор заменяет правила local-ai на том же интерфейсе.
#   Адрес в домашней сети (192.168.x.x и т. п.) — правила на интерфейсе, через который виден этот адрес:
#   8080 и SSH только с рабочего места. Трафик идёт открытым HTTP: ключ API — первый рубеж, ufw — второй.
#   Tailscale-адрес (100.64.0.0/10) — прежняя схема: правило на tailscale0, главная защита — ACL Tailscale.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
# shellcheck source=SCRIPTDIR/../lib/common.sh
. "$ROOT/lib/common.sh"

WS_IP="${1:-${WS_IP:-${WS_TS_IP:-}}}"
PORT="${PORT:-8080}"
TS_IF="${TS_IF:-tailscale0}"
RULE_TAG="local-ai"

# Четыре октета 0..255
is_ipv4() {
  local IFS=. octet
  printf '%s' "$1" | grep -Eq '^[0-9]{1,3}(\.[0-9]{1,3}){3}$' || return 1
  for octet in $1; do [ "$octet" -le 255 ] || return 1; done
}

# 100.64.0.0/10: второй октет 64..127
is_tailscale_ipv4() {
  local o2
  is_ipv4 "$1" && [ "${1%%.*}" = 100 ] || return 1
  o2="$(printf '%s' "$1" | cut -d. -f2)"
  [ "$o2" -ge 64 ] && [ "$o2" -le 127 ]
}

# 10/8, 172.16/12, 192.168/16
is_private_ipv4() {
  is_ipv4 "$1" && printf '%s' "$1" | grep -Eq '^(10|172\.(1[6-9]|2[0-9]|3[01])|192\.168)\.'
}

# Только правила local-ai на этом интерфейсе: правило на tailscale0 держит узел, пока к нему ходят по Tailscale
delete_old_rules() {
  local n
  for n in $(sudo ufw status numbered | grep -F " on $1 " | sed -n "s/^\[ *\([0-9][0-9]*\)\].*# $RULE_TAG:.*/\1/p" | sort -rn); do
    sudo ufw --force delete "$n"
  done
}

[ -n "$WS_IP" ] || die "usage: $0 <IP рабочего места>"
command -v ufw >/dev/null || die "нет ufw: sudo apt-get install -y ufw"

if is_tailscale_ipv4 "$WS_IP"; then
  IFACE="$TS_IF"
  command -v tailscale >/dev/null || die "нет tailscale: запусти lenovo/setup.sh"
  step "Tailscale: netfilter-mode=nodivert"
  # В режиме по умолчанию tailscaled ставит в начало INPUT цепочку ts-input с правилом
  # «принять всё с tailscale0», и ufw этот трафик просто не видит. В режиме nodivert решает ufw.
  # Откат: sudo tailscale set --netfilter-mode=on
  sudo tailscale set --netfilter-mode=nodivert
elif is_private_ipv4 "$WS_IP"; then
  # Интерфейс, через который виден сам адрес рабочего места, а не маршрут по умолчанию
  IFACE="${LAN_IF:-$(ip -4 -o route get "$WS_IP" 2>/dev/null | sed -n 's/.* dev \([^ ]*\).*/\1/p')}"
  [ -n "$IFACE" ] || die "не нашёл интерфейс до $WS_IP: LAN_IF=<имя> $0 $WS_IP"
else
  die "$WS_IP — ни адрес домашней сети, ни Tailscale"
fi

step "ufw: $PORT/tcp на $IFACE только с $WS_IP"
delete_old_rules "$IFACE"
# prepend ставит правило первым: сначала запрет для всех, поверх него разрешение для рабочего места
sudo ufw prepend deny in on "$IFACE" to any port "$PORT" proto tcp comment "$RULE_TAG: llama-server, остальные"
sudo ufw prepend allow in on "$IFACE" from "$WS_IP" to any port "$PORT" proto tcp comment "$RULE_TAG: llama-server с рабочего места"
# SSH по домашней сети: без него после выключения Tailscale на ноутбук не зайти (Tailscale SSH ufw не видит)
[ "$IFACE" = "$TS_IF" ] ||
  sudo ufw prepend allow in on "$IFACE" from "$WS_IP" to any port 22 proto tcp comment "$RULE_TAG: SSH с рабочего места"
if ! sudo ufw status | grep -q '^Status: active'; then
  sudo ufw default deny incoming
  sudo ufw default allow outgoing
  sudo ufw --force enable
  warn "ufw включён: входящие закрыты, кроме правил выше"
fi
sudo ufw status verbose
