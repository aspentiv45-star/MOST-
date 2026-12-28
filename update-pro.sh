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
base=https://raw.githubusercontent.com/aspentiv45-star/MOST-/426737fdd34055404a9e40c55320235c458488a8/bot
for file in bot.py test_pro.py; do
    curl -fsSL --retry 2 --max-time 45 "$base/$file" -o "$dir/$file"
done
(
    cd "$dir"
    sha256sum -c <<'HASHES'
3d29258dd1b311a7f5c30575a35aa2e6b631e50f46685ef621b448179c09605c  bot.py
3b9b2cc82319cb9971cba8f44e021e01348ae8a2c456bd839708ebcabe1e40a7  test_pro.py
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
