#!/bin/zsh
# Interactive local operator menu. Configuration is read as data by Python.
set -u
TASK_DIR="${0:A:h}"
TASK_PY="$TASK_DIR/.venv/bin/python"
TASK_RUNTIME="$HOME/Library/Application Support/REA Growth"
if [[ ! -x "$TASK_PY" ]]; then
  print 'Сначала: /opt/homebrew/bin/python3.12 setup_env.py'
  read -r '?Enter для выхода: '
  exit 2
fi
print 'REA Growth — локальная настройка и управление'
print '1. Подготовить/обновить runtime и установить ОТКЛЮЧЁННЫЙ LaunchAgent'
print '2. Открыть конфигурацию runtime (ключи/бюджет вводятся только локально)'
print '3. Google Desktop OAuth (потребуется private client JSON)'
print '4. Проверить локальную готовность и статус (без сети/модели)'
print '5. Проверить бесплатные live-предпосылки и активировать'
print '6. Остановить и отключить автозапуск'
print '7. Удалить LaunchAgent, сохранив runtime и данные'
print '8. Создать backup остановленного runtime'
read -r 'TASK_CHOICE?Номер: '
case "$TASK_CHOICE" in
  1) "$TASK_PY" "$TASK_DIR/ops.py" stage && "$TASK_PY" "$TASK_DIR/ops.py" install ;;
  2) if [[ -f "$TASK_RUNTIME/.env" ]]; then /usr/bin/open -e "$TASK_RUNTIME/.env"; else print 'Сначала пункт 1.'; fi ;;
  3) read -r 'TASK_CLIENT?Абсолютный путь к OAuth client JSON (права 600, без кавычек): '
     "$TASK_PY" "$TASK_DIR/ops.py" auth-google --client-file "$TASK_CLIENT" ;;
  4) "$TASK_PY" "$TASK_DIR/ops.py" check
     "$TASK_PY" "$TASK_DIR/ops.py" status ;;
  5) "$TASK_PY" "$TASK_DIR/ops.py" activate --live ;;
  6) "$TASK_PY" "$TASK_DIR/ops.py" deactivate ;;
  7) "$TASK_PY" "$TASK_DIR/ops.py" uninstall ;;
  8) read -r 'TASK_ARCHIVE?Абсолютный путь НОВОЙ папки backup (содержит секреты): '
     "$TASK_PY" "$TASK_DIR/ops.py" backup --archive "$TASK_ARCHIVE" ;;
  *) print 'Ничего не изменено.' ;;
esac
read -r '?Enter для закрытия: '
