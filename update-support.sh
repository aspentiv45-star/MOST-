#!/usr/bin/env bash
# Apply only the support menu changes to the installed MOST bot.
set -euo pipefail
umask 077
cd /opt/most
test -f bot.py && test ! -L bot.py && test -f split.py && test -x venv/bin/python || {
    echo 'Не найдена стандартная установка MOST в /opt/most'
    exit 1
}
exec 9>.support-update.lock
flock -n 9 || { echo 'Обновление уже выполняется.'; exit 1; }
dir=$(mktemp -d /opt/most/support-update.XXXXXXXX)
cp -p bot.py "$dir/previous.py"
echo "Резервная копия: $dir/previous.py"
venv/bin/python -I - "$dir" <<'PY'
import hashlib
import sys
from pathlib import Path

directory = Path(sys.argv[1])
original = (directory / "previous.py").read_bytes()
newline = "\r\n" if b"\r\n" in original else "\n"
s = original.decode("utf-8").replace("\r\n", "\n")


def incompatible(section):
    digest = hashlib.sha256(original).hexdigest()
    sys.exit(f"Не удалось распознать раздел «{section}». Бот не изменён. SHA256 {digest}")


def change(old, new, section):
    global s
    if s.count(old) != 1:
        incompatible(section)
    s = s.replace(old, new, 1)


if 'BTN_SUPPORT = "🆘 Поддержка"' in s and 'SUPPORT_USERNAME = "sttfvv123"' in s:
    if 'url=f"https://t.me/{SUPPORT_USERNAME}"' not in s:
        incompatible("ссылка поддержки")
    (directory / "bot.py").write_bytes(original)
    sys.exit(0)

if "SUPPORT_USERNAME =" in s or "BTN_SUPPORT_OLD =" in s:
    incompatible("контакт поддержки")

change('BTN_SUPPORT = "🆘 Нужна помощь"', '''BTN_SUPPORT = "🆘 Поддержка"
BTN_SUPPORT_OLD = "🆘 Нужна помощь"
SUPPORT_USERNAME = "sttfvv123"''', "кнопка")
change('KEYBOARD = ReplyKeyboardMarkup([[BTN_BUY], [BTN_HELP, BTN_CABINET]],',
       'KEYBOARD = ReplyKeyboardMarkup([[BTN_BUY], [BTN_HELP, BTN_CABINET], [BTN_SUPPORT]],', "главное меню")
change('menu = filters.Text(variants(BTN_BUY, BTN_LIST, BTN_HELP, BTN_NEWS, BTN_SUPPORT,',
       'menu = filters.Text(variants(BTN_BUY, BTN_LIST, BTN_HELP, BTN_NEWS, BTN_SUPPORT, BTN_SUPPORT_OLD,',
       "обработка меню")
change('filters.Text(variants(BTN_SUPPORT)), support_start',
       'filters.Text(variants(BTN_SUPPORT, BTN_SUPPORT_OLD)), support_start', "обращения")
change('BotCommand("support", "Нужна помощь")', 'BotCommand("support", "Поддержка")', "команда /support")
change(r'''SUPPORT_TEXT = ("🆘 Выберите тему или сразу опишите проблему одним сообщением: что не работает, на каком устройстве, "
                "через Wi-Fi или мобильный интернет. Можно прислать скриншот ошибки с подписью. "
                "Администратор ответит здесь.\n\nЕсли передумали — напишите «отмена».")''',
       r'''SUPPORT_TEXT = (
    "🆘 Поддержка AspentivVPN\n\n"
    f"Напишите напрямую @{SUPPORT_USERNAME} или оставьте обращение в этом боте.\n\n"
    "Для обращения выберите тему или сразу опишите проблему одним сообщением. "
    "Укажите устройство и тип сети (Wi-Fi или мобильная). Можно приложить скриншот с подписью.\n\n"
    "Для отмены напишите «отмена»."
)''', "текст поддержки")
change('SUPPORT_BUTTONS = InlineKeyboardMarkup([', '''SUPPORT_BUTTONS = InlineKeyboardMarkup([
    [InlineKeyboardButton(f"💬 Написать @{SUPPORT_USERNAME}", url=f"https://t.me/{SUPPORT_USERNAME}")],''',
       "ссылка поддержки")

# Older versions may lack some of the help hints.
s = s.replace('"Остальное — напрямую. Чего-то не хватает — напишите в «🆘 Нужна помощь».</blockquote>"',
              'f"Остальное — напрямую. Чего-то не хватает — нажмите «{BTN_SUPPORT}».</blockquote>"')
s = s.replace('# Скриншот проблемы в «Нужна помощь»', '# Скриншот проблемы в разделе поддержки')
s = s.replace('"Видео-инструкция пока не загружена — напишите в «🆘 Нужна помощь»."',
              'f"Видео-инструкция пока не загружена. Нажмите «{BTN_SUPPORT}»."')
s = s.replace('"✅ Бан снят — снова можно писать в «🆘 Нужна помощь»."',
              'f"✅ Бан снят. Снова можно отправлять обращения через «{BTN_SUPPORT}»."')
compile(s, "bot.py", "exec")
(directory / "bot.py").write_bytes(s.replace("\n", newline).encode("utf-8"))
PY

cp split.py "$dir/"
base=https://raw.githubusercontent.com/aspentiv45-star/MOST-/75cda5c16cbef270a8d316072e182b9ec739972a/bot
check_test() {
    curl -fsSL --retry 2 --max-time 45 "$base/$1" -o "$dir/$1"
    echo "$2  $dir/$1" | sha256sum -c -
    STATE_DB="$dir/test.sqlite3" STATE_FILE="$dir/test.json" venv/bin/python "$dir/$1"
}
check_test test_support.py 8e5acd5a676b61fec7bbfb69a3429c8fffd80f1490477c496b6d53f688f2664b
if grep -q '^async def full_ban_guard(' "$dir/previous.py"; then
    check_test test_fullban.py d1053bb614199d52c4a52d7686f37b9744b381026060bbd23eea7b33f2d81dc8
fi
cmp -s "$dir/previous.py" bot.py || { echo 'Файл изменился во время проверки. Установка отменена.'; exit 1; }
if cmp -s "$dir/bot.py" bot.py; then
    echo 'Поддержка уже установлена. Нажмите /start в клиентском боте.'
    exit 0
fi
cp -p "$dir/previous.py" "$dir/staged"
cat "$dir/bot.py" > "$dir/staged"
mv -f "$dir/staged" bot.py
if systemctl restart most-bot && sleep 5 && systemctl is-active --quiet most-bot; then
    echo 'Готово. В клиентском боте нажмите /start → «Поддержка» → «Написать @sttfvv123».'
else
    echo 'Бот не запустился. Возвращаю предыдущую версию.'
    cmp -s bot.py "$dir/bot.py" || { echo 'Файл изменён извне. Проверьте его вручную.'; exit 1; }
    cp -p "$dir/previous.py" "$dir/restore"
    mv -f "$dir/restore" bot.py
    systemctl restart most-bot
    exit 1
fi
