#!/usr/bin/env bash
# One-time MOST migration. Keep the local DNS forwarder for existing configs.
set -Eeuo pipefail
umask 077
cd /opt/most
test -f bot.py && test -x venv/bin/python || { echo 'Проверьте установку /opt/most'; exit 1; }
backup=$(mktemp -d /opt/most/backup-direct.XXXXXXXX)
echo "Копия: $backup"
cp -a bot.py "$backup/bot.py"
curl -fsSL --retry 2 --max-time 45 https://raw.githubusercontent.com/aspentiv45-star/MOST-/58cd679b2bd89ff12d1c163b1dd35575bdf3ffbe/bot/bot.py -o "$backup/new.py"
echo "0dbc305e5263e7d67b027159b9590a44bf046c76381041d8f8ffe46955cb9939  $backup/new.py" | sha256sum -c -
venv/bin/python -m py_compile "$backup/new.py"
conf=/etc/dnsmasq.d/most.conf
timer=most-adblock-update.timer
restore_timer=0
rollback() {
    trap - ERR
    set +e
    echo "Ошибка обновления. Восстанавливаю файлы из $backup"
    cp -a "$backup/bot.py" bot.py
    if [[ -f "$backup/most.conf" ]]; then
        cp -a "$backup/most.conf" "$conf"
        systemctl restart dnsmasq
    fi
    if (( restore_timer )); then systemctl enable --now "$timer"; fi
    systemctl restart most-bot
    exit 1
}
trap rollback ERR
if grep -qxF 'conf-file=/var/lib/most/adblock.conf' "$conf" 2>/dev/null; then
    cp -a "$conf" "$backup/most.conf"
    if systemctl is-enabled --quiet "$timer" || systemctl is-active --quiet "$timer"; then
        restore_timer=1
        systemctl disable --now "$timer"
    fi
    if systemctl is-active --quiet most-adblock-update.service; then
        systemctl stop most-adblock-update.service
    fi
    sed -i '\|^conf-file=/var/lib/most/adblock\.conf$|d' "$conf"
    dnsmasq --test --conf-file="$conf"
    systemctl restart dnsmasq
    systemctl is-active --quiet dnsmasq
    echo 'DNS для старых конфигов работает без списка рекламы'
else
    echo 'Стандартный список MOST в dnsmasq не найден'
fi
cp -a bot.py "$backup/staged"
cat "$backup/new.py" > "$backup/staged"
mv -f "$backup/staged" bot.py
systemctl restart most-bot
sleep 4
systemctl is-active --quiet most-bot
trap - ERR
echo 'MOST обновлён. Проверка с сервера:'
for host in www.facebook.com static.xx.fbcdn.net www.youtube.com; do
    curl -4 -sS -o /dev/null --max-time 10 -w "$host HTTP %{http_code} DNS %{time_namelookup}s TLS %{time_appconnect}s\n" "https://$host/" || true
done
