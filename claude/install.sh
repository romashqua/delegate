#!/usr/bin/env bash
# Подключает local-ai к Claude Code: skill local-team и правило архитектора в глобальном CLAUDE.md.
# Запуск: claude/install.sh            — установить
#         claude/install.sh --uninstall — убрать
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
CLAUDE_HOME="$HOME/.claude"
SKILL_LINK="$CLAUDE_HOME/skills/local-team"
GLOBAL_MD="$CLAUDE_HOME/CLAUDE.md"
RULE_LINE="@$ROOT/claude/ARCHITECT.md"

uninstall() {
  if [ -L "$SKILL_LINK" ]; then
    rm "$SKILL_LINK"
  fi
  if [ -f "$GLOBAL_MD" ] && grep -qxF "$RULE_LINE" "$GLOBAL_MD"; then
    grep -vxF "$RULE_LINE" "$GLOBAL_MD" >"$GLOBAL_MD.tmp"
    mv "$GLOBAL_MD.tmp" "$GLOBAL_MD"
  fi
  echo "local-ai отключён от Claude Code"
}

install() {
  mkdir -p "$CLAUDE_HOME/skills"
  if [ -e "$SKILL_LINK" ] && [ ! -L "$SKILL_LINK" ]; then
    echo "ОШИБКА: $SKILL_LINK уже существует и это не ссылка — разберись вручную" >&2
    exit 1
  fi
  ln -sfn "$ROOT/claude/skills/local-team" "$SKILL_LINK"
  touch "$GLOBAL_MD"
  if ! grep -qxF "$RULE_LINE" "$GLOBAL_MD"; then
    printf '\n%s\n' "$RULE_LINE" >>"$GLOBAL_MD"
  fi
  echo "skill:   $SKILL_LINK -> $ROOT/claude/skills/local-team"
  echo "правило: $RULE_LINE в $GLOBAL_MD"
  echo "Действует с новой сессии Claude Code. Убрать: $0 --uninstall"
}

case "${1:-}" in
  --uninstall) uninstall ;;
  "") install ;;
  *) echo "usage: $0 [--uninstall]" >&2; exit 2 ;;
esac
