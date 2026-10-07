#!/bin/bash
# Mac-узел: порт llama-server открыт только рабочему месту. Встроенный фаервол macOS фильтрует по программам,
# а не по адресам, поэтому pf: правила в якоре com.apple/local-ai, /etc/pf.conf не меняется.
# LaunchDaemon local.local-ai.pf ставит правила при загрузке и раз в 5 минут возвращает их,
# если система перечитала /etc/pf.conf, и включает pf, если тот выключен.
# Трафик идёт открытым HTTP: ключ API — первый рубеж, pf — второй.
# Запуск: sudo mac/firewall.sh <IP рабочего места>   (LAN_IF=en0 PORT=8080 по умолчанию)
# Снять:  sudo mac/firewall.sh --off
# Работает от root, поэтому не подключает файлы репозитория и берёт только системные программы.
set -euo pipefail
PATH=/usr/bin:/bin:/usr/sbin:/sbin
export PATH

ANCHOR=com.apple/local-ai
RULES=/etc/pf.anchors/local-ai
LABEL=local.local-ai.pf
PLIST="/Library/LaunchDaemons/$LABEL.plist"
REAPPLY_S=300
LAN_IF="${LAN_IF:-en0}"
PORT="${PORT:-8080}"

die() { echo "ОШИБКА: $*" >&2; exit 1; }
step() { echo "==> $*"; }

# Четыре октета 0..255
is_ipv4() {
  local IFS=. octet
  printf '%s' "$1" | grep -Eq '^[0-9]{1,3}(\.[0-9]{1,3}){3}$' || return 1
  for octet in $1; do [ "$octet" -le 255 ] || return 1; done
}

firewall_off() {
  launchctl bootout "system/$LABEL" 2>/dev/null || true
  rm -f "$PLIST" "$RULES"
  pfctl -a "$ANCHOR" -F rules 2>/dev/null || true
  echo "правила local-ai сняты; pf оставлен включённым: его могли включить и другие программы"
}

[ "$(id -u)" -eq 0 ] || die "нужен root: sudo $0 $*"
if [ "${1:-}" = "--off" ]; then
  firewall_off
  exit 0
fi

WS_IP="${1:-}"
[ -n "$WS_IP" ] || die "usage: sudo $0 <IP рабочего места> | --off"
is_ipv4 "$WS_IP" || die "$WS_IP — не IPv4"
printf '%s' "$PORT" | grep -Eq '^[0-9]{1,5}$' || die "PORT=$PORT — не номер порта"
printf '%s' "$LAN_IF" | grep -Eq '^[a-z]+[0-9]+$' || die "LAN_IF=$LAN_IF — не имя интерфейса"

step "pf: $PORT/tcp на $LAN_IF только с $WS_IP"
tmp="$(mktemp)"
trap 'rm -f "$tmp"' EXIT
# lo0: сам узел проверяет /health по своему адресу, а такой трафик идёт через loopback
cat >"$tmp" <<EOF
# local-ai: llama-server ($PORT/tcp) только с рабочего места $WS_IP. Файл пишет mac/firewall.sh
pass in quick on lo0 proto tcp from any to any port $PORT
pass in quick on $LAN_IF inet proto tcp from $WS_IP to any port $PORT
block in quick proto tcp from any to any port $PORT
EOF
pfctl -a "$ANCHOR" -n -f "$tmp" || die "pf не принял правила"
install -m 644 -o root -g wheel "$tmp" "$RULES"

apply="/sbin/pfctl -a $ANCHOR -f $RULES; /sbin/pfctl -s info | /usr/bin/grep -q 'Status: Enabled' || /sbin/pfctl -E"
cat >"$tmp" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$LABEL</string>
  <key>ProgramArguments</key>
  <array>
    <string>/bin/sh</string>
    <string>-c</string>
    <string>$apply</string>
  </array>
  <key>RunAtLoad</key><true/>
  <key>StartInterval</key><integer>$REAPPLY_S</integer>
  <key>StandardOutPath</key><string>/dev/null</string>
  <key>StandardErrorPath</key><string>/dev/null</string>
</dict>
</plist>
EOF
plutil -lint "$tmp" >/dev/null
launchctl bootout "system/$LABEL" 2>/dev/null || true
install -m 644 -o root -g wheel "$tmp" "$PLIST"
launchctl bootstrap system "$PLIST"

sleep 1
pfctl -s info 2>/dev/null | grep -q 'Status: Enabled' || die "pf не включился: см. sudo pfctl -s info"
pfctl -a "$ANCHOR" -s rules
echo "готово: $PORT/tcp открыт только для $WS_IP (снять: sudo $0 --off)"
