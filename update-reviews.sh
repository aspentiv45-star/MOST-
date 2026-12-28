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
base=https://raw.githubusercontent.com/aspentiv45-star/MOST-/98a19460f78f61e8d6ae8fe6a3e5f44a9decbf46/bot
for file in bot.py test_reviews.py; do
    curl -fsSL --retry 2 --max-time 45 "$base/$file" -o "$dir/$file"
done
(
    cd "$dir"
    sha256sum -c <<'HASHES'
39019c5837c33966c4c6fb206acc95a77b9d8eaa960843527c3691655197cf84  bot.py
2303c6b490b480bd26a759c0f92d216d54f3812d9ff387a6c33df9ddd714c339  test_reviews.py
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
    echo 'Готово. Для «Дня отзывов» откройте /reviews в админ-боте.'
else
    echo 'Бот не запустился. Возвращаю предыдущую версию.'
    cp -p "$dir/previous.py" "$dir/restore"
    mv -f "$dir/restore" bot.py
    systemctl restart most-bot
    exit 1
fi
