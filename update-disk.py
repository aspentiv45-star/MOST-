#!/usr/bin/python3
"""AspentivVPN disk care. Install with sudo python3 -I update-disk.py on Ubuntu."""
import http.client
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.parse

NAME = "most-disk-care"
PROGRAM = Path("/usr/local/sbin") / (NAME + ".py")
ENV = Path("/etc/most/bot.env")
STATE = Path("/var/lib") / NAME
RUN = Path("/run") / NAME
UNITS = Path("/etc/systemd/system")
JOURNAL = Path("/etc/systemd/journald.conf.d/90-most-disk-care.conf")
MIB = 1024**2
DAY = 86400
TASKS = {
    "journal": ["/usr/bin/journalctl", "--rotate", "--vacuum-size=200M"],
    "apt": ["/usr/bin/apt-get", "clean"],
    "temp": ["/usr/bin/systemd-tmpfiles", "--clean", "--prefix=/tmp", "--prefix=/var/tmp"],
}

SERVICE = """[Unit]
Description=AspentivVPN disk cleanup and low space alerts
After=local-fs.target network.target

[Service]
Type=oneshot
ExecStart=/usr/bin/python3 -I /usr/local/sbin/most-disk-care.py --run
StateDirectory=most-disk-care
StateDirectoryMode=0700
RuntimeDirectory=most-disk-care
RuntimeDirectoryMode=0700
RuntimeDirectoryPreserve=yes
UMask=0077
Nice=15
TimeoutStartSec=8min
LimitCORE=0
NoNewPrivileges=yes
ProtectHome=yes
InaccessiblePaths=-/opt/most -/var/lib/most -/etc/amnezia -/etc/wireguard
"""
TIMER = """[Unit]
Description=Check root disk every 15 minutes for AspentivVPN

[Timer]
OnCalendar=*-*-* *:00,15,30,45:00
AccuracySec=30s
Persistent=true

[Install]
WantedBy=timers.target
"""
CAP = """[Journal]
SystemMaxUse=200M
SystemMaxFileSize=25M
RuntimeMaxUse=200M
RuntimeMaxFileSize=25M
"""


def admins():
    # Read only the two fields written by MOST install.sh. Never source bot.env.
    attrs = {}
    for line in ENV.read_text().splitlines():
        key, sep, value = line.partition("=")
        if sep and key.strip() in {"ADMIN_BOT_TOKEN", "ADMIN_IDS"}:
            attrs[key.strip()] = value.strip().strip("\"'")
    token = attrs.get("ADMIN_BOT_TOKEN", "")
    ids = {x.strip() for x in attrs.get("ADMIN_IDS", "").split(",") if x.strip()}
    if not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", token) or not ids or not all(
            re.fullmatch(r"[1-9][0-9]{0,19}", uid) for uid in ids):
        raise ValueError("Invalid admin settings")
    return token, sorted(ids)


def send(token, uid, free):
    message = (f"⚠️ AspentivVPN · На диске / осталось {free // MIB} МиБ. "
               "Свободно меньше 1 ГиБ. Проверьте место на сервере.")
    conn = http.client.HTTPSConnection("api.telegram.org", timeout=10)
    try:
        conn.request("POST", f"/bot{token}/sendMessage",
                     urllib.parse.urlencode({"chat_id": uid, "text": message}),
                     {"Content-Type": "application/x-www-form-urlencoded"})
        response = conn.getresponse()
        return response.status == 200 and json.loads(response.read(65536)).get("ok") is True
    finally:
        conn.close()


def due(stamp, now, period):
    try:
        elapsed = now - stamp.stat().st_mtime
    except FileNotFoundError:
        return True
    return elapsed < -300 or elapsed >= period


