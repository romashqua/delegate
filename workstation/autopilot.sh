#!/usr/bin/env bash
# Рабочее место: автопилот delegate как LaunchAgent (стартует при входе, перезапускается при падении).
# Команды: install | uninstall | status | logs. Берёт цели из очереди (delegate queue add) по одной;
# в ветку пользователя ничего не вливает — только delegate merge. Совместим с bash 3.2 из macOS.
set -euo pipefail
umask 077

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
# shellcheck source=SCRIPTDIR/../lib/common.sh
. "$ROOT/lib/common.sh"

LABEL="com.local-ai.autopilot"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
LOG_FILE="$HOME/.local/state/local-ai/autopilot.log"
ENV_FILE="$ROOT/cluster.env"
DELEGATE="$ROOT/delegate/delegate.py"
DOMAIN="gui/$(id -u)"

xml_safe() {
  case "$1" in *[\&\<\>\"\']*) die "путь с символами XML не поддерживается: $1" ;; esac
  printf '%s' "$1"
}

write_plist() {
  local python path
  python="$(command -v python3 || true)"
  [ -n "$python" ] || die "нет python3"
  [ -f "$ENV_FILE" ] || die "нет $ENV_FILE — сначала ./bootstrap.sh workstation"
  [ -f "$DELEGATE" ] || die "нет $DELEGATE"
  # claude ставится в ~/.local/bin; launchd не читает профиль оболочки.
  path="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
  mkdir -p "$(dirname "$PLIST")" "$(dirname "$LOG_FILE")"
  cat >"$PLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$LABEL</string>
  <key>ProgramArguments</key>
  <array>
    <string>$(xml_safe "$python")</string>
    <string>$(xml_safe "$DELEGATE")</string>
    <string>--env-file</string>
    <string>$(xml_safe "$ENV_FILE")</string>
    <string>autopilot</string>
  </array>
  <key>WorkingDirectory</key><string>$(xml_safe "$HOME")</string>
  <key>EnvironmentVariables</key>
  <dict>
    <key>PATH</key><string>$(xml_safe "$path")</string>
    <key>HOME</key><string>$(xml_safe "$HOME")</string>
  </dict>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ThrottleInterval</key><integer>60</integer>
  <key>StandardOutPath</key><string>$(xml_safe "$LOG_FILE")</string>
  <key>StandardErrorPath</key><string>$(xml_safe "$LOG_FILE")</string>
</dict>
</plist>
EOF
  plutil -lint "$PLIST" >/dev/null || die "plist не прошёл plutil -lint"
}

install() {
  is_macos || die "автопилот ставится только на macOS (рабочее место)"
  launchctl bootout "$DOMAIN/$LABEL" 2>/dev/null || true
  write_plist
  launchctl bootstrap "$DOMAIN" "$PLIST"
  echo "автопилот установлен: $LABEL, лог $LOG_FILE"
  echo "цели: delegate queue add --goal goal.md (в каталоге репозитория); итог — уведомление macOS"
}

uninstall() {
  launchctl bootout "$DOMAIN/$LABEL" 2>/dev/null || true
  rm -f "$PLIST"
  echo "автопилот удалён (очередь и запуски не тронуты)"
}

status() {
  if launchctl print "$DOMAIN/$LABEL" >/dev/null 2>&1; then
    launchctl print "$DOMAIN/$LABEL" | sed -En 's/^[[:space:]]*(state|pid|last exit code) = /\1: /p'
  else
    echo "автопилот не установлен"
  fi
}

case "${1:-}" in
  install) install ;;
  uninstall) uninstall ;;
  status) status ;;
  logs) tail -n 50 "$LOG_FILE" ;;
  *) die "использование: $0 install|uninstall|status|logs" ;;
esac
