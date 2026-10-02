#!/usr/bin/env bash
# local-ai: установка одной командой на каждой машине кластера. Совместим с bash 3.2 (macOS).
# Повторный запуск безопасен: готовые шаги пропускаются. Ключи не печатаются и не попадают в argv.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")" && pwd)"
# shellcheck source=lib/common.sh
. "$ROOT/lib/common.sh"
# shellcheck source=lib/bootstrap/common.sh
. "$ROOT/lib/bootstrap/common.sh"
# shellcheck source=lib/bootstrap/workstation.sh
. "$ROOT/lib/bootstrap/workstation.sh"
# shellcheck source=lib/bootstrap/nodes.sh
. "$ROOT/lib/bootstrap/nodes.sh"
# shellcheck source=lib/bootstrap/check.sh
. "$ROOT/lib/bootstrap/check.sh"

usage() {
  cat <<'EOF'
usage: ./bootstrap.sh <роль|check> [опции]

Порядок: сначала workstation (создаёт ключ кластера), потом узлы, потом снова workstation или delegate status.

  workstation   рабочее место (Mac с Claude Code): workstation/setup.sh, cluster.env, шлюз NVIDIA,
                delegate status, по согласию claude/install.sh
      --mac-host <имя|IP>        M2 Max в Tailscale -> MAC_NODE в cluster.env
      --lenovo-host <имя|IP>     Lenovo в Tailscale -> LENOVO_NODE в cluster.env
  mac-node      M2 Max: mac/setup.sh, ключ кластера, по желанию лимит GPU и pmset, узел и автозапуск
  lenovo-node   Lenovo: lenovo/setup.sh, ключ кластера, power.sh, firewall.sh, сервис local-ai-node
      --workstation-ip <IP|имя>  рабочее место: только ему открыт порт 8080
  check         проверка здоровья по роли машины
      --role workstation|mac-node|lenovo-node   если метки ~/.config/local-ai/bootstrap.env ещё нет

Для ролей:
  --skip-setup    не запускать setup.sh (быстрый повтор после первой установки)
  --replace-key   (узлы) вставить ключ кластера заново, даже если он уже есть
  -h, --help      эта справка
EOF
}

COMMAND=""
MAC_HOST=""
LENOVO_HOST=""
WS_ADDR=""
ROLE_OPT=""
SKIP_SETUP=0
REPLACE_KEY=0

# only_for ОПЦИЯ РОЛЬ... — опция допустима только для этих команд
only_for() {
  local opt="$1" role
  shift
  for role in "$@"; do
    [ "$COMMAND" != "$role" ] || return 0
  done
  die "$opt не подходит к команде $COMMAND (только: $*)"
}

# opt_value ОПЦИЯ [значение] — значение есть и не похоже на следующую опцию
opt_value() {
  [ $# -ge 2 ] && [ -n "$2" ] || die "$1: нужно значение"
  case "$2" in
    -*) die "$1: нужно значение, а не «$2»" ;;
  esac
  printf '%s\n' "$2"
}

parse_args() {
  if [ $# -eq 0 ]; then
    usage >&2
    exit 2
  fi
  case "$1" in
    workstation | mac-node | lenovo-node | check) COMMAND="$1" ;;
    -h | --help | help)
      usage
      exit 0
      ;;
    *)
      usage >&2
      die "неизвестная команда «$1»"
      ;;
  esac
  shift
  while [ $# -gt 0 ]; do
    case "$1" in
      --mac-host)
        only_for "$1" workstation
        MAC_HOST="$(opt_value "$@")"
        shift 2
        ;;
      --lenovo-host)
        only_for "$1" workstation
        LENOVO_HOST="$(opt_value "$@")"
        shift 2
        ;;
      --workstation-ip)
        only_for "$1" lenovo-node
        WS_ADDR="$(opt_value "$@")"
        shift 2
        ;;
      --role)
        only_for "$1" check
        ROLE_OPT="$(opt_value "$@")"
        case "$ROLE_OPT" in
          workstation | mac-node | lenovo-node) ;;
          *) die "--role: нужно workstation, mac-node или lenovo-node, а не «${ROLE_OPT}»" ;;
        esac
        shift 2
        ;;
      --skip-setup)
        only_for "$1" workstation mac-node lenovo-node
        SKIP_SETUP=1
        shift
        ;;
      --replace-key)
        only_for "$1" mac-node lenovo-node
        REPLACE_KEY=1
        shift
        ;;
      -h | --help)
        usage
        exit 0
        ;;
      *) die "неизвестная опция «$1» (справка: ./bootstrap.sh --help)" ;;
    esac
  done
}

main() {
  parse_args "$@"
  case "$COMMAND" in
    workstation) bootstrap_workstation "$MAC_HOST" "$LENOVO_HOST" "$SKIP_SETUP" ;;
    mac-node) bootstrap_mac_node "$SKIP_SETUP" "$REPLACE_KEY" ;;
    lenovo-node) bootstrap_lenovo_node "$WS_ADDR" "$SKIP_SETUP" "$REPLACE_KEY" ;;
    check) run_check "$ROLE_OPT" ;;
  esac
}

main "$@"
