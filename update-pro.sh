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
base=https://raw.githubusercontent.com/aspentiv45-star/MOST-/4ad72e21f1f93d8c37113b8e3077d899e021df38/bot
for file in bot.py test_pro.py; do
    curl -fsSL --retry 2 --max-time 45 "$base/$file" -o "$dir/$file"
done
(
    cd "$dir"
    sha256sum -c <<'HASHES'
fc3cd970b0788a2cda4dcc246dcef693e7a10c627b776a4d82f99d44a7df5322  bot.py
3cd9b8683c881b9778b97cb24ef0b58bc2e73cdf895e0ed26a5b4fef5faaa40e  test_pro.py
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
