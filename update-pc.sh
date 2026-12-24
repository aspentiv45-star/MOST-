#!/usr/bin/env bash
# Install the tested PC profile release on a standard MOST bot host.
set -euo pipefail
umask 077
cd /opt/most
test -f bot.py && test -f split.py && test -x venv/bin/python || {
    echo 'Не найдена стандартная установка MOST в /opt/most'
    exit 1
}
dir=$(mktemp -d /opt/most/pc-update.XXXXXXXX)
base=https://raw.githubusercontent.com/aspentiv45-star/MOST-/db9c256831cae76caa85afb52a9794e58a542a1b/bot
for file in bot.py test_pcgame.py; do
    curl -fsSL --retry 2 --max-time 45 "$base/$file" -o "$dir/$file"
done
(
    cd "$dir"
    sha256sum -c <<'HASHES'
aa40cf9809f196870bffa794e935cf67c36cb7874124ca8e662986f918280501  bot.py
1b4ded881b371161ac31961205aacf6f7166aea5483942b35e26683e59c02bda  test_pcgame.py
HASHES
)
cp split.py "$dir/"
venv/bin/python "$dir/test_pcgame.py"
cp -p bot.py "$dir/previous.py"
echo "Резервная копия: $dir/previous.py"
cp -p bot.py "$dir/staged"
cat "$dir/bot.py" > "$dir/staged"
mv -f "$dir/staged" bot.py
if systemctl restart most-bot && sleep 5 && systemctl is-active --quiet most-bot; then
    echo 'MOST обновлён. В боте выберите «Игровой» → «Для ПК» и импортируйте новый файл в AmneziaWG.'
else
    echo 'Бот не запустился. Возвращаю предыдущую версию.'
    cp -p "$dir/previous.py" "$dir/restore"
    mv -f "$dir/restore" bot.py
    systemctl restart most-bot
    exit 1
fi
