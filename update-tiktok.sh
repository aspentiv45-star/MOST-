#!/usr/bin/env bash
# MOST: preserve forwarded UDP (notably QUIC) on the NL server.
# No change to clients, peers, bot, advertised ports or UFW.
set -euo pipefail
umask 077
[[ $EUID == 0 ]] || { echo "Запустите через sudo"; exit 1; }
exec 9>/run/most-altport-update.lock
flock -n 9 || { echo "Уже идёт обновление."; exit 1; }

python3 -I - <<'PYTHON'
import json
import os
from pathlib import Path
import re
import shutil
import subprocess as sp
import tempfile

helper = Path("/usr/local/sbin/most-altport")
local = "-m addrtype --dst-type LOCAL "


def template(ports, target, single, fixed):
    alt = ports if single else "$ALT"
    command = "iptables " + ("-w 5 " if fixed else "") + "-t nat "
    spec = f" PREROUTING -p udp --dport {alt} " + (local if fixed else "") + f"-j REDIRECT --to-ports {target}"
    body = ['case "$1" in', '  up)   ' + command + '-I' + spec + ' ;;',
            '  down) while ' + command + '-D' + spec + ' 2>/dev/null; do :; done ;;', 'esac']
    if not single:
        body = [f"for ALT in {ports}; do", *["  " + line for line in body], "done"]
    return "\n".join(["#!/bin/bash", f"# MOST: UDP {ports} -> AmneziaWG ({target})", *body, ""])


def rule(op, port, target, fixed):
    args = ["iptables", "-w", "5", "-t", "nat", op, "PREROUTING", "-p", "udp", "--dport", port]
    if fixed:
        args += local.split()
    args += ["-j", "REDIRECT", "--to-ports", target]
    result = sp.run(args, capture_output=True, text=True)
    if result.returncode == 0:
        return True
    if op == "-C" and result.returncode == 1:
        return False
    raise RuntimeError(f"iptables {op} UDP/{port}: {result.stderr.strip()}")


def install():
    if not helper.is_file():
        print("most-altport не установлен. Правила не менялись.")
        return
    if helper.is_symlink() or helper.stat().st_uid != 0 or helper.stat().st_mode & 0o022:
        raise RuntimeError("Проверьте владельца и права most-altport.")
    original = helper.read_text()
    m = re.search(r"^# MOST: UDP ([0-9]+(?: [0-9]+)*) -> AmneziaWG \(([0-9]+)\)$", original, re.M)
    if not m:
        raise RuntimeError("Неизвестный формат most-altport. Правила не менялись.")
    ports, target = m.groups()
    alts = list(dict.fromkeys(ports.split()))
    single = len(alts) == 1 and "for ALT in " not in original
    new = template(ports, target, single, True)
    if original not in (new, template(ports, target, single, False)):
        raise RuntimeError("Нестандартные правила most-altport. Правила не менялись.")
    if sp.run(["systemctl", "is-active", "--quiet", "most-altport"]).returncode:
        print("most-altport выключен. Правила не менялись.")
        return
    if sp.check_output(["awg", "show", "awg0", "listen-port"], text=True).strip() != target:
        raise RuntimeError("Порт awg0 отличается от настройки most-altport. Правила не менялись.")
    sp.run(["iptables", "-w", "5", "-t", "nat", "-S", "PREROUTING"], stdout=sp.DEVNULL, check=True)
    old = [p for p in alts if rule("-C", p, target, False)]
    fixed = [p for p in alts if rule("-C", p, target, True)]
    if not set(alts) <= set(old + fixed):
        raise RuntimeError("Обнаружены отсутствующие правила. Не открываю новые порты.")
    print("UDP 443: " + ("найдено правило, затрагивающее транзитный трафик" if "443" in old else
                        "вход только на сервер" if "443" in fixed else "нет в most-altport"))
    if not old and original == new:
        print("Исправление уже установлено.")
        return
    backup = Path(tempfile.mkdtemp(prefix=".most-quic-", dir=helper.parent))
    saved = backup / "previous"
    shutil.copy2(helper, saved)
    print("Копия:", saved, flush=True)
    staged = backup / "new"
    shutil.copy2(helper, staged)
    staged.write_text(new)
    sp.run(["bash", "-n", str(staged)], check=True)
    if saved.read_text() != original or helper.read_text() != original:
        raise RuntimeError("Файл изменился в процессе проверки.")
    inserted, removed = [], []
    try:
        # Keep a working listener at every step. Never flush the NAT table.
        for p in alts:
            if p not in fixed:
                rule("-I", p, target, True)
                inserted.append(p)
            if not rule("-C", p, target, True):
                raise RuntimeError("Не удалось проверить локальное правило.")
        for p in old:
            while rule("-C", p, target, False):
                if len(removed) >= 128:
                    raise RuntimeError("Слишком много повторов правила.")
                rule("-D", p, target, False)
                removed.append(p)
        for p in alts:
            if not rule("-C", p, target, True) or rule("-C", p, target, False):
                raise RuntimeError("Ошибка проверки маршрута.")
        if helper.read_text() != original:
            raise RuntimeError("Файл most-altport изменён извне.")
        os.replace(staged, helper)
    except BaseException:
        print("Ошибка установки, восстанавливаю исходные правила.")
        for p in reversed(removed):
            rule("-I", p, target, False)
        for p in reversed(inserted):
            if rule("-C", p, target, False):
                rule("-D", p, target, True)
        raise
    print(f"Готово. UDP {ports} перенаправляется в awg0 только для адресов сервера.")


def report():
    # Report only the web app context. Video authors can have other regions.
    try:
        page = sp.check_output(["curl", "-q", "--noproxy", "*", "-4fsS", "--max-time", "10",
                                "--max-filesize", "3000000", "https://www.tiktok.com/explore"],
                               stderr=sp.DEVNULL).decode()
        match = re.search(r'<script\b[^>]*\bid="__UNIVERSAL_DATA_FOR_REHYDRATION__"[^>]*>(.*?)</script>', page, re.S)
        region = json.loads(match[1])["__DEFAULT_SCOPE__"]["webapp.app-context"]["region"]
        if not re.fullmatch("[A-Z]{2}", region):
            raise ValueError()
    except sp.CalledProcessError as e:
        region = f"не определён (curl {e.returncode})"
    except (OSError, sp.SubprocessError, KeyError, TypeError, ValueError, RecursionError):
        region = "не определён"
    print("TikTok Web · регион сервера (IPv4):", region)
    if region == "RU":
        print("TikTok Web определил сервер как российский. Проверьте геолокацию выходного IP.")
    env = Path("/etc/most/bot.env")
    if env.is_file() and re.search(r"(?m)^SMART_FULL=[\"']?0[\"']?\s*$", env.read_text()):
        print("В bot.env задан SMART_FULL=0. Основной использует выборочные маршруты.")


try:
    install()
except (RuntimeError, OSError, sp.SubprocessError) as e:
    raise SystemExit(str(e))
report()
PYTHON
