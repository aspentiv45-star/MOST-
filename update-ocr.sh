#!/usr/bin/env bash
# MOST, Ubuntu x86_64. Installs only the local receipt worker and top-up changes.
set -euo pipefail
umask 077
cd /opt/most
[[ -f bot.py && ! -L bot.py && -f split.py && -x venv/bin/python ]] || {
    echo 'Не найдена стандартная установка MOST.'; exit 1;
}
[[ "$(uname -m)" == x86_64 ]] || { echo 'Для этой сборки нужен x86_64. Бот не изменён.'; exit 1; }
for tool in systemd-run systemctl flock curl sha256sum; do command -v "$tool" >/dev/null; done
exec 9>.support-update.lock
flock -n 9 || { echo 'Другое обновление уже запущено.'; exit 1; }
root=/opt/most-ocr
dir=$(mktemp -d /opt/most/ocr-update.XXXXXXXX)
cp -p bot.py "$dir/previous.py"
echo "Резервная копия: $dir/previous.py"
base=https://raw.githubusercontent.com/aspentiv45-star/MOST-/5fa86d98a75af36400b29e6bd682ad8a043f0086/bot
fetch_checked() {
    curl -fsSL --retry 2 --max-time 90 "$base/$1" -o "$dir/$2"
    echo "$3  $dir/$2" | sha256sum -c -
}
fetch_checked bot.py release.py 701ac8de3c8b87c29b680a6d49d96ccf186d566ba5373bc0554bbc2abfeb591e
fetch_checked receipt_ocr.py receipt_ocr.py 44b545d5d6b4e07f13a71fd2dc11034fbf5826ed8ff423b7d1a5b6e8d28b4b0c
fetch_checked test_receipts.py test_receipts.py 2ca2a6678d3d624e36851b4ce6035196035c811ccbfbdd0fa7383f4622fbef67
venv/bin/python -I - "$dir/previous.py" "$dir/release.py" "$dir/bot.py" <<'PYTHON'
from pathlib import Path
import sys
import hashlib

original, source, target = map(Path, sys.argv[1:])
raw = original.read_bytes()
s = raw.decode("utf-8").replace("\r\n", "\n")
release = source.read_text(encoding="utf-8")
start = '# ---------- локальная проверка пополнений ----------'
end = '# ---------- конец проверки пополнений ----------'
section = release[release.index(start):release.index(end)+len(end)] + "\n\n\n"


def change(old, new):
    global s
    if s.count(old) != 1:
        sys.exit(f"Не распознан участок {old[:45]}. Бот не изменён.")
    s = s.replace(old, new, 1)


if start in s:
    if section not in s:
        sys.exit("Установлена другая версия проверки чеков. Изменения не внесены.")
    target.write_bytes(raw)
    sys.exit(0)

i = s.index('async def submit_payment(')
j = s.index('def config_card(', i)
if hashlib.sha256(s[i:j].encode()).hexdigest() != 'dff5bc7d9bb93daff89a75442ba6cb9ec37117bc5c4a5bc8a82ecade0d22caf0':
    sys.exit("Неизвестная версия приёма платежей. Файлы не изменены.")
s = s[:i]+section+s[j:]
change('''                    r["status"] = "used"
                    req = r
                    save_state(state)
''','''                    req = r
''')
change('tuple(req["then"]) if req.get("then") else None)', 'tuple(req["then"]) if req.get("then") else None, request_id=rid)')
change('''            r["at"] = time.time()
            save_state(state)''','''            r["at"] = time.time()
            details = pay_text() if verdict == "ok" else ""
            if details and receipt_ocr:
                r["requisites_sha"] = receipt_ocr.digest(details.encode())
            save_state(state)''')
change('''на {r['amount']} ₽:\\n\\n{pay_text()}''','''на {r['amount']} ₽:\\n\\n{details}''')
change('                         "Реквизиты действуют 24 часа.")',
       '                         "Реквизиты действуют 24 часа." + (" Для быстрой проверки на чеке должны быть видны сумма, "\n'
       '                         "статус, дата, время, телефон получателя и номер операции СБП." if ocr_installed() else ""))')
