#!/usr/bin/env bash
# Install the tested source survey release on a standard MOST bot host.
set -euo pipefail
umask 077
cd /opt/most
test -f bot.py && test -f split.py && test -x venv/bin/python || {
    echo 'Не найдена стандартная установка MOST в /opt/most'
    exit 1
}
dir=$(mktemp -d /opt/most/source-update.XXXXXXXX)
base=https://raw.githubusercontent.com/aspentiv45-star/MOST-/5fbd789909f5602a29936630fb90f9c5c1610795/bot
for file in bot.py test_source.py; do
    curl -fsSL --retry 2 --max-time 45 "$base/$file" -o "$dir/$file"
done
(
    cd "$dir"
    sha256sum -c <<'HASHES'
d4f46685aa8c94453900f1a7270245c81d844671fedbf33c07cbe68119a4b26e  bot.py
646b31ea2c403ec5c9c6645c74bcb17559b52f8bada78d766219b24bbbee16f7  test_source.py
HASHES
)
cp split.py "$dir/"
venv/bin/python "$dir/test_source.py"
cp -p bot.py "$dir/previous.py"
echo "Резервная копия: $dir/previous.py"
cp -p bot.py "$dir/staged"
cat "$dir/bot.py" > "$dir/staged"
mv -f "$dir/staged" bot.py
if systemctl restart most-bot && sleep 5 && systemctl is-active --quiet most-bot; then
    echo 'Готово. Для проверки заявок откройте /sources в админ-боте.'
else
    echo 'Бот не запустился. Возвращаю предыдущую версию.'
    cp -p "$dir/previous.py" "$dir/restore"
    mv -f "$dir/restore" bot.py
    systemctl restart most-bot
    exit 1
fi
