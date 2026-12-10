#!/usr/bin/env bash
# Bambu P1S — управление фоновым наблюдателем Bambu Lab P1S (macOS LaunchAgent).
# Использование:
#   bash scripts/observer_ctl.sh install [--code 12345678] [--ip 192.168.1.100]
#   bash scripts/observer_ctl.sh status
#   bash scripts/observer_ctl.sh logs
#   bash scripts/observer_ctl.sh restart
#   bash scripts/observer_ctl.sh stop
#   bash scripts/observer_ctl.sh uninstall

set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
LABEL="com.bambu-cad-qa.observer"
PLIST="$HOME/Library/LaunchAgents/${LABEL}.plist"
ENV_FILE="$ROOT/.env.bambu"
LOG_DIR="$ROOT/logs"
LOG_FILE="$LOG_DIR/bambu_observer.log"
STATE_FILE="$ROOT/data/observer_state.json"
PYTHON_BIN="$(command -v python3)"
UID_NUM="$(id -u)"

CMD="${1:-status}"
shift || true

ARG_IP=""
ARG_CODE=""
ARG_SERIAL=""
while [[ $# -gt 0 ]]; do
  case "$1" in
    --ip) ARG_IP="$2"; shift 2 ;;
    --code) ARG_CODE="$2"; shift 2 ;;
    --serial) ARG_SERIAL="$2"; shift 2 ;;
    *) echo "Неизвестный аргумент: $1" >&2; exit 1 ;;
  esac
done

ensure_env() {
  if [[ -n "$ARG_CODE" || ! -f "$ENV_FILE" ]]; then
    local ip="${ARG_IP:-}"
    local serial="${ARG_SERIAL:-}"
    local code="${ARG_CODE:-}"

    if [[ -z "$code" && -f "$ENV_FILE" ]]; then
      # Сохраним существующий код, если файл уже есть
      return
    fi

    if [[ -z "$ip" || -z "$code" ]]; then
      echo "Настройка подключения к Bambu Lab P1S (данные сохранятся локально в .env.bambu, в Git не попадут):"
      if [[ -z "$ip" ]]; then
        read -r -p "  IP принтера (подсказка: python3 scripts/find_bambu.py): " ip
      fi
      if [[ -z "$serial" ]]; then
        read -r -p "  Серийник P1S (опционально, Enter = автоопределение): " serial || true
      fi
      if [[ -z "$code" ]]; then
        read -r -s -p "  LAN Access Code (8 символов с экрана P1S): " code
        echo ""
      fi
    fi

    if [[ -z "$ip" ]]; then
      echo "Ошибка: IP принтера пустой." >&2
      exit 1
    fi
    if [[ -z "$code" ]]; then
      echo "Ошибка: LAN Access Code пустой." >&2
      exit 1
    fi

    cat > "$ENV_FILE" <<EOF
BAMBU_IP=$ip
BAMBU_ACCESS_CODE=$code
BAMBU_SERIAL=$serial
EOF
    chmod 600 "$ENV_FILE"
    echo "Сохранено в $ENV_FILE (chmod 600)."
  fi
}

write_plist() {
  mkdir -p "$HOME/Library/LaunchAgents" "$LOG_DIR"
  local path_env
  path_env="$(dirname "$PYTHON_BIN"):/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"

  cat > "$PLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>${LABEL}</string>
  <key>ProgramArguments</key>
  <array>
    <string>${PYTHON_BIN}</string>
    <string>-u</string>
    <string>${ROOT}/scripts/bambu_observer.py</string>
  </array>
  <key>WorkingDirectory</key>
  <string>${ROOT}</string>
  <key>EnvironmentVariables</key>
  <dict>
    <key>PATH</key>
    <string>${path_env}</string>
    <key>PYTHONUNBUFFERED</key>
    <string>1</string>
  </dict>
  <key>RunAtLoad</key>
  <true/>
  <key>KeepAlive</key>
  <true/>
  <key>ThrottleInterval</key>
  <integer>10</integer>
  <key>StandardOutPath</key>
  <string>${LOG_FILE}</string>
  <key>StandardErrorPath</key>
  <string>${LOG_FILE}</string>
</dict>
</plist>
EOF
}

load_agent() {
  launchctl bootout "gui/${UID_NUM}" "$PLIST" 2>/dev/null || true
  launchctl bootstrap "gui/${UID_NUM}" "$PLIST"
  launchctl kickstart -k "gui/${UID_NUM}/${LABEL}" 2>/dev/null || true
}

case "$CMD" in
  install)
    ensure_env
    echo "Проверяю подключение к P1S..."
    "$PYTHON_BIN" "$ROOT/scripts/bambu_observer.py" --once
    write_plist
    load_agent
    echo ""
    echo "✅ Bambu P1S Observer установлен и запущен в фоне!"
    echo "   Лог:    $LOG_FILE"
    echo "   Статус: bash scripts/observer_ctl.sh status"
    ;;
  restart)
    [[ -f "$PLIST" ]] || { echo "Сначала выполни: bash scripts/observer_ctl.sh install" >&2; exit 1; }
    load_agent
    echo "✅ Observer перезапущен."
    ;;
  stop)
    launchctl bootout "gui/${UID_NUM}" "$PLIST" 2>/dev/null || true
    echo "⏹️  Observer остановлен."
    ;;
  uninstall)
    launchctl bootout "gui/${UID_NUM}" "$PLIST" 2>/dev/null || true
    rm -f "$PLIST"
    echo "🗑️  LaunchAgent удалён ($PLIST). Файл .env.bambu сохранён."
    ;;
  logs)
    mkdir -p "$LOG_DIR"
    touch "$LOG_FILE"
    tail -n 40 -f "$LOG_FILE"
    ;;
  status)
    echo "=== LaunchAgent (${LABEL}) ==="
    if launchctl print "gui/${UID_NUM}/${LABEL}" >/dev/null 2>&1; then
      launchctl print "gui/${UID_NUM}/${LABEL}" 2>/dev/null | grep -E "state =|pid =|last exit" || true
    else
      echo "  не запущен (установить: bash scripts/observer_ctl.sh install)"
    fi
    if [[ -f "$STATE_FILE" ]]; then
      echo ""
      echo "=== Состояние observer'а ==="
      cat "$STATE_FILE"
    fi
    if [[ -f "$LOG_FILE" ]]; then
      echo ""
      echo "=== Последние строки лога ==="
      tail -n 12 "$LOG_FILE"
    fi
    ;;
  *)
    echo "Использование: bash scripts/observer_ctl.sh {install|status|logs|restart|stop|uninstall}" >&2
    exit 1
    ;;
esac