change('''        if p.get("photo"):
            await message.reply_photo(p["photo"], caption=caption, reply_markup=payment_buttons(pid))''',
       '''        if p.get("target") == TOPUP:
            caption += f"\\nСумма — {p['price']} ₽\\n" + p.get("ocr_note", "")
        if p.get("document"):
            await message.reply_document(p["document"], caption=caption, reply_markup=payment_buttons(pid))
        elif p.get("photo"):
            await message.reply_photo(p["photo"], caption=caption, reply_markup=payment_buttons(pid))''')
i = s.index('    async with lock:\n        state = load_state()\n        payment = state["payments"].get(arg)')
j = s.index('    elif action == "ok":', i)
if hashlib.sha256(s[i:j].encode()).hexdigest() != '20cad1d4ca99fa60a0e6a06923380307df3565561d719a0c2256ab341a0ad3a3':
    sys.exit("Неизвестная версия подтверждения платежей. Файлы не изменены.")
s = s[:i]+'''    if action not in ("ok", "no"):
        await query.answer()
        return
    async with lock:
        with state_db() as db:
            state = load_state_from_db(db)
            payment = state["payments"].get(arg)
            error = None
            if not payment or payment["status"] != "pending":
                error = "Эта оплата уже разобрана."
            elif action == "ok" and payment.get("target") == TOPUP:
                prior = receipt_ocr.duplicate(state["payments"], arg, approved_only=True) if receipt_ocr else None
                if prior:
                    error = f"Повтор уже зачисленной заявки №{prior}. Сверьте выписку."
                else:
                    amount_after = credit_receipt(state, payment, query.from_user.id)
            else:
                payment.update(status="approved" if action == "ok" else "rejected", by=query.from_user.id)
            if not error:
                save_state_in_db(db, state)
    if error:
        await query.answer(error, show_alert=True)
        return
    await query.answer()
    uid = int(payment["user"])
    if action == "ok" and payment.get("target") == TOPUP:
        result = await notify_receipt(payment, amount_after)
'''+s[j:]
change('''    if query.message.photo:
        await query.edit_message_caption(f"{query.message.caption}\\n\\n{result}")''','''    if query.message.photo or query.message.document:
        await query.edit_message_caption(f"{query.message.caption[:740]}\\n\\n{result[:160]}")''')
change('    app.add_handler(CommandHandler("pending", admin_pending))',
       '    app.add_handler(CommandHandler("ocr", admin_ocr))\n    app.add_handler(CommandHandler("pending", admin_pending))')
compile(s, "bot.py", "exec")
if b"\r\n" in raw:
    s = s.replace("\n","\r\n")
target.write_bytes(s.encode("utf-8"))
PYTHON
cp split.py "$dir/"
STATE_DB="$dir/test.sqlite3" STATE_FILE="$dir/test.json" venv/bin/python "$dir/test_receipts.py"
if [[ -f receipt_ocr.py ]] && ! cmp -s receipt_ocr.py "$dir/receipt_ocr.py"; then
    echo 'Найдена другая версия receipt_ocr.py. Установка остановлена.'; exit 1
fi
if [[ -f "$root/ready" ]] && cmp -s "$root/worker.py" "$dir/receipt_ocr.py" && cmp -s "$dir/bot.py" bot.py && cmp -s receipt_ocr.py "$dir/receipt_ocr.py"; then
    echo 'EasyOCR уже установлен. /ocr в админ-боте покажет статус.'; exit 0
fi
[[ ! -L "$root" && ( ! -e "$root" || -f "$root/.most-ocr" ) ]] || {
    echo 'Каталог /opt/most-ocr занят. Бот не изменён.'; exit 1;
}
if [[ -f "$root/ready" ]] && ! cmp -s "$root/worker.py" "$dir/receipt_ocr.py"; then
    echo 'Найдена другая версия OCR. Бот не изменён.'; exit 1
fi
mem=$(awk '/^MemAvailable:/ {print $2}' /proc/meminfo)
disk=$(df -Pk /opt | awk 'END {print $4}')
echo "Доступно памяти $((mem / 1024)) МиБ, диска $((disk / 1024)) МиБ."
if (( mem < 1370000 )); then
    echo 'Мало доступной памяти для безопасного запуска EasyOCR. Бот не изменён.'; exit 1
