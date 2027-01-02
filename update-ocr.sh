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
base=https://raw.githubusercontent.com/aspentiv45-star/MOST-/dafa087226923e1858d8576a10e96caeaf046cc0/bot
fetch_checked() {
    curl -fsSL --retry 2 --max-time 90 "$base/$1" -o "$dir/$2"
    echo "$3  $dir/$2" | sha256sum -c -
}
fetch_checked bot.py release.py 382c6eeb2b02a968a9ec670dae06e7cc7be78ea7da931e054d6115a5fe964421
fetch_checked receipt_ocr.py receipt_ocr.py e70a6b5592638f30aa53a6e3a87ddca60a23f8aa2e753da2e2d35cb70e0345e3
fetch_checked test_receipts.py test_receipts.py a3867e50f4d800b31482689afb175f1ea391e57ae682eb4e951a70a3e7b070ae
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
       '                         "Реквизиты действуют 24 часа." + (" На скриншоте должна быть хорошо видна сумма перевода в рублях." if ocr_installed() else ""))')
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
    echo 'OCR суммы уже установлен. /ocr в админ-боте покажет статус.'; exit 0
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
if (( mem < 524288 || disk < 262144 )); then
    echo 'Нужно 512 МиБ доступной памяти и 256 МиБ на диске. Бот не изменён.'; exit 1
fi
venv/bin/python -I -c 'import sys; sys.exit(0 if sys.version_info[:2] == (3,12) else 1)' || {
    echo 'Эта сборка для Python 3.12, Ubuntu 24.04 x86_64. Бот не изменён.'; exit 1;
}
(
    umask 022
    install -d -m 755 "$root" "$root/amount-models"
    touch "$root/.most-ocr"
    envdir="$root/amount-venv"
    if [[ ! -x "$envdir/bin/python" ]]; then
        venv/bin/python -I -m venv "$envdir"
    fi
    echo 'Ставлю локальный OCR для суммы. PyTorch не нужен.'
    "$envdir/bin/python" -I -m pip --disable-pip-version-check install -q --no-cache-dir --only-binary=:all: --timeout 90 --require-hashes -r /dev/stdin <<'REQ'
tesserocr==2.13.0 --hash=sha256:a3e260356d153c080b1af169ea5858a3abfe71c86765b0aea32251295183dceb
pillow==12.2.0 --hash=sha256:62f5409336adb0663b7caa0da5c7d9e7bdbaae9ce761d34669420c2a801b2780
REQ
    "$envdir/bin/python" -I -m pip check
    model() {
        local file="$root/amount-models/$1.traineddata"
        if [[ ! -f "$file" ]] || ! echo "$2  $file" | sha256sum --status -c -; then
            curl -fsSL --retry 2 --max-time 120 "https://raw.githubusercontent.com/tesseract-ocr/tessdata_fast/88169441a5a6de8aa40939d709b3db1ab4270774/$1.traineddata" -o "$dir/$1.traineddata"
            echo "$2  $dir/$1.traineddata" | sha256sum -c -
            install -m 644 "$dir/$1.traineddata" "$file"
        fi
    }
    model eng 7d4322bd2a7749724879683fc3912cb542f19906c83bcc1a52132556427170b2
    model rus e16e5e036cce1d9ec2b00063cf8b54472625b9e14d893a169e2b0dedeb4df225
    install -m 644 "$dir/receipt_ocr.py" "$root/worker.py"
)
echo 'Проверяю распознавание 150 ₽ рядом с рекламой 500 ₽...'
"$root/amount-venv/bin/python" -I - "$dir" <<'PY'
import io, json, subprocess, sys
from PIL import Image, ImageDraw, ImageFont
sys.path.insert(0,sys.argv[1])
import receipt_ocr
image = Image.new("RGB",(520,260),"#1c1c1e")
d = ImageDraw.Draw(image)
d.text((50,40),"- 150 P",font=ImageFont.load_default(size=60),fill="white")
d.text((50,170),"BONUS 500 P",font=ImageFont.load_default(size=25),fill="white")
buf = io.BytesIO()
image.save(buf, format="PNG")
cmd = receipt_ocr.command()
cmd.remove("--quiet")
try:
    proc = subprocess.run(cmd, input=buf.getvalue(), capture_output=True, timeout=55, cwd="/")
except subprocess.TimeoutExpired:
    sys.exit("OCR: превышено время проверки. Бот не изменён.")
try:
    valid = not proc.returncode and receipt_ocr.inspect(json.loads(proc.stdout), 150)["match"]
except (ValueError, KeyError, TypeError):
    valid = False
if not valid:
    # Only the synthetic test is logged. Production recognition discards stderr.
    print(proc.stderr.decode(errors="replace")[-1400:], file=sys.stderr)
    sys.exit(f"OCR: тест не пройден (код {proc.returncode}). Бот не изменён.")
print("OCR OK · тестовая сумма 150 ₽")
PY
cmp -s "$dir/previous.py" bot.py || { echo 'Пока шла установка, файл бота изменился. Замена отменена.'; exit 1; }
cp -p "$dir/previous.py" "$dir/staged"
cat "$dir/bot.py" > "$dir/staged"
install -m 644 "$dir/receipt_ocr.py" "$dir/module"
mv -f "$dir/module" receipt_ocr.py
touch "$root/ready"
mv -f "$dir/staged" bot.py
if systemctl restart most-bot && sleep 5 && systemctl is-active --quiet most-bot; then
    echo 'Готово. В админ-боте проверьте /ocr. Проверяется только сумма, банк платёж не подтверждает. Лимит 500 ₽ на клиента за 24 ч. Отключение автозачисления — /ocr off.'
else
    echo 'Бот не запустился. Возвращаю предыдущую версию.'
    cmp -s bot.py "$dir/bot.py" || { echo 'Файл изменён извне. Проверьте его вручную.'; exit 1; }
    cp -p "$dir/previous.py" "$dir/restore"
    mv -f "$dir/restore" bot.py
    systemctl restart most-bot
    exit 1
fi
