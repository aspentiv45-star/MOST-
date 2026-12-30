#!/usr/bin/env bash
# Install the tested support contact release on a standard MOST bot host.
set -euo pipefail
umask 077
cd /opt/most
test -f bot.py && test -f split.py && test -x venv/bin/python || {
    echo 'Не найдена стандартная установка MOST в /opt/most'
    exit 1
}
current=$(sha256sum bot.py | cut -d' ' -f1)
case "$current" in
    c5da942c8cf1b8a2954ad6ec0f7e5e25e6c8d6c56a5f994799725a9957f11c83) echo 'Поддержка уже установлена.'; exit 0 ;;
    02dacae0fa073fe506f8308926b2e4ef62af5d41c8af5f08815f3e54da2b5437) ;;
    *) echo 'Версия бота отличается от проверенной версии с полным баном. Файлы не изменены.'; exit 1 ;;
esac
dir=$(mktemp -d /opt/most/support-update.XXXXXXXX)
base=https://raw.githubusercontent.com/aspentiv45-star/MOST-/75cda5c16cbef270a8d316072e182b9ec739972a/bot
for file in bot.py test_fullban.py test_support.py; do
    curl -fsSL --retry 2 --max-time 45 "$base/$file" -o "$dir/$file"
done
(
    cd "$dir"
    sha256sum -c <<'HASHES'
c5da942c8cf1b8a2954ad6ec0f7e5e25e6c8d6c56a5f994799725a9957f11c83  bot.py
8e5acd5a676b61fec7bbfb69a3429c8fffd80f1490477c496b6d53f688f2664b  test_support.py
d1053bb614199d52c4a52d7686f37b9744b381026060bbd23eea7b33f2d81dc8  test_fullban.py
HASHES
)
cp split.py "$dir/"
venv/bin/python "$dir/test_fullban.py"
venv/bin/python "$dir/test_support.py"
echo "$current  bot.py" | sha256sum -c -
cp -p bot.py "$dir/previous.py"
echo "Резервная копия: $dir/previous.py"
cp -p bot.py "$dir/staged"
cat "$dir/bot.py" > "$dir/staged"
mv -f "$dir/staged" bot.py
if systemctl restart most-bot && sleep 5 && systemctl is-active --quiet most-bot; then
    echo 'Готово. В клиентском боте нажмите /start → «Поддержка» → «Написать @sttfvv123».'
else
    echo 'Бот не запустился. Возвращаю предыдущую версию.'
    cp -p "$dir/previous.py" "$dir/restore"
    mv -f "$dir/restore" bot.py
    systemctl restart most-bot
    exit 1
fi
