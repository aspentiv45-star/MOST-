#!/usr/bin/env bash
# Install the tested full ban release on a standard MOST bot host.
set -euo pipefail
umask 077
cd /opt/most
test -f bot.py && test -f split.py && test -x venv/bin/python || {
    echo 'Не найдена стандартная установка MOST в /opt/most'
    exit 1
}
dir=$(mktemp -d /opt/most/ban-update.XXXXXXXX)
base=https://raw.githubusercontent.com/aspentiv45-star/MOST-/c438826f97e00c9142d6bf2ff251ca06fd9d6c03/bot
for file in bot.py test_fullban.py; do
    curl -fsSL --retry 2 --max-time 45 "$base/$file" -o "$dir/$file"
done
(
    cd "$dir"
    sha256sum -c <<'HASHES'
02dacae0fa073fe506f8308926b2e4ef62af5d41c8af5f08815f3e54da2b5437  bot.py
d1053bb614199d52c4a52d7686f37b9744b381026060bbd23eea7b33f2d81dc8  test_fullban.py
HASHES
)
cp split.py "$dir/"
venv/bin/python "$dir/test_fullban.py"
cp -p bot.py "$dir/previous.py"
echo "Резервная копия: $dir/previous.py"
cp -p bot.py "$dir/staged"
cat "$dir/bot.py" > "$dir/staged"
mv -f "$dir/staged" bot.py
if systemctl restart most-bot && sleep 5 && systemctl is-active --quiet most-bot; then
    echo 'Готово. В админ-боте откройте «Клиенты» → карточка клиента → «Полный бан».'
else
    echo 'Бот не запустился. Возвращаю предыдущую версию.'
    cp -p "$dir/previous.py" "$dir/restore"
    mv -f "$dir/restore" bot.py
    systemctl restart most-bot
    exit 1
fi
