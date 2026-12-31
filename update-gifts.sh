#!/usr/bin/env bash
# Apply only the gift and birthday changes to the installed MOST bot.
set -euo pipefail
umask 077
cd /opt/most
test -f bot.py && test ! -L bot.py && test -f split.py && test -x venv/bin/python || {
    echo 'Не найдена стандартная установка MOST в /opt/most'
    exit 1
}
exec 9>.support-update.lock
flock -n 9 || { echo 'Обновление уже выполняется.'; exit 1; }
dir=$(mktemp -d /opt/most/gift-update.XXXXXXXX)
cp -p bot.py "$dir/previous.py"
echo "Резервная копия: $dir/previous.py"
base=https://raw.githubusercontent.com/aspentiv45-star/MOST-/22e98c1232b593ef464352b286ac051aaf628742/bot
fetch_checked() {
    curl -fsSL --retry 2 --max-time 45 "$base/$1" -o "$dir/$2"
    echo "$3  $dir/$2" | sha256sum -c -
}
fetch_checked bot.py release.py 8940a6c1d37de920ecd626c1c93a6088be7aee9826467f91b476fb9b7b85f83d
fetch_checked test_gifts.py test_gifts.py c8a70dd43b09ff78539970db84ddd7627460256e3baf4a44871d8bd996558502
venv/bin/python -I - "$dir/previous.py" "$dir/release.py" "$dir/bot.py" <<'PYTHON'
from pathlib import Path
import sys
import hashlib

original, source, target = map(Path, sys.argv[1:])
raw = original.read_bytes()
s = raw.decode("utf-8").replace("\r\n", "\n")
section = source.read_text(encoding="utf-8")
start = "# ---------- подарки клиентам ----------"
end = "# ---------- конец раздела подарков ----------"
section = section[section.index(start):section.index(end)+len(end)] + "\n\n\n"


def change(old, new):
    global s
    if s.count(old) != 1:
        sys.exit(f"Раздел не найден или неоднозначен ({old[:42]}). Бот не изменён. SHA256 {hashlib.sha256(raw).hexdigest()}")
    s = s.replace(old, new, 1)


if start in s:
    if section in s and "ABTN_BIRTHDAYS =" in s:
        target.write_bytes(raw)
        sys.exit(0)
    if s.count(start) != 1 or s.count(end) != 1:
        sys.exit("Не удалось определить раздел подарков. Бот не изменён.")
    previous = s[s.index(start):s.index(end)+len(end)]
    if hashlib.sha256(previous.encode()).hexdigest() not in (
            "3765cc113cc503dfdb1d66491af7178c7162d6c08146789402c2dac55e4ff64f",
            "1652b01d3ae4ef1df6a75f88f3b8b0e3793a13d8be3cd46bc8dd008315568c3c"):
        sys.exit("Есть неизвестные изменения в разделе подарков. Бот не изменён.")
    change(previous, section.rstrip())