fi
if [[ ! -x "$root/venv/bin/python" ]] && (( disk < 3145728 )); then
    echo 'Нужно 3 ГиБ свободного места для установки. Бот не изменён.'; exit 1
fi
(
    umask 022
    install -d -m 755 "$root" "$root/models"
    touch "$root/.most-ocr"
    if [[ ! -x "$root/venv/bin/python" ]]; then
        venv/bin/python -m venv "$root/venv"
    fi
    echo 'Загружаю EasyOCR и CPU-версию PyTorch. Это может занять несколько минут.'
    "$root/venv/bin/python" -m pip install -q --no-cache-dir --only-binary=:all: --timeout 120 \
        --index-url https://download.pytorch.org/whl/cpu --extra-index-url https://pypi.org/simple \
        'torch==2.8.0+cpu' 'torchvision==0.23.0+cpu'
    "$root/venv/bin/python" -m pip install -q --no-cache-dir --only-binary=:all: --timeout 120 'easyocr==1.7.2'
    "$root/venv/bin/python" -m pip check
    model() {
        local file="$root/models/$2.pth"
        if [[ ! -f "$file" ]] || ! echo "$3  $file" | sha256sum --status -c -; then
            curl -fsSL --retry 2 --max-time 300 "https://github.com/JaidedAI/EasyOCR/releases/download/$1/$2.zip" -o "$dir/$2.zip"
            echo "$4  $dir/$2.zip" | sha256sum -c -
            venv/bin/python -I - "$dir/$2.zip" "$file" "$2.pth" <<'PY'
import sys, zipfile, shutil
with zipfile.ZipFile(sys.argv[1]) as z, z.open(sys.argv[3]) as inp, open(sys.argv[2], "wb") as out:
    shutil.copyfileobj(inp, out)
PY
            echo "$3  $file" | sha256sum -c -
            chmod 644 "$file"
            unlink "$dir/$2.zip"
        fi
    }
    model pre-v1.1.6 craft_mlt_25k 4a5efbfb48b4081100544e75e1e2b57f8de3d84f213004b14b85fd4b3748db17 8dc6a1c703a89ed56308ef742d26ebd45c656248cbbbda6e7fe60e569f873e65
    model v1.6.1 cyrillic_g2 48d0f3b58f28aa64651ab1032cc2d498c4de25135829668e87c14e7a07529f29 34060353accfadd4e429f28d392f88cf70c2fc9d2633710a3b00c21412dc627b
    install -m 644 "$dir/receipt_ocr.py" "$root/worker.py"
)
echo 'Проверяю запуск распознавания в изолированном процессе...'
venv/bin/python -I - "$dir" <<'PY'
import io, json, subprocess, sys
from PIL import Image, ImageDraw
sys.path.insert(0,sys.argv[1])
import receipt_ocr
image = Image.new("RGB",(640,360),"white")
ImageDraw.Draw(image).text((40,60),"TEST 12345",fill="black")
buf = io.BytesIO()
image.save(buf, format="PNG")
data = subprocess.check_output(receipt_ocr.command(), input=buf.getvalue(), timeout=120)
if not isinstance(json.loads(data), list):
    sys.exit("Не удалось запустить EasyOCR. Бот не изменён.")
PY
cmp -s "$dir/previous.py" bot.py || { echo 'Пока шла установка, файл бота изменился. Замена отменена.'; exit 1; }
cp -p "$dir/previous.py" "$dir/staged"
cat "$dir/bot.py" > "$dir/staged"
install -m 644 "$dir/receipt_ocr.py" "$dir/module"
mv -f "$dir/module" receipt_ocr.py
touch "$root/ready"
mv -f "$dir/staged" bot.py
if systemctl restart most-bot && sleep 5 && systemctl is-active --quiet most-bot; then
    echo 'Готово. В админ-боте проверьте /ocr. Лимит 500 ₽ на клиента за 24 ч. Отключение автозачисления — /ocr off.'
else
    echo 'Бот не запустился. Возвращаю предыдущую версию.'
    cmp -s bot.py "$dir/bot.py" || { echo 'Файл изменён извне. Проверьте его вручную.'; exit 1; }
    cp -p "$dir/previous.py" "$dir/restore"
    mv -f "$dir/restore" bot.py
    systemctl restart most-bot
    exit 1
fi
