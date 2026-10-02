#!/usr/bin/env bash
# Lenovo: порт llama-server по Tailscale открыт только рабочему месту (Mac с Claude Code и delegate).
# Запуск: lenovo/firewall.sh <Tailscale-IP рабочего места> (или WS_TS_IP=<IP>). Повтор заменяет правила local-ai.
# Главная защита — ACL Tailscale (README, «Безопасность»); ufw — второй рубеж на самом ноутбуке.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
# shellcheck source=SCRIPTDIR/../lib/common.sh
. "$ROOT/lib/common.sh"

WS_IP="${1:-${WS_TS_IP:-}}"
PORT="${PORT:-8080}"
TS_IF="${TS_IF:-tailscale0}"
RULE_TAG="local-ai"

# 100.64.0.0/10: второй октет 64..127
is_tailscale_ipv4() {
  local o2
  printf '%s' "$1" | grep -Eq '^100\.[0-9]{1,3}\.[0-9]{1,3}\.[0-9]{1,3}$' || return 1
  o2="$(printf '%s' "$1" | cut -d. -f2)"
  [ "$o2" -ge 64 ] && [ "$o2" -le 127 ]
}

delete_old_rules() {
  local n
  for n in $(sudo ufw status numbered | sed -n "s/^\[ *\([0-9][0-9]*\)\].*# $RULE_TAG:.*/\1/p" | sort -rn); do
    sudo ufw --force delete "$n"
  done
}

[ -n "$WS_IP" ] || die "usage: $0 <Tailscale-IP рабочего места>  (там: tailscale ip -4)"
is_tailscale_ipv4 "$WS_IP" || die "$WS_IP — не Tailscale-адрес (100.64.0.0/10)"
command -v ufw >/dev/null || die "нет ufw: sudo apt-get install -y ufw"
command -v tailscale >/dev/null || die "нет tailscale: запусти lenovo/setup.sh"

step "Tailscale: netfilter-mode=nodivert"
# В режиме по умолчанию tailscaled ставит в начало INPUT цепочку ts-input с правилом
# «принять всё с tailscale0», и ufw этот трафик просто не видит. В режиме nodivert решает ufw.
# Tailscale SSH и peerAPI обслуживает сам tailscaled (netstack), ufw на них не влияет.
# Откат: sudo tailscale set --netfilter-mode=on
sudo tailscale set --netfilter-mode=nodivert

step "ufw: $PORT/tcp на $TS_IF только с $WS_IP"
delete_old_rules
# prepend ставит правило первым: сначала запрет для всех, поверх него разрешение для рабочего места
sudo ufw prepend deny in on "$TS_IF" to any port "$PORT" proto tcp comment "$RULE_TAG: llama-server, остальные"
sudo ufw prepend allow in on "$TS_IF" from "$WS_IP" to any port "$PORT" proto tcp comment "$RULE_TAG: llama-server с рабочего места"
if ! sudo ufw status | grep -q '^Status: active'; then
  sudo ufw default deny incoming
  sudo ufw default allow outgoing
  sudo ufw --force enable
  warn "ufw включён: входящие закрыты, кроме правил выше. Tailscale SSH работает.
  Если заходишь на ноутбук обычным SSH из локальной сети: sudo ufw allow from <подсеть> to any port 22 proto tcp"
fi
sudo ufw status verbose
