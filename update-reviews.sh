#!/usr/bin/env bash
# Install the tested Review Day release on a standard MOST bot host.
set -euo pipefail
umask 077
cd /opt/most
test -f bot.py && test -f split.py && test -x venv/bin/python || {
    echo 'Не найдена стандартная установка MOST в /opt/most'
    exit 1
}
dir=$(mktemp -d /opt/most/reviews-update.XXXXXXXX)
base=https://raw.githubusercontent.com/aspentiv45-star/MOST-/3b4f0d6dbdd5dc5263e4ecdbac7d65a566990e0d/bot
for file in bot.py test_reviews.py; do
    curl -fsSL --retry 2 --max-time 45 "$base/$file" -o "$dir/$file"
done
(
    cd "$dir"
    sha256sum -c <<'HASHES'
e20ccfd07f10af9041f25ed17ec4436a76ce45353d4e65ed2be4898f524f2d30  bot.py
6da39937b3e3d78a394a8af5742c959e31f080b2b440300423c82537aef19fee  test_reviews.py
HASHES
)
cp split.py "$dir/"
venv/bin/python "$dir/test_reviews.py"
cp -p bot.py "$dir/previous.py"
echo "Резервная копия: $dir/previous.py"
cp -p bot.py "$dir/staged"
cat "$dir/bot.py" > "$dir/staged"
mv -f "$dir/staged" bot.py
if systemctl restart most-bot && sleep 5 && systemctl is-active --quiet most-bot; then
    echo 'Готово. В админ-боте откройте «Клиенты» → карточка клиента → «Скрыть смешные отзывы».'
else
    echo 'Бот не запустился. Возвращаю предыдущую версию.'
    cp -p "$dir/previous.py" "$dir/restore"
    mv -f "$dir/restore" bot.py
    systemctl restart most-bot
    exit 1
fi
