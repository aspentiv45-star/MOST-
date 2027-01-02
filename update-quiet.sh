#!/usr/bin/env bash
# Stop automatic awg1 loss/outage notifications only. Keep manual diagnostics.
set -euo pipefail
umask 077
cd /opt/most
[[ -f bot.py && ! -L bot.py && -x venv/bin/python ]] || { echo 'Не найдена стандартная установка MOST.'; exit 1; }
exec 9>.support-update.lock
flock -n 9 || { echo 'Сейчас идёт другое обновление.'; exit 1; }
systemctl is-active --quiet most-bot || { echo 'Сначала проверьте состояние most-bot.'; exit 1; }
dir=$(mktemp -d /opt/most/quiet-update.XXXXXXXX)
cp -p bot.py "$dir/previous.py"
echo "Резервная копия: $dir/previous.py"
venv/bin/python -I - "$dir/previous.py" "$dir/new.py" <<'PYTHON'
from pathlib import Path
import sys
source, target = map(Path, sys.argv[1:])
data = source.read_bytes()
s = data.decode().replace("\r\n", "\n")
edits = [
    ('TUN_CONF = os.path.join(os.path.dirname(CONF), "awg1.conf")\nTUN_PORT_RANGE',
     'TUN_CONF = os.path.join(os.path.dirname(CONF), "awg1.conf")\nTUN_ALERTS = os.environ.get("TUN_ALERTS", "0") == "1"\nTUN_PORT_RANGE'),
    ('    while True:\n        await asyncio.sleep(600)\n        if not os.path.exists(TUN_CONF)',
     '    if not TUN_ALERTS:\n        return\n    while True:\n        await asyncio.sleep(600)\n        if not os.path.exists(TUN_CONF)'),
    ('async def server_status():', 'async def server_status(*, include_tunnel=True):'),
    ('    if os.path.exists(os.path.join(os.path.dirname(CONF), "awg1.conf")):',
     '    if include_tunnel and os.path.exists(TUN_CONF):'),
    ('            _, problems = await server_status()',
     '            _, problems = await server_status(include_tunnel=TUN_ALERTS)'),
]
if all(s.count(new) == 1 for _, new in edits):
    target.write_bytes(data)
    sys.exit(0)
if 'TUN_ALERTS' in s or any(s.count(old) != 1 for old, _ in edits):
    sys.exit("Неизвестная версия проверок туннеля. Файлы бота не изменены.")
for old, new in edits:
    s = s.replace(old, new, 1)
compile(s, "bot.py", "exec")
if b"\r\n" in data:
    s = s.replace("\n", "\r\n")
target.write_bytes(s.encode())
PYTHON
cmp -s "$dir/previous.py" bot.py || { echo 'Бот изменился во время установки. Отмена.'; exit 1; }
if cmp -s "$dir/new.py" bot.py; then
    echo 'Обновление уже установлено.'; exit 0
fi
cp -p "$dir/previous.py" "$dir/staged"
cat "$dir/new.py" > "$dir/staged"
mv -f "$dir/staged" bot.py
if systemctl restart most-bot && sleep 5 && systemctl is-active --quiet most-bot; then
    echo 'Готово. Уведомления о российском туннеле по умолчанию отключены.'
else
    echo 'Бот не запустился. Возвращаю предыдущую версию.'
    cmp -s "$dir/new.py" bot.py || { echo 'Файл изменён извне. Проверьте его вручную.'; exit 1; }
    cp -p "$dir/previous.py" "$dir/restore"
    mv -f "$dir/restore" bot.py
    systemctl restart most-bot
    exit 1
fi