else:
    change('ABTN_GIVE = "💰 Выдать деньги"', 'ABTN_GIFTS = "🎁 Подарки"\nABTN_GIVE = "💰 Выдать деньги"')
    change('[ABTN_SERVERS, ABTN_WARN],', '[ABTN_SERVERS, ABTN_WARN], [ABTN_GIFTS],')
    change('    return wrapper\n\n\n', '    return wrapper\n\n\n' + section)
    change('    return InlineKeyboardMarkup(rows + [[copy], back])',
           '''    if gift_client(state, str(uid)):
        rows.append([InlineKeyboardButton("🎁 Подарить", callback_data=f"giftto:{uid}")])
    return InlineKeyboardMarkup(rows + [[copy], back])''')
    change('        f"{ABTN_GIVE} — начислить', '''        f"{ABTN_GIFTS} — поздравление с днями Pro и VPN одному клиенту или всем (/gifts)\\n"
        f"{ABTN_GIVE} — начислить''')
    change('    return (pro_active(state, uid) and u.get("pro_used", 0) < MAX_PEERS',
           '    return (pro_active(state, uid) and not u.get("pro_gift_only") and u.get("pro_used", 0) < MAX_PEERS')
    change('f"🎁 По {PRO_BONUS} дней каждому конфигу,', 'f"🎁 При покупке Pro по {PRO_BONUS} дней каждому конфигу,')
    change('    if active:\n        lines.append(f"Подарков выдано:',
           '''    if active and u.get("pro_gift_only"):
        lines.append("Сейчас действует подарочный Pro. Бонус за покупку Pro в него не входит.")
    elif active:
        lines.append(f"Подарков выдано:''')
    change('u.update(pro_until=now + PRO_DAYS * DAY, pro_used=len(mine), pro_notified=False)',
           'u.update(pro_until=now + PRO_DAYS * DAY, pro_used=len(mine), pro_notified=False, pro_gift_only=False)')
    change('NO_CLOSE = (', 'NO_CLOSE = ("gift", "giftretry", "claimgift", ')
    change('    if action not in ("gwj",', '''    if action == "claimgift":
        await gift_claim_button(query, arg)
        return
    if action not in ("gwj",''')
    admin = 'async def on_admin_button(update: Update, ctx: ContextTypes.DEFAULT_TYPE):'
    i = s.index(admin)
    j = s.index('    if action == "close":', i)
    s = s[:j] + '''    if action in ("gift", "giftto", "giftretry"):
        if ctx.user_data.get("await") == "reviews":
            ctx.user_data.pop("await", None)
            ctx.user_data.pop("review_image", None)
        await gift_admin_button(query, ctx, action, arg)
        return
    gift_leave(ctx)
''' + s[j:]
    header = 'async def admin_text(update: Update, ctx: ContextTypes.DEFAULT_TYPE):\n'
    change(header, header + '''    if ctx.user_data.get("await") == "gift" and ctx.user_data.get("gift"):
        value = update.message.text.strip()
        if value.lower() == "отмена":
            gift_leave(ctx)
            await update.message.reply_text("Подарок отменён.", reply_markup=ADMIN_KEYBOARD)
            return
        screen = gift_input(ctx, ctx.user_data["gift"], value)
        if screen:
            await update.message.reply_text(screen[0], reply_markup=screen[1])
        else:
            await update.message.reply_text("Выберите действие на кнопках выше или напишите «отмена».")
        return
''')
    change('ABTN_USERS, ABTN_GIVE, ABTN_STATS,', 'ABTN_USERS, ABTN_GIVE, ABTN_GIFTS, ABTN_STATS,')
    change('    admin_menu = filters.User(user_id=ADMINS, allow_empty=True) & menu',
           '''    admin_menu = filters.User(user_id=ADMINS, allow_empty=True) & menu
    app.add_handler(MessageHandler(admin_menu | filters.COMMAND, gift_reset), group=-2)
    app.add_handler(CommandHandler("gifts", admin_gifts))
    app.add_handler(MessageHandler(filters.Text(variants(ABTN_GIFTS)), admin_gifts))''')

change('BTN_CABINET = "👤 Личный кабинет"', 'BTN_BIRTHDAY = "🎂 День рождения"\nBTN_CABINET = "👤 Личный кабинет"')
change('                                        [BTN_HOME]], resize_keyboard=True)',
       '                                        [BTN_BIRTHDAY], [BTN_HOME]], resize_keyboard=True)')
change('else f"Чтобы подключиться, нажмите «{BTN_BUY}»."),',
       'else f"Чтобы подключиться, нажмите «{BTN_BUY}».")\n        + birthday_hint(state, update.effective_user.id),')
change('f"Доступ открыт! Нажмите «{BTN_BUY}»." if verdict == "yes"',
       'f"Доступ открыт! Нажмите «{BTN_BUY}»." + birthday_hint(state, uid) if verdict == "yes"')
change('    await update.message.reply_text("\\n".join(lines), reply_markup=CABINET_KEYBOARD)',
       '''    if update.effective_chat.id == uid and state["users"].get(str(uid), {}).get("birthday"):
        lines.append(f"🎂 День рождения · {state['users'][str(uid)]['birthday']}")
    await update.message.reply_text("\\n".join(lines), reply_markup=CABINET_KEYBOARD)''')
change('    if action == "claimgift":', '''    if action == "bday":
        await birthday_button(query, ctx, arg)
        return
    if ctx is not None:
        birthday_leave(ctx)
    if action == "claimgift":''')
