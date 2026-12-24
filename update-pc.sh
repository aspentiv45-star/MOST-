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
base=https://raw.githubusercontent.com/aspentiv45-star/MOST-/fd5d9ea6bcdc3bde7b515fa7f2dd18e6fb777951/bot
for file in bot.py test_pcgame.py; do
    curl -fsSL --retry 2 --max-time 45 "$base/$file" -o "$dir/$file"
done
(
    cd "$dir"
    sha256sum -c <<'HASHES'
996c8d281d7c3e39f543ed747046d02bdf046b8085e0afebd53fa2320133fdea  bot.py
f39434f031342971135059ec2aad9217d88283f9767e4adca020731d7848733f  test_pcgame.py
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
    echo 'MOST обновлён. В боте выберите «Игровой» → «Для ПК» и импортируйте новый файл в AmneziaWG. Перезапустите Discord.'
else
    echo 'Бот не запустился. Возвращаю предыдущую версию.'
    cp -p "$dir/previous.py" "$dir/restore"
    mv -f "$dir/restore" bot.py
    systemctl restart most-bot
    exit 1
fi
