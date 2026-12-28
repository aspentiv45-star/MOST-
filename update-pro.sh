#!/usr/bin/env bash
# Install the tested Free / Pro release on a standard MOST bot host.
set -euo pipefail
umask 077
cd /opt/most
test -f bot.py && test -f split.py && test -x venv/bin/python || {
    echo 'Не найдена стандартная установка MOST в /opt/most'
    exit 1
}
dir=$(mktemp -d /opt/most/pro-update.XXXXXXXX)
base=https://raw.githubusercontent.com/aspentiv45-star/MOST-/8e42e4d74c4a9f00eca9a397dc1203462e20a783/bot
for file in bot.py test_pro.py; do
    curl -fsSL --retry 2 --max-time 45 "$base/$file" -o "$dir/$file"
done
(
    cd "$dir"
    sha256sum -c <<'HASHES'
ecc0aa76f4eb9d22854ea0dddf62bd25df8cbc22bdaae714425bb3c0286187da  bot.py
71dbd06916998050c95b65619c587d3b2f76c693fada3e497efdc588219afff8  test_pro.py
HASHES
)
cp split.py "$dir/"
venv/bin/python "$dir/test_pro.py"
cp -p bot.py "$dir/previous.py"
echo "Резервная копия: $dir/previous.py"
cp -p bot.py "$dir/staged"
cat "$dir/bot.py" > "$dir/staged"
mv -f "$dir/staged" bot.py
if systemctl restart most-bot && sleep 5 && systemctl is-active --quiet most-bot; then
    echo 'Готово. В клиентском боте откройте /pro или «Личный кабинет» → «Подписка Free / Pro».'
else
    echo 'Бот не запустился. Возвращаю предыдущую версию.'
    cp -p "$dir/previous.py" "$dir/restore"
    mv -f "$dir/restore" bot.py
    systemctl restart most-bot
    exit 1
fi