change('    waiting = ctx.user_data.get("await") or ""\n',
       '''    waiting = ctx.user_data.get("await") or ""
    if waiting == "birthday":
        await birthday_answer(update, ctx)
        return
''')
hdr = 'async def on_screenshot(update: Update, ctx: ContextTypes.DEFAULT_TYPE):\n'
change(hdr, hdr + '''    if ctx.user_data.get("await") == "birthday":
        await update.message.reply_text("Пришлите день и месяц текстом, например 09.05, или напишите «отмена».")
        return
''')
hdr = 'async def user_menu_begin(update: Update, ctx: ContextTypes.DEFAULT_TYPE):\n'
change(hdr, hdr + '    birthday_leave(ctx)\n')
change('BTN_CABINET, BTN_PRO, BTN_HOME))', 'BTN_CABINET, BTN_PRO, BTN_BIRTHDAY, BTN_HOME))')
change('filters.Command(["start", "help", "news", "buy",', 'filters.Command(["start", "help", "news", "birthday", "buy",')
change('    app.add_handler(CommandHandler("support", support_start))',
       '''    app.add_handler(CommandHandler("birthday", birthday_cmd))
    app.add_handler(MessageHandler(filters.Text(variants(BTN_BIRTHDAY)), birthday_cmd))
    app.add_handler(CommandHandler("support", support_start))''')
change('                BotCommand("support",', '                BotCommand("birthday", "День рождения"), BotCommand("support",')
change('ABTN_GIFTS = "🎁 Подарки"', 'ABTN_BIRTHDAYS = "🎂 Дни рождения"\nABTN_GIFTS = "🎁 Подарки"')
change('[ABTN_SERVERS, ABTN_WARN], [ABTN_GIFTS],', '[ABTN_SERVERS, ABTN_WARN], [ABTN_GIFTS, ABTN_BIRTHDAYS],')
change('        f"{ABTN_GIFTS} — поздравление', '''        f"{ABTN_BIRTHDAYS} — именинники и запрос дат у клиентов (/birthdays)\\n"
        f"{ABTN_GIFTS} — поздравление''')
change('    if action in ("gift", "giftto", "giftretry"):', '''    if action == "bdask":
        await birthday_broadcast(query, ctx, arg)
        return
    if action in ("gift", "giftto", "giftretry"):''')
change('NO_CLOSE = ("gift",', 'NO_CLOSE = ("bday", "bdask", "gift",')
change('ABTN_GIVE, ABTN_GIFTS, ABTN_STATS,', 'ABTN_GIVE, ABTN_GIFTS, ABTN_BIRTHDAYS, ABTN_STATS,')
change('    app.add_handler(CommandHandler("gifts", admin_gifts))', '''    app.add_handler(CommandHandler("birthdays", admin_birthdays))
    app.add_handler(MessageHandler(filters.Text(variants(ABTN_BIRTHDAYS)), admin_birthdays))
    app.add_handler(CommandHandler("gifts", admin_gifts))''')
change('            await report_error("Ошибка проверки сроков", e)\n        await asyncio.sleep(600)',
       '''            await report_error("Ошибка проверки сроков", e)
        try:
            await birthday_reminders()
        except Exception:
            log.exception("Ошибка проверки дней рождения")
        await asyncio.sleep(600)''')
compile(s, "bot.py", "exec")
if b"\r\n" in raw:
    s = s.replace("\n", "\r\n")
target.write_bytes(s.encode("utf-8"))
PYTHON

cp split.py "$dir/"
STATE_DB="$dir/test.sqlite3" STATE_FILE="$dir/test.json" venv/bin/python "$dir/test_gifts.py"
cmp -s "$dir/previous.py" bot.py || { echo 'Файл изменился во время проверки. Установка отменена.'; exit 1; }
if cmp -s "$dir/bot.py" bot.py; then
    echo 'Подарки и дни рождения уже установлены. Откройте /birthdays в админ-боте.'
    exit 0
fi
cp -p "$dir/previous.py" "$dir/staged"
cat "$dir/bot.py" > "$dir/staged"
mv -f "$dir/staged" bot.py
if systemctl restart most-bot && sleep 5 && systemctl is-active --quiet most-bot; then
    echo 'Готово. В админ-боте откройте /birthdays для запроса дат или /gifts для подарков.'
else
    echo 'Бот не запустился. Возвращаю предыдущую версию.'
    cmp -s bot.py "$dir/bot.py" || { echo 'Файл изменён извне. Проверьте его вручную.'; exit 1; }
    cp -p "$dir/previous.py" "$dir/restore"
    mv -f "$dir/restore" bot.py
    systemctl restart most-bot
    exit 1
fi
