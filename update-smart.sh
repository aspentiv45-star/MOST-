#!/usr/bin/env bash
# Add only the optional split profile to an existing MOST installation.
set -euo pipefail
umask 077
cd /opt/most
[[ -f bot.py && ! -L bot.py && -f split.py && -x venv/bin/python ]] || {
    echo 'Стандартная установка MOST не найдена.'; exit 1;
}
exec 9>.support-update.lock
flock -n 9 || { echo 'Сейчас идёт другое обновление.'; exit 1; }
systemctl is-active --quiet most-bot || { echo 'Сначала проверьте состояние most-bot.'; exit 1; }
dir=$(mktemp -d /opt/most/smart-update.XXXXXXXX)
cp -p bot.py "$dir/previous.py"
echo "Резервная копия: $dir/previous.py"
fetch() {
    curl -fsSL --retry 2 --max-time 90 "https://raw.githubusercontent.com/aspentiv45-star/MOST-/$1/bot/$2" -o "$dir/$3"
    echo "$4  $dir/$3" | sha256sum -c -
}
release=904ca93c36126c78a80ea30db457afb2e57eac56
fetch b5924b114f7743684f63a5b74ca39e0b2724343f bot.py base.py 382c6eeb2b02a968a9ec670dae06e7cc7be78ea7da931e054d6115a5fe964421
fetch "$release" bot.py release.py d6d49a20a155ded550b530cdc9929f03b5d6623a43bce5e91f6c5622fb09e1b5
fetch "$release" test_smart_ru.py test_smart_ru.py 87eeb6338e81a8d479f9c0bb8cd542af8fcd518b5c376f869ef403880decdb8b
venv/bin/python -I - "$dir/base.py" "$dir/release.py" "$dir/previous.py" "$dir/bot.py" <<'PYTHON'
from pathlib import Path
import difflib, sys

base, release, original, target = map(Path, sys.argv[1:])
before = base.read_text().splitlines(True)
after = release.read_text().splitlines(True)
live = original.read_text()
applied = []
for group in difflib.SequenceMatcher(None, before, after).get_grouped_opcodes(3):
    i, j = group[0][1], group[-1][2]
    old = "".join(before[i:j])
    new = "".join(after[group[0][3]:group[-1][4]])
    if live.count(new) == 1 and old not in live:
        applied.append(True)
    elif live.count(old) == 1 and new not in live:
        live = live.replace(old, new, 1)
        applied.append(False)
    else:
        sys.exit(f"Неизвестная версия блока {i+1}. Файлы бота не изменены.")
if not applied or len(set(applied)) != 1:
    sys.exit("Обнаружена неполная установка. Бот не изменён.")
compile(live, "bot.py", "exec")
if b"\r\n" in original.read_bytes():
    live = live.replace("\n", "\r\n")
target.write_bytes(live.encode())
PYTHON
cp split.py "$dir/"
if [[ -f receipt_ocr.py ]]; then cp receipt_ocr.py "$dir/"; fi
STATE_DB="$dir/test.sqlite3" STATE_FILE="$dir/test.json" venv/bin/python "$dir/test_smart_ru.py"
cmp -s "$dir/previous.py" bot.py || { echo 'Файл бота изменился во время установки. Обновление отменено.'; exit 1; }
if cmp -s "$dir/bot.py" bot.py; then
    echo 'Умный VPN уже установлен.'; exit 0
fi
cp -p "$dir/previous.py" "$dir/staged"
cat "$dir/bot.py" > "$dir/staged"
mv -f "$dir/staged" bot.py
if systemctl restart most-bot && sleep 5 && systemctl is-active --quiet most-bot; then
    echo 'Готово. Мои конфиги → устройство → Режим → 🇷🇺 Умный VPN → Файл для AmneziaWG.'
else
    echo 'Бот не запустился. Восстанавливаю предыдущую версию.'
    cmp -s "$dir/bot.py" bot.py || { echo 'Файл бота изменён извне. Проверьте его вручную.'; exit 1; }
    cp -p "$dir/previous.py" "$dir/restore"
    mv -f "$dir/restore" bot.py
    systemctl restart most-bot
    exit 1
fi