def warn(free, now):
    if free >= 1024 * MIB:
        for mark in RUN.glob("alert-*"):
            mark.unlink(missing_ok=True)
        return True
    token, ids = admins()
    ok = True
    for uid in ids:
        mark = RUN / ("alert-" + uid)
        if not due(mark, now, DAY):
            continue
        try:
            if send(token, uid, free):
                mark.touch()
                continue
        except Exception:
            # URLs and Telegram error responses may contain secrets.
            pass
        print("Не удалось доставить предупреждение. Повтор при следующей проверке.")
        ok = False
    return ok


def maintain():
    now = time.time()
    ok = True
    for name, command in TASKS.items():
        stamp = STATE / name
        if not due(stamp, now, 2 * DAY):
            continue
        try:
            subprocess.run(command, timeout=100, check=True)
            stamp.touch()
            print(f"Очистка {name} завершена.")
        except (OSError, subprocess.SubprocessError):
            print(f"Сбой очистки {name}. Повтор при следующей проверке.")
            ok = False
    free = shutil.disk_usage("/").free
    try:
        return warn(free, now) and ok
    except (OSError, ValueError):
        print("Проверьте настройки админ-бота и доступность служебных каталогов.")
        return False


def ctl(*args):
    subprocess.run(["systemctl", *args], check=True)


def install():
    if os.geteuid() != 0:
        sys.exit("Запустите установку через sudo.")
    if not Path("/run/systemd/system").is_dir():
        sys.exit("Нужна Ubuntu с работающим systemd.")
    for tool in ["systemctl", "systemd-analyze", "/usr/bin/python3", *(c[0] for c in TASKS.values())]:
        if not shutil.which(tool):
            sys.exit(f"Нет команды {tool}. Изменения не внесены.")
    try:
        admins()
    except (OSError, ValueError):
        sys.exit("Проверьте ADMIN_IDS и ADMIN_BOT_TOKEN в /etc/most/bot.env. Изменения не внесены.")
    service = UNITS / (NAME + ".service")
    timer = UNITS / (NAME + ".timer")
    files = {PROGRAM: Path(__file__).read_bytes(), JOURNAL: CAP.encode(),
             service: SERVICE.encode(), timer: TIMER.encode()}
    for path, data in files.items():
        if path.is_symlink() or (path.exists() and path.read_bytes() != data):
            sys.exit(f"Уже есть другой файл {path}. Установка отменена.")
    for path in (STATE, RUN):
        if path.is_symlink() or (path.exists() and (not path.is_dir() or path.stat().st_uid != 0
                                                  or path.stat().st_mode & 0o022)):
            sys.exit(f"Неподходящий каталог {path}. Установка отменена.")
    with tempfile.TemporaryDirectory() as tmp:
        staged = []
        for path in (service, timer):
            target = Path(tmp) / path.name
            target.write_bytes(files[path])
            staged.append(target)
        subprocess.run(["systemd-analyze", "verify", *staged], check=True)
    for path, data in files.items():
        if path.exists():
            continue
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o755)
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as out:
            out.write(data)
            os.fchmod(out.fileno(), 0o755 if path == PROGRAM else 0o644)
        os.replace(out.name, path)
    ctl("daemon-reload")
    ctl("restart", "systemd-journald.service")
    ctl("enable", "--now", timer.name)
    ctl("start", service.name)
    ctl("is-active", "--quiet", timer.name)
    print("Готово. Очистка каждые 48 ч, проверка каждые 15 мин, порог 1 ГиБ.")
    print(f"Свободно на / после проверки: {shutil.disk_usage('/').free // MIB} МиБ.")


if __name__ == "__main__":
    if sys.argv[1:] == ["--run"]:
        sys.exit(0 if maintain() else 1)
    if len(sys.argv) != 1:
        sys.exit("Установщик запускается без аргументов.")
    try:
        install()
    except (OSError, subprocess.CalledProcessError) as error:
        print(f"Сбой установки ({type(error).__name__}). Проверьте systemctl status most-disk-care.service")
        sys.exit(1)
