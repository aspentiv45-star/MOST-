#!/usr/bin/env python3
"""MOST — два Telegram-бота для продажи доступа к AmneziaWG.

Каждый конфиг — отдельная подписка: купить новый или продлить имеющийся
можно только оплатой, которую одобряет администратор.

Клиентский бот: покупка и продление конфигов по скриншоту оплаты.
Админ-бот: одобрение оплат, клиенты, выдача конфигов, статистика.

Оба бота работают в одном процессе на сервере с AmneziaWG (awg0).
В /etc/amnezia/amneziawg/awg0.conf попадают только оплаченные конфиги,
изменения применяются через `awg syncconf` без перезапуска туннеля.
"""
import asyncio
import base64
import html
import io
import ipaddress
import json
import logging
import os
import random
import secrets
import re
import shutil
import signal
import socket
import sqlite3
import subprocess
import tempfile
import time
import traceback
import zipfile
import zlib
from contextlib import closing, contextmanager
from datetime import datetime
from zoneinfo import ZoneInfo

import qrcode
import split
from telegram.error import Forbidden, NetworkError, TimedOut
from telegram import (BotCommand, CopyTextButton, InlineKeyboardButton, InlineKeyboardMarkup, InputMediaPhoto, InputSticker, KeyboardButton,
                      LabeledPrice,
                      LinkPreviewOptions, MenuButtonCommands,
                      ReplyKeyboardMarkup, Update)
from telegram.ext import (
    Application,
    ApplicationHandlerStop,
    TypeHandler,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    ExtBot,
    MessageHandler,
    PreCheckoutQueryHandler,
    filters,
)

TOKEN = os.environ["BOT_TOKEN"]
ADMIN_TOKEN = os.environ["ADMIN_BOT_TOKEN"]
ADMINS = {int(x) for x in os.environ.get("ADMIN_IDS", "").replace(" ", "").split(",") if x}
IFACE = os.environ.get("AWG_IFACE", "awg0")
CONF = os.environ.get("AWG_CONF", f"/etc/amnezia/amneziawg/{IFACE}.conf")
# Отдельный интерфейс с чистым WireGuard (без маскировки) — для обычных роутеров.
# Если его конфига нет, роутеры подключаются к основному AmneziaWG.
ROUTER_IFACE = os.environ.get("ROUTER_IFACE", "wgr0")
ROUTER_CONF = os.environ.get("ROUTER_CONF", f"/etc/amnezia/amneziawg/{ROUTER_IFACE}.conf")
STATE_FILE = os.environ.get("STATE_FILE", "/var/lib/most/state.json")
STATE_DB = os.environ.get("STATE_DB", os.path.splitext(STATE_FILE)[0] + ".sqlite3")
ENDPOINT_HOST = os.environ["ENDPOINT_HOST"]
CLIENT_DNS = "1.1.1.1, 1.0.0.1"
MAX_PEERS = int(os.environ.get("MAX_PEERS", "5"))
PRICE = int(os.environ.get("PRICE", "150"))
ROUTER_PRICE = int(os.environ.get("ROUTER_PRICE", "500"))
# Бесплатный пробный период для нового клиента (один раз на аккаунт); 0 — выключить.
TRIAL_DAYS = int(os.environ.get("TRIAL_DAYS", "3"))
DAYS = int(os.environ.get("DAYS", "30"))
DISCOUNT3, YEAR_DISCOUNT = 20, 35                    # скидки за 3 месяца и за год, %
PRICE3 = int(os.environ.get("PRICE3", str(round(3 * PRICE * (100 - DISCOUNT3) / 100))))       # 3 месяца (360 ₽)
PRICE12 = int(os.environ.get("PRICE12", str(round(12 * PRICE * (100 - YEAR_DISCOUNT) / 100))))  # год (1170 ₽)
YEAR_DAYS = 365
PRO_PRICE, PRO_DAYS, PRO_BONUS = 149, 90, 7
PRO_DISCOUNT = 45
TOPUP_MIN = int(os.environ.get("TOPUP_MIN", "150"))  # минимальное пополнение баланса, ₽
# Ckassa (автоматическое пополнение). Ключи — только в /etc/most/bot.env, не в репозитории.
CK_TOKEN = os.environ.get("CKASSA_SHOP_TOKEN", "")
CK_KEY = os.environ.get("CKASSA_SEC_KEY", "")
CK_SERVICE = os.environ.get("CKASSA_SERVICE", "")       # код услуги, вида 111-11111-1
CK_PROP = os.environ.get("CKASSA_PROP", "ЛИЦЕВОЙ_СЧЕТ")  # название реквизита услуги (смотрите в ЛК Ckassa)
CK_URL = os.environ.get("CKASSA_URL", "https://api2.ckassa.ru/api-shop/rs/shop").rstrip("/")
CK_PAYTYPES = [x for x in os.environ.get("CKASSA_PAYTYPES", "sbp,card").replace(" ", "").split(",") if x]
CK_PAID = ("payed", "holded", "processed")
CK_FAILED = ("created_error", "rejected", "refunded")
CK_TTL = 24 * 3600  # сколько ждём оплату по созданной ссылке
# Telegram Stars (STARS=0 — выключить): звёздами пополняют баланс, покупка — только с баланса.
# Курс: звезда стоит STAR_PRICE ₽ (100 ⭐️ ≈ 150 ₽), а звёздами на STARS_DISCOUNT % дешевле, чем переводом:
# 150 ₽ баланса = 150 × 0,9 / 1,5 = 90 ⭐️. STAR_RUB — задать рубли баланса за звезду вручную.
STARS_ON = os.environ.get("STARS", "1") != "0"
STAR_RUB = float(os.environ.get("STAR_RUB", "0"))
STAR_PRICE = float(os.environ.get("STAR_PRICE", "1.5"))     # сколько рублей стоит звезда у продавцов
STARS_DISCOUNT = float(os.environ.get("STARS_DISCOUNT", "10"))  # скидка при пополнении звёздами, %
STARS_SHOP = os.environ.get("STARS_SHOP", "").lstrip("@")  # где купить звёзды, если их нет ("" — не показывать)
REF_NEED = int(os.environ.get("REF_NEED", "3"))      # сколько друзей должны оплатить, чтобы получить подарок
REF_DAYS = int(os.environ.get("REF_DAYS", "30"))     # подарок за каждых REF_NEED друзей, дней
PAY_FILE = os.environ.get("PAY_FILE", "/etc/most/pay.txt")
# approve — купить может только тот, кого администратор пустил; open — любой.
ACCESS = os.environ.get("ACCESS", "open")
TZ = ZoneInfo(os.environ.get("TZ_NAME", "Europe/Moscow"))
# Раздельный туннель: российские сайты и приложения — напрямую с IP устройства.
SPLIT_RU = os.environ.get("SPLIT_RU", "1") == "1"
SPLIT_FILE = os.environ.get("SPLIT_FILE", "/var/lib/most/split.txt")
SPLIT_LIMIT = int(os.environ.get("SPLIT_LIMIT", "2000"))
# Свои сети «всегда через VPN»: по одной на строку, например 1.2.3.0/24.
FORCE_FILE = os.environ.get("FORCE_FILE", "/etc/most/force_vpn.txt")
FULL_TUNNEL = "0.0.0.0/0, ::/0"

# Режим «только заблокированное»: через VPN идут лишь эти сервисы, всё остальное (российские
# сайты, банки) — напрямую с устройства. Около 100 сетей: больший список приложения Amnezia
# обрабатывают плохо (зависания на Windows, обрыв правил на Linux, тормоза интерфейса).
MODES = {"smart": "⚡️ Основной", "split": "🇷🇺 Умный VPN",
         "game": "🎮 Игровой: телефон", "pcgame": "🎮 Игровой: ПК"}
# Порт основного сервера для игрового режима: 443 принимает alt-port.sh (как QUIC его режут реже).
GAME_PORT = os.environ.get("GAME_PORT", "443")
# Порт «⚡️ Основного» (напрямую на основной сервер); по умолчанию тот же, что у игрового.
# Другой порт на сервере открывает alt-port.sh (например alt-port.sh 443 8054).
SMART_PORT = os.environ.get("SMART_PORT", GAME_PORT)
# Сети Cloudflare (официальный список cloudflare.com/ips) — только для игрового режима: через него
# работают серверы многих игр. Вместе с ними через VPN пойдут и сайты на Cloudflare.
CLOUDFLARE_NETS = (
    "173.245.48.0/20", "103.21.244.0/22", "103.22.200.0/22", "103.31.4.0/22", "141.101.64.0/18",
    "108.162.192.0/18", "190.93.240.0/20", "188.114.96.0/20", "197.234.240.0/22", "198.41.128.0/17",
    "162.158.0.0/15", "104.16.0.0/13", "104.24.0.0/14", "172.64.0.0/13", "131.0.72.0/22",
    "2400:cb00::/32", "2606:4700::/32", "2803:f800::/32", "2405:b500::/32", "2405:8100::/32",
    "2a06:98c0::/29", "2c0f:f248::/32",
)
GAME_NETS = ("5.180.72.0/22", "2a09:fa40::/29")
# Чтобы во время игры ответить в Telegram, позвать команду в Discord или глянуть гайд на YouTube.
# Плюс DNS через VPN: иначе российский DNS отдаст YouTube «российский» адрес, и видео пойдёт мимо VPN.
GAME_EXTRA_NETS = (
    # Telegram
    "91.105.192.0/23", "91.108.4.0/22", "91.108.8.0/21", "91.108.16.0/21", "91.108.56.0/22",
    "95.161.64.0/20", "149.154.160.0/20", "185.76.151.0/24", "2001:67c:4e8::/48", "2001:b28:f23c::/47",
    "2001:b28:f23f::/48",
    # YouTube и Google
    "64.233.160.0/19", "66.102.0.0/20", "74.125.0.0/16", "108.177.0.0/17", "142.250.0.0/15",
    "172.217.0.0/16", "172.253.0.0/16", "173.194.0.0/16", "192.178.0.0/15", "209.85.128.0/17",
    "216.58.192.0/19", "216.239.32.0/19", "2a00:1450::/32", "2001:4860::/32", "2404:6800::/32",
    # Discord
    "66.22.192.0/18", "138.128.136.0/21", "162.159.128.0/19", "162.245.208.0/21",
    # DNS
    "1.1.1.1/32", "1.0.0.1/32",
)
# При SMART_FULL=0 основной режим использует список сетей.
SMART_FULL = os.environ.get("SMART_FULL", "1") == "1"

# Устройства и какой режим им подходит. На телефонах приложение AmneziaWG понимает список сетей,
# а на iPhone иначе российские приложения не пустить мимо VPN. AmneziaVPN на компьютере
# список игнорирует (macOS) или зависает на нём (Windows) — там весь трафик.
OS_NAMES = {"ios": "🍏 iPhone / iPad", "android": "🤖 Android", "pc": "💻 Компьютер"}

SMART_NETS = (
    *split.FORCE_VPN,  # Telegram, Meta, основные сети Google, X
    # Google и YouTube — остальные сети
    "8.8.4.0/24", "8.8.8.0/24", "8.34.208.0/20", "8.35.192.0/20", "23.236.48.0/20", "23.251.128.0/19",
    "64.15.112.0/20", "70.32.128.0/19", "172.253.0.0/16", "192.178.0.0/15", "199.36.154.0/23",
    "199.36.156.0/24", "207.223.160.0/20", "208.65.152.0/22", "208.117.224.0/19",
    # Meta — остальные сети
    "31.13.96.0/19", "45.64.40.0/22", "74.119.76.0/22", "103.4.96.0/22", "204.15.20.0/22",
    # X (Twitter) — остальные сети
    "69.195.160.0/19", "192.133.76.0/22", "199.16.156.0/22", "199.59.148.0/22", "199.96.56.0/21",
    "202.160.128.0/22", "209.237.192.0/19",
    # Discord
    "66.22.192.0/18", "138.128.136.0/21", "162.159.128.0/19", "162.245.208.0/21",
    # Twitch
    "52.223.192.0/18", "99.181.64.0/18", "185.42.204.0/22",
    # Reddit и другие сайты на Fastly
    "151.101.0.0/16", "199.232.0.0/16",
    *GAME_NETS,  # игры Supercell
    # DNS из конфига — чтобы адреса заблокированных сайтов не подменяли
    "1.1.1.1/32", "1.0.0.1/32",
    # IPv6 этих сервисов: у сервера IPv6 нет, так приложения сразу переходят на IPv4
    "2001:4860::/32", "2404:6800::/32", "2607:f8b0::/32", "2a00:1450::/32", "2a03:2880::/32",
    "2001:67c:4e8::/48", "2001:b28:f23c::/47", "2001:b28:f23f::/48", "2a0a:f280::/32",
)


DAY = 86400
# Цель оплаты: новый конфиг для устройства или для роутера; иначе — публичный ключ продлеваемого конфига.
NEW = "new"
TOPUP = "topup"                    # пополнение баланса (не конфиг)
NEW_ROUTER = "new-router"          # роутер на чистом WireGuard
NEW_ROUTER_AWG = "new-router-awg"  # роутер с AmneziaWG (Keenetic, OpenWrt)
KIND_BY_TARGET = {NEW: "device", NEW_ROUTER: "router", NEW_ROUTER_AWG: "router-awg"}
ROUTER_KINDS = ("router", "router-awg")

# Параметры обфускации AmneziaWG: клиенту они нужны точно такими же, как у сервера.
OBFS_KEYS = ("Jc", "Jmin", "Jmax", "S1", "S2", "S3", "S4",
             "H1", "H2", "H3", "H4", "I1", "I2", "I3", "I4", "I5")

# Профили маскировки под мобильных операторов. Jc/Jmin/Jmax и I1 задаёт только клиент
# (сервер эти пакеты-пустышки просто отбрасывает), поэтому у каждого конфига они свои
# и сервер менять не нужно. Значения — из замеров bivlked/amneziawg-installer:
# мобильные сети режут крупные пустышки и случайный I1, а пакет в форме ответа DNS пропускают.
OPERATORS = {
    "mts": "МТС", "beeline": "Билайн", "megafon": "МегаФон", "t2": "Т2 (Tele2)",
    "yota": "Yota", "tmob": "Т-Мобайл", "wifi": "Только Wi-Fi / домашний", "other": "Другой",
}
PROFILES = {
    "mts": {"Jc": 3, "Jmin": 40, "Jmax": 90, "I1": True},
    "beeline": {"Jc": 4, "Jmin": 40, "Jmax": 120, "I1": True},
    "megafon": {"Jc": 3, "Jmin": 40, "Jmax": 90, "I1": False},
    "t2": {"Jc": 3, "Jmin": 40, "Jmax": 90, "I1": True},
    "yota": {"Jc": 3, "Jmin": 30, "Jmax": 80, "I1": True},
    "tmob": {"Jc": 2, "Jmin": 20, "Jmax": 60, "I1": True},
    "wifi": {"Jc": 4, "Jmin": 40, "Jmax": 150, "I1": True},
    "other": {"Jc": 3, "Jmin": 40, "Jmax": 90, "I1": True},
}

BTN_BUY = "➕ Купить конфиг"
BTN_LIST = "📄 Мои конфиги"
BTN_HELP = "❓ Как подключить"
BTN_NEWS = "🆕 Что нового"
BTN_SUPPORT = "🆘 Поддержка"
BTN_SUPPORT_OLD = "🆘 Нужна помощь"
SUPPORT_USERNAME = "sttfvv123"
BTN_CLEAR = "🧹 Почистить чат"
BTN_BALANCE = "💰 Баланс и друзья"
BTN_GIVEAWAY = "🎉 Розыгрыш"
BTN_PRO = "💎 Подписка Free / Pro"
BTN_BIRTHDAY = "🎂 День рождения"
BTN_CABINET = "👤 Личный кабинет"
BTN_HOME = "⬅️ Главное меню"
# Главное меню — только самое нужное; остальное — в «Личном кабинете».
KEYBOARD = ReplyKeyboardMarkup([[BTN_BUY], [BTN_HELP, BTN_CABINET], [BTN_SUPPORT]], resize_keyboard=True)
CABINET_KEYBOARD = ReplyKeyboardMarkup([[BTN_LIST, BTN_BALANCE], [BTN_PRO], [BTN_GIVEAWAY, BTN_NEWS], [BTN_SUPPORT, BTN_CLEAR],
                                        [BTN_BIRTHDAY], [BTN_HOME]], resize_keyboard=True)

async def clear_chat(bot, chat_id, last_id):
    """Удаляет сообщения чата от last_id назад, пачками по 100, пока удаляется хоть что-то."""
    for top in range(last_id, max(0, last_id - 1000), -100):
        ids = list(range(max(1, top - 99), top + 1))
        try:
            await bot.delete_messages(chat_id, ids)
        except Exception:
            # В пачке есть сообщения старше 48 часов — удаляем по одному, что получится.
            results = await asyncio.gather(*(bot.delete_message(chat_id, i) for i in ids), return_exceptions=True)
            if not any(r is True for r in results):
                break

HELP_TEXT = (
    "Как подключиться:\n"
    "1. Установите AmneziaVPN (App Store / Google Play).\n"
    f"2. «{BTN_BUY}» → оплатите с баланса.\n"
    "3. Бот пришлёт конфиг — добавьте его в приложение и включите.\n\n"
    "👇 Видео-инструкция для вашего телефона:"
)

# Подробные инструкции для клиентов — открываются кнопками из «❓ Как подключить».
MODE_TEXT = (
    ("⚡️ Основной — весь трафик через сервер в Нидерландах.\n\n" if SMART_FULL else
     "⚡️ Основной — выбранные сервисы через сервер в Нидерландах.\n\n")
    + "🇷🇺 Умный VPN — сети Telegram, YouTube, Google, Instagram, Facebook, WhatsApp, Discord, "
    "TikTok, X, ChatGPT и DNS через Нидерланды. Остальной трафик идёт напрямую без VPN, "
    "включая большинство российских приложений. Сервисы могут использовать общие адреса.\n"
    "Используйте файл в AmneziaWG. При смене адресов скачайте его заново.\n\n"
    "🎮 Игровой — минимальный пинг:\n"
    "• телефон: игры (Brawl Stars, Roblox, CoD Mobile, Pokémon GO, Fortnite и др.) + Telegram, Discord и YouTube; "
    "App Store и Google Play — напрямую, чтобы игры качались быстро;\n"
    "• ПК: через VPN — сети Discord, включая голос, Roblox и DNS. По умолчанию игры и Steam идут напрямую. Часть адресов общая с другими сервисами.\n\n"
    "Если не открывается сайт, попробуйте основной режим."
)

# Список для клиентов: что идёт через VPN в режиме «только заблокированное».
# Сворачиваемая цитата Telegram — показывается свёрнутой, по нажатию разворачивается (parse_mode=HTML).
SMART_LIST = (
    "<blockquote expandable>📋 Что идёт через VPN в «Только заблокированное» (нажмите)\n\n"
    "Telegram, YouTube, Google, Instagram, WhatsApp, Facebook, X, Discord, Twitch, Reddit, TikTok, "
    "Netflix, Spotify, SoundCloud, Signal, Viber, LinkedIn, Medium, Patreon, Notion, Speedtest, нейросети "
    "(ChatGPT, Claude, Gemini, Grok, Perplexity, Midjourney и др.), игры Supercell и Roblox.\n\n"
    f"Остальное — напрямую. Чего-то не хватает — нажмите «{BTN_SUPPORT}».</blockquote>"
)

GUIDES = {
    "what": (
        "🛒 Что купить?\n\n"
        "📱 Для себя — {month} ₽: одно устройство (телефон или компьютер).\n"
        "📡 Роутер — {router} ₽: весь дом, до 5 устройств. Только Keenetic (KeeneticOS 4.2+) и OpenWrt.\n\n"
        "Другие роутеры (TP-Link, Asus и др.) не подойдут. Не уверены — берите «Для себя»."
    ),
    "ios": (
        "🍏 iPhone и iPad\n\n"
        "1. Установите AmneziaVPN (или AmneziaWG) из App Store.\n"
        f"2. «{BTN_LIST}» → «⬇️ Скачать» → «iPhone».\n"
        "3. Нажмите на файл → «Поделиться» → AmneziaVPN → «Разрешить».\n"
        "4. Нажмите кнопку подключения.\n\n"
        "🎬 Видео-инструкция — кнопка ниже."
    ),
    "android": (
        "🤖 Android\n\n"
        "1. Установите AmneziaVPN из Google Play.\n"
        f"2. «{BTN_LIST}» → «⬇️ Скачать» → «Android» → «🔑 Ключ».\n"
        "3. Нажмите на ключ (он скопируется) → в AmneziaVPN «➕» → «Вставить ключ».\n"
        "4. Нажмите «Подключиться».\n\n"
        "Или файлом в AmneziaWG: «➕» → «Импорт из файла».\n\n"
        "🎬 Видео-инструкция — кнопка ниже."
    ),
    "pc": (
        "💻 Компьютер\n\n"
        "1. Установите AmneziaWG (amnezia.org).\n"
        f"2. «{BTN_LIST}» → «⬇️ Скачать» → «Windows, Mac» → сохраните файл.\n"
        "3. В AmneziaWG: «Импорт из файла» → выберите файл → «Подключить»."
    ),
    "router-awg": (
        "📡 Роутер (Keenetic, OpenWrt)\n\n"
        "Keenetic:\n"
        "1. my.keenetic.net → «Интернет» → «Другие подключения» → «WireGuard» → «Загрузить из файла».\n"
        "2. Включите «Использовать для выхода в интернет».\n"
        "3. Выполните на my.keenetic.net/a команду из сообщения бота, затем «system configuration save».\n\n"
        "OpenWrt: установите amneziawg-tools и luci-proto-amneziawg, добавьте интерфейс AmneziaWG "
        "→ «Import configuration» → файл, затем зону wan."
    ),
    "mode": (
        "🔀 Режимы\n\n"
        + MODE_TEXT +
        f"\n\nПоменять: «{BTN_LIST}» → «🔀 Режим». Бот пришлёт новый файл — замените им старый."
        + ("" if SMART_FULL else "\n\n" + SMART_LIST)
    ),
    "trouble": (
        "🆘 Не работает?\n\n"
        f"1. Проверьте срок в «{BTN_LIST}» (🟢 — активен).\n"
        "2. Выключите и включите VPN, закройте другие VPN.\n"
        "3. Скачайте конфиг заново и замените старый.\n"
        "4. Выберите «Основной», скачайте и импортируйте обновлённый конфиг.\n"
        "5. Один конфиг — одно устройство.\n\n"
        f"Не помогло — «{BTN_SUPPORT}»."
    ),
}

HELP_BUTTONS = InlineKeyboardMarkup([
    [InlineKeyboardButton("🎬 Видео: iPhone", callback_data="vid:ios"),
     InlineKeyboardButton("🎬 Видео: Android", callback_data="vid:android")],
    [InlineKeyboardButton("📡 Роутер (Keenetic, OpenWrt)", callback_data="help:router-awg")],
    [InlineKeyboardButton("🔀 Режимы: что это и как поменять", callback_data="help:mode")],
    [InlineKeyboardButton("🆘 Не работает", callback_data="help:trouble")],
    [InlineKeyboardButton("↩️ Вернуть средства", callback_data="rfd:")],
])

# Причины возврата: код -> (тема обращения, что попросить написать)
REFUND_REASONS = {
    "mis": ("↩️ Возврат: пополнил ошибочно",
            "Напишите одним сообщением: сумму, когда и каким способом пополняли (перевод или звёзды)."),
    "bad": ("↩️ Возврат: конфиг не работает",
            "Напишите одним сообщением: какой конфиг, на каком устройстве, через Wi-Fi или мобильный интернет "
            "и что пробовали. Можно прислать скриншот с подписью. Сначала попробуем починить — "
            "если не получится, вернём деньги."),
    "own": ("↩️ Возврат: свой вопрос", "Опишите ваш вопрос одним сообщением."),
}
SUPPORT_TEXT = (
    "🆘 Поддержка AspentivVPN\n\n"
    f"Напишите напрямую @{SUPPORT_USERNAME} или оставьте обращение в этом боте.\n\n"
    "Для обращения выберите тему или сразу опишите проблему одним сообщением. "
    "Укажите устройство и тип сети (Wi-Fi или мобильная). Можно приложить скриншот с подписью.\n\n"
    "Для отмены напишите «отмена»."
)
SUPPORT_BUTTONS = InlineKeyboardMarkup([
    [InlineKeyboardButton(f"💬 Написать @{SUPPORT_USERNAME}", url=f"https://t.me/{SUPPORT_USERNAME}")],
    [InlineKeyboardButton("↩️ Вернуть средства", callback_data="rfd:")],
    [InlineKeyboardButton("🔧 Конфиг не работает", callback_data="tpc:bad")],
    [InlineKeyboardButton("✍️ Свой вопрос", callback_data="tpc:own")]])
SUPPORT_TOPICS = {
    "bad": ("🔧 Конфиг не работает",
            "Напишите одним сообщением: какой конфиг, на каком устройстве, через Wi-Fi или мобильный интернет "
            "и что пробовали. Можно прислать скриншот с подписью."),
    "own": ("✍️ Свой вопрос", "Опишите ваш вопрос одним сообщением."),
}

log = logging.getLogger("most")
lock = asyncio.Lock()
USER_BOT = None
USER_APP = None
ADMIN_BOT = None


def run(cmd, data=None):
    return subprocess.run(cmd, input=data, capture_output=True, text=True, check=True).stdout.strip()


def fmt_date(ts):
    return datetime.fromtimestamp(ts, TZ).strftime("%d.%m.%Y %H:%M")


def fmt_day(ts):
    return datetime.fromtimestamp(ts, TZ).strftime("%d.%m.%Y")


async def add_news(text):
    """Записывает обновление в историю «Что нового». Возвращает дату записи."""
    now = time.time()
    async with lock:
        state = load_state()
        state["news"].append({"date": int(now), "text": text})
        save_state(state)
    return now


REFRESH_BUTTON = InlineKeyboardMarkup([[InlineKeyboardButton("🔄 Обновить меню", callback_data="refresh:")]])


def news_message(ts, text):
    return f"📢 Обновление от {fmt_day(ts)}\n\n{text}"


# ---------- состояние ----------

@contextmanager
def state_db():
    os.makedirs(os.path.dirname(os.path.abspath(STATE_DB)), exist_ok=True)
    fd = os.open(STATE_DB, os.O_CREAT | os.O_RDWR, 0o600)
    os.close(fd)
    with closing(sqlite3.connect(STATE_DB, timeout=10)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("CREATE TABLE IF NOT EXISTS state (id INTEGER PRIMARY KEY CHECK (id = 1), data TEXT NOT NULL)")
        row = db.execute("SELECT data FROM state WHERE id = 1").fetchone()
        if row is None:
            try:
                with open(STATE_FILE, encoding="utf-8") as f:
                    initial = json.load(f)
            except FileNotFoundError:
                initial = {}
            save_state_in_db(db, initial)
        yield db


def load_state():
    with state_db() as db:
        return load_state_from_db(db)


def load_state_from_db(db):
    row = db.execute("SELECT data FROM state WHERE id = 1").fetchone()
    return normalize_state(json.loads(row[0]))


def normalize_state(state):
    state.setdefault("users", {})
    state.setdefault("peers", {})
    state.setdefault("payments", {})
    state.setdefault("next_payment", 1)
    state.setdefault("tickets", {})
    state.setdefault("next_ticket", 1)
    state.setdefault("news", [])  # история обновлений для «Что нового»: [{"date": ts, "text": ...}]
    # Опросы: {id: {"q", "opts", "votes": {uid: номер варианта}, "created", "closed"}}
    state.setdefault("polls", {})
    # Розыгрыши: {id: {"winners", "days", "start", "end", "status": soon|running|done|cancelled,
    #                  "users": [кто участвует], "remind": [кому напомнить], "msgs": {uid: id сообщения}, "won": []}}
    state.setdefault("giveaways", {})
    state.setdefault("next_giveaway", 1)
    state.setdefault("next_poll", 1)
    state.setdefault("settings", {})
    # Платежи Ckassa: {regPayNum: {"user", "amount", "then", "created", "status": wait|done|failed}}
    state.setdefault("ckassa", {})
    state.setdefault("next_ck", 1)
    # Оплаты звёздами: {telegram_payment_charge_id: {"user", "amount", "stars", "at"}} — чтобы не зачесть дважды
    state.setdefault("stars", {})
    # Запросы реквизитов для перевода: {id: {"user", "amount", "then", "status": pending|ok|no|used, "created"}}
    state.setdefault("pay_req", {})
    state.setdefault("next_pay_req", 1)
    # VLESS убран: выданные подписки VLESS удаляем, за действующие возвращаем цену на баланс.
    for pub in [k for k, p in state["peers"].items() if p.get("kind") == "vless"]:
        p = state["peers"].pop(pub)
        if p.get("until", 0) > time.time():
            u = state["users"].setdefault(p["user"], {"name": p["user"]})
            u["balance"] = u.get("balance", 0) + PRICE
    # Переход со старой схемы «подписка на человека»: срок переносится на его конфиги.
    for p in state["peers"].values():
        if "until" not in p:
            p["until"] = state["users"].get(p["user"], {}).get("until", 0)
            p["warned"] = 0
    return state


def save_state_in_db(db, state):
    db.execute(
        "INSERT INTO state (id, data) VALUES (1, ?) ON CONFLICT(id) DO UPDATE SET data = excluded.data",
        (json.dumps(state, ensure_ascii=False),),
    )


def save_state(state):
    with state_db() as db:
        save_state_in_db(db, state)


def get_user(state, user):
    u = state["users"].setdefault(str(user.id), {"name": "", "source": {"status": "new"}})
    u["name"] = f"{user.full_name} (@{user.username})" if user.username else (user.full_name or str(user.id))
    return u


def user_name(state, uid):
    return state["users"].get(str(uid), {}).get("name", str(uid))


def is_admin(uid):
    return int(uid) in ADMINS


def is_approved(state, uid):
    """Может ли человек покупать. Кто уже платил или получал конфиги — пущен автоматически."""
    if full_banned(state, uid):
        return False
    if ACCESS == "open" or is_admin(uid):
        return True
    u = state["users"].get(str(uid), {})
    if "approved" in u:
        return u["approved"]
    return any(p["user"] == str(uid) for p in state["peers"].values()) or any(
        p["user"] == str(uid) and p["status"] == "approved" for p in state["payments"].values())


def closed_text(state, uid):
    if state["users"].get(str(uid), {}).get("approved") is False:
        return "Администратор отклонил запрос доступа."
    return "Доступ по приглашению. Запрос отправлен администратору — бот напишет, когда вас пустят."


FOREVER = 4102444800  # 01.01.2100 — «навсегда»


def full_banned(state, uid):
    return bool(state["users"].get(str(uid), {}).get("full_ban"))


async def full_ban_guard(update, ctx):
    """Входной фильтр клиентского бота до меню, файлов и обработки старых кнопок."""
    user = update.effective_user
    if not user:
        return
    try:
        if not full_banned(load_state(), user.id):
            return
    except Exception:
        log.exception("Не удалось проверить доступ клиента")
        raise ApplicationHandlerStop
    ctx.user_data.clear()
    if update.message and update.message.successful_payment:
        # Уже оплаченные звёзды учитываем, не выдавая конфиг.
        return
    try:
        if update.pre_checkout_query:
            await update.pre_checkout_query.answer(ok=False, error_message="Доступ закрыт.")
        elif update.callback_query:
            await update.callback_query.answer("Доступ закрыт.", show_alert=True)
    except Exception:
        log.debug("Не удалось ответить на закрытый запрос", exc_info=True)
    raise ApplicationHandlerStop


def blocked_until(state, uid):
    """До какого времени клиент заблокирован (0 — не заблокирован)."""
    if full_banned(state, uid):
        return FOREVER
    until = state["users"].get(str(uid), {}).get("blocked_until", 0)
    return until if until > time.time() else 0


def blocked_text(until):
    return ("🚫 Ваш доступ к VPN заблокирован администратором"
            + ("." if until >= FOREVER else f" до {fmt_date(until)}.") + " VPN сейчас не работает.")


def peer_active(peer):
    return is_admin(peer["user"]) or peer["until"] > time.time()


def user_peers(state, uid):
    return {pub: p for pub, p in state["peers"].items() if p["user"] == str(uid)}


def peer_status(peer):
    if is_admin(peer["user"]):
        return "🟢 без срока (администратор)"
    if peer["until"] > time.time():
        trial = " (пробный период)" if peer.get("trial") and not peer.get("paid") else ""
        return f"🟢 до {fmt_date(peer['until'])}{trial}"
    if peer["until"]:
        return f"⚪️ закончился {fmt_date(peer['until'])}"
    return "⚪️ не оплачен"


# ---------- конфиг сервера ----------

def interface_section(conf=CONF):
    """Часть конфига интерфейса до первого [Peer] — её бот никогда не меняет."""
    with open(conf) as f:
        lines = f.read().splitlines()
    head = []
    for line in lines:
        if line.strip() == "[Peer]":
            break
        head.append(line)
    while head and not head[-1].strip():
        head.pop()
    return head


def server_params(conf=CONF):
    params = {}
    for line in interface_section(conf):
        if "=" in line and not line.lstrip().startswith("#"):
            key, value = line.split("=", 1)
            params[key.strip()] = value.strip()
    return params


def plain_routers():
    return os.path.exists(ROUTER_CONF)


def peer_iface(peer):
    """Интерфейс и его конфиг, к которому подключается этот конфиг клиента."""
    if peer.get("kind") == "router" and plain_routers():
        return ROUTER_IFACE, ROUTER_CONF
    return IFACE, CONF


def write_server_conf(state):
    """Пересобирает конфиги интерфейсов: в них только оплаченные конфиги."""
    ifaces = [(IFACE, CONF)] + ([(ROUTER_IFACE, ROUTER_CONF)] if plain_routers() else [])
    # Роутеры, выданные до появления отдельного интерфейса, переезжают в его подсеть.
    for p in state["peers"].values():
        conf = peer_iface(p)[1]
        net = ipaddress.ip_interface(server_params(conf)["Address"].split(",")[0].strip()).network
        if ipaddress.ip_address(p["ip"]) not in net:
            p["ip"] = next_free_ip(state, server_params(conf))
    for iface, conf in ifaces:
        out = interface_section(conf)
        for pub, p in state["peers"].items():
            if peer_active(p) and not blocked_until(state, p["user"]) and peer_iface(p)[0] == iface:
                out += ["", "[Peer]", f"# {p['user']} {p['name']}", f"PublicKey = {pub}", f"AllowedIPs = {p['ip']}/32"]
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(conf))
        with os.fdopen(fd, "w") as f:
            f.write("\n".join(out) + "\n")
        os.chmod(tmp, 0o600)
        os.replace(tmp, conf)

        stripped = run(["awg-quick", "strip", iface])
        with tempfile.NamedTemporaryFile("w", suffix=".conf") as f:
            f.write(stripped + "\n")
            f.flush()
            run(["awg", "syncconf", iface, f.name])


def apply_or_rollback(state, old_state):
    """Применяет конфиг сервера; при ошибке возвращает прежний и пробрасывает её дальше."""
    try:
        write_server_conf(state)
    except Exception:
        try:
            write_server_conf(old_state)
        except Exception:
            pass
        raise


def next_free_ip(state, params):
    iface = ipaddress.ip_interface(params["Address"].split(",")[0].strip())
    used = {p["ip"] for p in state["peers"].values()} | {str(iface.ip)}
    for host in iface.network.hosts():
        # Адреса на .0 и .255 в сетях больше /24 формально годятся, но некоторые устройства их не любят.
        if str(host) not in used and host.packed[-1] not in (0, 255):
            return str(host)
    raise RuntimeError("в подсети закончились адреса")


def is_router(state, target):
    if target in (NEW_ROUTER, NEW_ROUTER_AWG):
        return True
    return state["peers"].get(target, {}).get("kind") in ROUTER_KINDS


def pro_active(state, uid):
    return state["users"].get(str(uid), {}).get("pro_until", 0) > time.time()


def tier(state, uid):
    if pro_active(state, uid):
        return f"💎 Pro до {fmt_date(state['users'][str(uid)]['pro_until'])}"
    return "Free"


def pro_price(price):
    return (price * (100 - PRO_DISCOUNT) + 50) // 100  # целые рубли, 0,5 округляем вверх


def base_plans(state, target):
    if is_router(state, target):
        return [(1, DAYS, ROUTER_PRICE)]
    return [(1, DAYS, PRICE), (3, 3 * DAYS, PRICE3), (12, YEAR_DAYS, PRICE12)]


def plans(state, target, uid=None):
    if uid is None:
        uid = state["peers"].get(target, {}).get("user")
    options = base_plans(state, target)
    if pro_active(state, uid):
        return [(m, days, pro_price(price)) for m, days, price in options]
    return options


def plan(state, target, months, uid=None):
    options = plans(state, target, uid)
    return next((p for p in options if p[0] == months), options[0])


def price_for(state, target, uid=None):
    return plans(state, target, uid)[0][2]


def saving(state, target, months, price):
    return next(p for m, _, p in base_plans(state, target) if m == months) - price


def price_summary(state, uid):
    month, quarter, year = (p for _, _, p in plans(state, NEW, uid))
    return (f"Подписка: {tier(state, uid)} · /pro\n"
            f"Устройство: {month} ₽ за {DAYS} дней, 3 месяца — {quarter} ₽, год — {year} ₽. "
            f"Роутер — {price_for(state, NEW_ROUTER_AWG, uid)} ₽ за {DAYS} дней.")


def balance(state, uid):
    return state["users"].get(str(uid), {}).get("balance", 0)


def months_text(m):
    return {1: "1 месяц", 3: "3 месяца", 12: "1 год"}.get(m, f"{m} мес.")


def create_peer(state, uid, until, kind="device"):
    """Добавляет конфиг в state (без применения на сервере). Возвращает его ключ и данные."""
    prefix = "rtr" if kind in ROUTER_KINDS else "vpn"
    names = {p["name"] for p in user_peers(state, uid).values()}
    n = next(i for i in range(1, 1000) if f"{prefix}{i}" not in names)
    priv = run(["awg", "genkey"])
    pub = run(["awg", "pubkey"], priv + "\n")
    peer = {"user": str(uid), "name": f"{prefix}{n}", "kind": kind,
            "priv": priv, "created": fmt_date(time.time()), "made": int(time.time()),
            "until": until, "warned": 0}
    if kind not in ROUTER_KINDS:
        u = state["users"].get(str(uid), {})
        peer["op"] = u.get("op")
        peer["os"] = u.get("os")
        peer["mode"] = "smart"
    peer["ip"] = next_free_ip(state, server_params(peer_iface(peer)[1]))
    state["peers"][pub] = peer
    return pub, peer


def dns_i1(seed):
    """Маскирующий пакет I1 в форме ответа DNS (как в amneziawg-installer).

    Случайный I1 часть мобильных сетей отбрасывает вместе с рукопожатием,
    а пакет осмысленной формы пропускает. Для одного конфига он всегда одинаковый.
    """
    r = random.Random(seed)
    label = r.randint(20, 62)
    answers = r.randint(1, 2)
    head = f"85800001{answers:04x}00000000{label:02x}"
    tail = "0463646e730669636c6f756403636f6d0000010001"  # .cdns.icloud.com, тип A, класс IN
    ttl = r.choice(["0000003c", "0000012c", "00000384", "00000e10"])
    for _ in range(answers):
        o1 = r.randint(1, 221)
        o1 = {10: 222, 127: 223}.get(o1, o1)
        tail += f"c00c00010001{ttl}0004{o1:02x}{r.randint(0, 255):02x}{r.randint(0, 255):02x}{r.randint(1, 254):02x}"
    return f"<r 2><b 0x{head}><rc {label}><b 0x{tail}>"


def obfs_params(peer, params):
    """Параметры маскировки для клиента: серверные, с поправкой под оператора конфига."""
    params = {k: params[k] for k in OBFS_KEYS if k in params}
    # Профили операторов временно выключены (OP_PROFILES=0 по умолчанию): после их
    # появления был массовый сбой, конфиги снова такие же, как раньше.
    if os.environ.get("OP_PROFILES", "0") != "1":
        return params
    prof = PROFILES.get(peer.get("op"))
    if prof:
        params.update(Jc=str(prof["Jc"]), Jmin=str(prof["Jmin"]), Jmax=str(prof["Jmax"]))
        for k in ("I1", "I2", "I3", "I4", "I5"):
            params.pop(k, None)
        if prof["I1"]:
            params["I1"] = dns_i1(peer["priv"])
    return params


def client_conf(peer, params, host, port=None, *, tiktok_android=False):
    allowed = (router_allowed_ips(host) if peer.get("kind") in ROUTER_KINDS else
               (FULL_TUNNEL if SMART_FULL else smart_allowed_ips()) if mode_of(peer) == "smart" else
               selected_routes(host) if mode_of(peer) == "split" else
               smart_allowed_ips(game_only=True) if mode_of(peer) == "game" else
               pcgame_allowed_ips(host) if mode_of(peer) == "pcgame" else allowed_ips())
    lines = [
        "[Interface]",
        f"PrivateKey = {peer['priv']}",
        f"Address = {peer['ip']}/32",
        f"DNS = {CLIENT_DNS}",
        "MTU = 1280",
    ]
    if tiktok_android:
        if peer.get("kind") in ROUTER_KINDS or mode_of(peer) not in ("split", "smart"):
            raise ValueError("TikTok доступен только для обычных конфигов телефона")
        # AmneziaWG Android binds these routes to the installed TikTok app's UID.
        lines.append("IncludedApplications = com.zhiliaoapp.musically")
        allowed = FULL_TUNNEL
    lines += [f"{k} = {v}" for k, v in obfs_params(peer, params).items()]
    lines += [
        "",
        "[Peer]",
        f"PublicKey = {run(['awg', 'pubkey'], params['PrivateKey'] + chr(10))}",
        f"Endpoint = {host}:{port or params['ListenPort']}",
        f"AllowedIPs = {allowed}",
        "PersistentKeepalive = 25",
    ]
    return "\n".join(lines) + "\n"


def router_allowed_ips(host):
    """Всё IPv4, кроме адреса VPN-сервера и домашних сетей.

    Многие роутеры, получив 0.0.0.0/0, заворачивают в туннель и пакеты к самому
    VPN-серверу — туннель замыкается на себя и интернет пропадает у всего дома.
    IPv6 не включаем: роутеры часто его в этом поле не принимают.
    """
    try:
        server = [ipaddress.IPv4Network(f"{host}/32")]
    except ValueError:
        server = []
    local = [ipaddress.IPv4Network(n) for n in split.LOCAL]
    return ", ".join(map(str, split._complement(server + local)))


def allowed_ips():
    if SPLIT_RU:
        try:
            with open(SPLIT_FILE) as f:
                return f.read().strip()
        except FileNotFoundError:
            pass
    return FULL_TUNNEL


async def refresh_split():
    """Пересчитывает список сетей для туннеля по свежему списку российских сетей."""
    nets = await asyncio.to_thread(split.fetch_ru_networks)
    force = []
    try:
        with open(FORCE_FILE) as f:
            force = [line.split("#")[0].strip() for line in f if line.split("#")[0].strip()]
    except FileNotFoundError:
        pass
    tunnel = await asyncio.to_thread(split.tunnel_networks, nets, SPLIT_LIMIT, force)
    text = ", ".join(map(str, tunnel)) + ", ::/0"
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(SPLIT_FILE))
    with os.fdopen(fd, "w") as f:
        f.write(text + "\n")
    os.chmod(tmp, 0o644)
    os.replace(tmp, SPLIT_FILE)
    log.info("раздельный туннель: %d российских сетей -> %d сетей через VPN", len(nets), len(tunnel))


# Адреса, которые бот узнаёт сам и добавляет в режимы (новые файлы конфигов их уже содержат).
# Игровые серверы Supercell — по DNS раз в 6 часов.
GAME_HOSTS = ("game.brawlstarsgame.com", "game.clashroyaleapp.com", "gamea.clashofclans.com",
              "game.clashofclans.com", "game.haydaygame.com", "game.boombeachgame.com",
              # вход (Supercell ID), магазин и загрузка обновлений — точечно, по адресам, а не целыми сетями CDN
              "id.supercell.com", "security.supercell.com", "accounts.supercell.com", "store.supercell.com",
              "game-assets.brawlstarsgame.com", "game-assets.clashroyaleapp.com",
              "game-assets.clashofclans.com", "game-assets.haydaygame.com", "game-assets.boombeachgame.com")
# Ещё игры для игрового режима на телефоне: в России недоступны, режут вход или покупки. Только серверы
# входа и API — по адресам из DNS (по одной строке на адрес), а не целыми сетями: список для AmneziaWG
# остаётся коротким. Сама игра (матчи) часто идёт с других серверов — они в России не заблокированы.
GAME_SERVICES = {
    "Call of Duty Mobile": ("prod.demonware.net", "profile.callofduty.com", "s.activision.com",
                            "www.callofduty.com", "www.activision.com"),
    "Pokémon GO и Monster Hunter Now": ("pgorelease.nianticlabs.com", "sso.pokemon.com", "access.pokemon.com",
                                        "nianticlabs.com", "auth.nianticlabs.com"),
    "Fortnite (Epic Games)": ("account-public-service-prod.ol.epicgames.com",
                              "fortnite-public-service-prod11.ol.epicgames.com",
                              "lightswitch-public-service-prod.ol.epicgames.com",
                              "launcher-public-service-prod06.ol.epicgames.com", "store.epicgames.com"),
    "EA (FC Mobile, The Sims, Apex)": ("accounts.ea.com", "gateway.ea.com", "signin.ea.com", "www.ea.com"),
    "Blizzard (Hearthstone, Diablo Immortal, Warcraft Rumble)": (
        "eu.actual.battle.net", "us.actual.battle.net", "account.battle.net", "eu.battle.net",
        "eu.version.battle.net"),
    "Minecraft и Xbox": ("user.auth.xboxlive.com", "xsts.auth.xboxlive.com", "api.minecraftservices.com",
                         "sessionserver.mojang.com", "authserver.mojang.com", "login.live.com"),
    "Riot (Wild Rift, LoL, TFT, Valorant)": ("auth.riotgames.com", "authenticate.riotgames.com",
                                             "entitlements.auth.riotgames.com",
                                             "clientconfig.rpg.riotgames.com"),
    "Ubisoft": ("public-ubiservices.ubi.com", "connect.ubisoft.com"),
    "PlayStation App": ("ca.account.sony.com", "my.account.sony.com", "web.np.playstation.com"),
    "Nintendo": ("accounts.nintendo.com", "api.accounts.nintendo.com"),
}
GAME_IP_MAX = 4      # адресов с одного имени: у CDN их бывает десятки
GAME_IPS = set()
# Магазины приложений — мимо VPN в игровом режиме: игры и обновления скачиваются напрямую, на полной
# скорости. Google Play раздаёт файлы с тех же серверов Google, что и YouTube, поэтому из туннеля
# вырезаются только подсети /24 с адресами магазина; App Store (сети Apple) и так идёт мимо.
STORE_HOSTS = ("play.googleapis.com", "play-lh.googleusercontent.com", "play-fe.googleapis.com",
               "android.clients.google.com", "play.google.com", "dl.google.com", "edgedl.me.gvt1.com",
               "redirector.gvt1.com", "apps.apple.com", "itunes.apple.com", "iosapps.itunes.apple.com",
               "apps.mzstatic.com", "is1-ssl.mzstatic.com", "updates.cdn-apple.com", "appldnld.apple.com")
STORE_IPS = set()
GAME_LIST_MAX = 250  # длиннее список AmneziaWG на телефоне принимает плохо
# TikTok: сети TikTok и ByteDance (RIPEstat, раз в сутки) и адреса его серверов по DNS.
# Сетей у них много, берём самые крупные — общий список должен остаться около ста.
TIKTOK_ASNS = (138699, 396986)
TIKTOK_MAX = 15
TIKTOK_SEED = ("71.18.16.0/22", "71.18.247.0/24", "71.18.248.0/21", "101.45.200.0/23", "101.45.248.0/22",
               "103.136.220.0/23", "2404:9dc0::/32")
TIKTOK_HOSTS = ("www.tiktok.com", "m.tiktok.com", "api.tiktokv.com", "api16-normal-c-useast1a.tiktokv.com",
                "api16-normal-c-alisg.tiktokv.com", "api22-normal-c-alisg.tiktokv.com",
                "api16-normal-useast5.tiktokv.us", "log.tiktokv.com", "mon.tiktokv.com")
TIKTOK_NETS = set(TIKTOK_SEED)
# Собственные сети Roblox обновляются раз в сутки.
ROBLOX_ASNS = (22697,)
ROBLOX_SEED = ("128.116.0.0/17",)
ROBLOX_NETS = set(ROBLOX_SEED)
# Ещё популярные сервисы для «Только заблокированное».
# Со своими сетями — сетями (Netflix — постоянный список; Spotify и LinkedIn — из RIPEstat, по 5 крупнейших):
NETFLIX_NETS = ("23.246.0.0/18", "37.77.184.0/21", "45.57.0.0/17", "64.120.128.0/17", "66.197.128.0/17",
                "108.175.32.0/20", "192.173.64.0/18", "198.38.96.0/19", "198.45.48.0/20")
EXTRA_ASNS = {"Spotify": 8403, "LinkedIn": 14413}
EXTRA_NETS = set()
# На общих облаках (Cloudflare, AWS) — только точные адреса по DNS, чтобы не тянуть через VPN чужие сайты.
# Сервисы с адресами по DNS: по ним же бот понимает, что у клиента в файле устарели адреса сервиса.
SMART_SERVICES = {
    # Нейросети (кроме российских — Алисы и GigaChat: они работают напрямую и могут не пустить с иностранного IP)
    "ChatGPT": ("chatgpt.com", "chat.openai.com", "openai.com", "api.openai.com", "cdn.oaistatic.com",
                "ab.chatgpt.com", "sora.com", "sora.chatgpt.com"),
    "Claude": ("claude.ai", "api.anthropic.com", "anthropic.com"),
    "Gemini": ("gemini.google.com", "aistudio.google.com", "notebooklm.google.com"),
    "Copilot": ("copilot.microsoft.com", "www.bing.com", "sydney.bing.com"),
    "Grok": ("grok.com", "x.ai", "api.x.ai"),
    "Perplexity": ("www.perplexity.ai", "perplexity.ai"),
    "Mistral": ("chat.mistral.ai",), "DeepSeek": ("chat.deepseek.com",), "Poe": ("poe.com",),
    "Character.AI": ("character.ai",), "Hugging Face": ("huggingface.co",),
    "Midjourney": ("www.midjourney.com", "cdn.midjourney.com"),
    "Suno": ("suno.com", "studio-api.prod.suno.com"), "Udio": ("www.udio.com",),
    "Runway": ("app.runwayml.com",), "Leonardo": ("app.leonardo.ai",), "ElevenLabs": ("elevenlabs.io",),
    "Ideogram": ("ideogram.ai",), "Pika": ("pika.art",), "Cursor": ("cursor.com", "api2.cursor.sh"),
    "GitHub Copilot": ("api.githubcopilot.com",), "Meta AI": ("meta.ai",),
    "Signal": ("signal.org", "chat.signal.org", "storage.signal.org", "cdn.signal.org", "cdn2.signal.org"),
    "Viber": ("viber.com", "www.viber.com", "dl-media.viber.com"),
    "SoundCloud": ("soundcloud.com", "api-v2.soundcloud.com", "cf-media.sndcdn.com"),
    "Spotify": ("open.spotify.com", "spclient.wg.spotify.com", "audio-ak-spotify-com.akamaized.net"),
    "LinkedIn": ("www.linkedin.com",), "Medium": ("medium.com",), "Patreon": ("www.patreon.com",),
    "Notion": ("www.notion.so",),
    # Speedtest (Ookla) — в России ограничен. Через VPN сайт и выбор сервера; сам замер идёт к выбранному
    # серверу проверки (их тысячи у разных провайдеров, в список не уместить).
    "Speedtest": ("www.speedtest.net", "speedtest.net", "b.cdn.speedtest.net", "c.speedtest.net",
                  "api.speedtest.net", "www.ookla.com"),
}
SERVICE_IPS = {}  # сервис -> текущие адреса
SMART_IPS = set()
TIKTOK_IPS = set()


# ПК: по умолчанию игра и загрузки идут напрямую. Сервер MOST маршрутизирует только IPv4.
# Веб-шлюз Discord не сообщает через DNS, какой UDP-сервер назначат каналу.
# Cloudflare RTC: discord.com/blog/how-we-moved-discord-voice-to-the-edge
# и github.com/GhostRooter0953/discord-voice-ips/issues/28.
# Региональные адреса сверены с данными Maks-gaming/discord-servers,
# 1andrevich/Re-filter-lists и www.gstatic.com/ipranges/cloud.json.
# У провайдеров общие сети. Не заворачиваем весь Cloudflare или Google в VPN.
PC_DISCORD_RTC = (
    "104.29.0.0/16", "66.22.192.0/18", "172.65.202.19/32", "5.200.14.249/32",
    "138.128.137.36/30", "138.128.140.244/30", "138.128.140.248/30", "138.128.140.252/31",
    # Финляндия, Нидерланды, Германия, Польша, Испания и Италия
    "35.217.0.0/18", "35.214.128.0/17", "35.207.64.0/18", "35.207.128.0/18",
    "34.0.240.0/20", "34.0.192.0/19", "35.219.224.0/19",
    # Другие регионы, в том числе каналы с ручным выбором сервера
    "34.0.48.0/20", "34.0.64.0/19", "34.0.128.0/19", "34.4.28.170/32", "34.4.29.239/32",
    "35.207.209.40/32", "35.212.0.0/17", "35.213.0.0/16", "35.215.64.0/18",
    "35.215.128.0/17", "35.216.0.0/17",
)
PC_DISCORD = (*PC_DISCORD_RTC, *(f"162.159.{i}.232/30" for i in range(128, 139)))
PC_ROBLOX = (*ROBLOX_SEED, "103.140.28.0/23", "141.193.3.0/24", "205.201.62.0/24")
PC_HOSTS = ("discord.com", "discord.gg", "gateway.discord.gg", "cdn.discordapp.com",
            "media.discordapp.net", "discord.media", "updates.discord.com", "discordapp.com",
            "finland14000.discord.gg", "finland14147.discord.gg",
            "www.roblox.com", "auth.roblox.com", "games.roblox.com", "assetdelivery.roblox.com")
PC_HOST_IPS = {}


async def refresh_pcgame():
    # При ошибке одного имени сохраняем его прошлые адреса. Ограничиваем размер файла.
    answers = await asyncio.gather(*(resolve((h,), 6) for h in PC_HOSTS))
    for host, ips in zip(PC_HOSTS, answers):
        public = {str(ip) for ip in map(ipaddress.IPv4Address, ips)
                  if ip.is_global and not ip.is_multicast}
        if public:
            PC_HOST_IPS[host] = public


def pcgame_allowed_ips(host):
    """Только адреса сервисов, даже до первого обновления DNS и при недоступности RIPE."""
    # DNS, назначенные интерфейсу AmneziaWG, должны быть достижимы через него.
    nets = [ipaddress.IPv4Network(n) for n in (*PC_DISCORD, *PC_ROBLOX, *CLIENT_DNS.split(", "))]
    for prefix in ROBLOX_NETS:
        network = ipaddress.ip_network(prefix)
        if network.version == 4 and network.prefixlen >= 16 and network.is_global:
            nets.append(network)
    nets.extend(ipaddress.IPv4Network(ip) for ips in PC_HOST_IPS.values() for ip in ips)
    routes = list(ipaddress.collapse_addresses(nets))
    try:
        endpoint = ipaddress.IPv4Network(f"{host}/32")
    except ValueError:  # адрес сервера задан доменным именем
        return ",".join(map(str, routes))
    # Пакеты к самому серверу должны идти напрямую.
    result = []
    for net in routes:
        if endpoint.subnet_of(net):
            result.extend(net.address_exclude(endpoint))
        else:
            result.append(net)
    return ",".join(map(str, sorted(result)))


async def resolve(hosts, per_host=None):
    loop = asyncio.get_running_loop()
    found = set()
    for host in hosts:
        try:
            infos = await asyncio.wait_for(loop.getaddrinfo(host, 443, family=socket.AF_INET), 10)
            found.update(sorted({i[4][0] for i in infos})[:per_host])
        except Exception:
            pass
    return found


async def dynamic_loop():
    """Раз в 6 часов: адреса Discord, игр и TikTok по DNS; раз в сутки: сети TikTok из RIPEstat."""
    rounds = 0
    while True:
        try:
            await refresh_pcgame()
        except Exception:
            log.exception("не удалось обновить адреса Discord и Roblox")
        for hosts, target in ((GAME_HOSTS, GAME_IPS),) + (() if SMART_FULL else ((TIKTOK_HOSTS, TIKTOK_IPS),)):
            found = await resolve(hosts)
            if target is GAME_IPS:
                found |= await resolve([h for hs in GAME_SERVICES.values() for h in hs], GAME_IP_MAX)
            if found:
                target.clear()
                target.update(found)
        found = await resolve(STORE_HOSTS)
        if found:
            STORE_IPS.clear()
            STORE_IPS.update(found)
        for name, hosts in ({} if SMART_FULL else SMART_SERVICES).items():
            found = await resolve(hosts)
            if found:
                SERVICE_IPS[name] = found
        SMART_IPS.clear()
        SMART_IPS.update(ip for ips in SERVICE_IPS.values() for ip in ips)
        try:
            await notify_stale_smart()
        except Exception:
            log.exception("проверка устаревших конфигов не удалась")
        if rounds % 4 == 0:
            nets = []
            for asn in TIKTOK_ASNS:
                try:
                    nets += await asyncio.to_thread(split.fetch_asn_prefixes, asn)
                except Exception as e:
                    log.warning("сети TikTok AS%s не скачались: %s", asn, e)
            if nets:
                # Самые крупные сети: IPv4 — до TIKTOK_MAX, IPv6 — до 3.
                v4 = sorted((n for n in nets if n.version == 4), key=lambda n: n.prefixlen)[:TIKTOK_MAX]
                v6 = sorted((n for n in nets if n.version == 6), key=lambda n: n.prefixlen)[:3]
                TIKTOK_NETS.clear()
                TIKTOK_NETS.update(TIKTOK_SEED)
                TIKTOK_NETS.update(str(n) for n in v4 + v6)
                log.info("TikTok: взято %d сетей из %d", len(v4) + len(v6), len(nets))
            extra = set()
            for name, asn in EXTRA_ASNS.items():
                try:
                    got = [n for n in await asyncio.to_thread(split.fetch_asn_prefixes, asn) if n.version == 4]
                    extra.update(str(n) for n in sorted(got, key=lambda n: n.prefixlen)[:5])
                except Exception as e:
                    log.warning("сети %s не скачались: %s", name, e)
            if extra:
                EXTRA_NETS.clear()
                EXTRA_NETS.update(extra)
            nets = []
            for asn in ROBLOX_ASNS:
                try:
                    nets += await asyncio.to_thread(split.fetch_asn_prefixes, asn)
                except Exception as e:
                    log.warning("сети Roblox AS%s не скачались: %s", asn, e)
            if nets:
                v4 = sorted((n for n in nets if n.version == 4), key=lambda n: n.prefixlen)[:10]
                v6 = sorted((n for n in nets if n.version == 6), key=lambda n: n.prefixlen)[:2]
                ROBLOX_NETS.clear()
                ROBLOX_NETS.update(ROBLOX_SEED)
                ROBLOX_NETS.update(str(n) for n in v4 + v6)
                log.info("Roblox: взято %d сетей из %d", len(v4) + len(v6), len(nets))
        rounds += 1
        await asyncio.sleep(6 * 3600)


# Separate from the legacy "smart" mode, which can be a full tunnel.
# Use exact DNS answers on shared hosting. No default route or whole CDN ranges.
# First-party API, regional bootstrap and media hosts. Keep shared CDNs as
# individual DNS answers. The NL web client also uses .tiktokw.eu and .tiktokv.eu.
SELECT_TIKTOK = (
    "location.tiktokw.eu", "api16-normal-useastred.tiktokv.eu", "api16-core-useastred.tiktokv.eu",
    "webapp-useastred.eu.tiktok.com", "libraweb16-normal-useastred.tiktokw.eu",
    "starling16-normal-useastred.tiktokv.eu", "mssdk16-normal-useastred.tiktokw.eu",
    "sf-tcc-config.tiktokcdn-eu.com", "v16m.tiktokcdn-eu.com", "v19.tiktokcdn-eu.com",
    "api16-normal-c-useast2a.tiktokv.com", "api16-normal-alisg.tiktokv.com",
    "api16-normal-useast1a.tiktokv.com", "api16-core-c-useast1a.tiktokv.com",
    "api19-normal-c-useast1a.tiktokv.com", "api22-normal-c-useast1a.tiktokv.com",
    "v16-webapp-prime.tiktok.com", "v19-webapp-prime.tiktok.com",
    "v16.tiktokcdn.com", "v16m.tiktokcdn.com", "v19.tiktokcdn.com",
    *TIKTOK_HOSTS, "tiktok.com",
)
SELECT_TIKTOK_LIMIT = 160
SELECT_HOSTS = (
    *SMART_SERVICES["ChatGPT"], *SELECT_TIKTOK, "auth.openai.com",
    "www.instagram.com", "www.facebook.com", "web.whatsapp.com",
    "www.youtube.com", "youtubei.googleapis.com", "i.ytimg.com", "web.telegram.org",
)
SELECT_IPS = {}


async def selected_answers(host):
    # TikTok rotates several pools on shared CDNs. Keep individual answers only.
    rolling = host in SELECT_TIKTOK
    ips = await resolve((host,), 16 if rolling else 6)
    if rolling and ips:
        ips = ips | await resolve((host,), 16)
    return ips


async def refresh_selected(hosts=SELECT_HOSTS):
    # Bound DNS concurrency and retain the previous addresses on transient errors.
    hosts = list(dict.fromkeys(hosts))
    for start in range(0, len(hosts), 6):
        group = hosts[start:start + 6]
        answers = await asyncio.gather(*(selected_answers(h) for h in group))
        for name, ips in zip(group, answers):
            public = {str(ip) for ip in map(ipaddress.IPv4Address, ips)
                      if ip.is_global and not ip.is_multicast}
            if public:
                if name in SELECT_TIKTOK:
                    # Most recent first. Do not retain the lowest IPs forever.
                    ordered = dict.fromkeys([*sorted(public), *SELECT_IPS.get(name, ())])
                    SELECT_IPS[name] = tuple(ordered)[:32]
                else:
                    SELECT_IPS[name] = public


def tiktok_answers():
    # Share the route budget across hosts, including small regional pools.
    pools = [SELECT_IPS.get(host, ()) for host in SELECT_TIKTOK]
    answers = set()
    for i in range(32):
        for pool in pools:
            if i < len(pool):
                answers.add(pool[i])
                if len(answers) >= SELECT_TIKTOK_LIMIT:
                    return answers
    return answers


async def selected_loop():
    cycle = 0
    while True:
        try:
            await refresh_selected(SELECT_TIKTOK if cycle else SELECT_HOSTS)
        except Exception:
            log.exception("Не удалось обновить адреса для Умного VPN")
        cycle = (cycle + 1) % 4
        await asyncio.sleep(900)


def selected_routes(host):
    """Only selected services use the tunnel. Unlisted destinations keep local routing."""
    fixed = (*split.FORCE_VPN, *GAME_EXTRA_NETS, *PC_DISCORD, *TIKTOK_SEED,
             "204.15.20.0/22", "8.34.208.0/20", "8.35.192.0/20", "64.15.112.0/20",
             "2607:f8b0::/32", "2a03:2880::/32", *CLIENT_DNS.split(", "))
    networks = {ipaddress.ip_network(n) for n in fixed}
    for prefix in TIKTOK_NETS:
        net = ipaddress.ip_network(prefix)
        if net.is_global and not net.is_multicast and net.prefixlen >= (16 if net.version == 4 else 32):
            networks.add(net)
    selected = {name: ips for name, ips in SELECT_IPS.items() if name not in SELECT_TIKTOK}
    selected["TikTok"] = tiktok_answers()
    for cache in (selected, PC_HOST_IPS):
        for name, ips in cache.items():
            if cache is PC_HOST_IPS and "discord" not in name:
                continue
            for addr in ips:
                ip = ipaddress.ip_address(addr)
                if ip.is_global and not ip.is_multicast:
                    networks.add(ipaddress.ip_network(ip))
    try:
        endpoint = ipaddress.ip_network(ipaddress.ip_address(host))
    except ValueError:  # Endpoint is a DNS name.
        endpoint = None
    routes = []
    for version in (4, 6):
        for net in ipaddress.collapse_addresses(n for n in networks if n.version == version):
            if endpoint and endpoint.version == version and endpoint.subnet_of(net):
                routes.extend(net.address_exclude(endpoint))
            else:
                routes.append(net)
    return ",".join(map(str, routes))


def mode_of(peer):
    return peer.get("mode") if peer.get("mode") in MODES else "smart"


def smart_allowed_ips(game_only=False):
    """Список сетей для «только заблокированное» (или только игры для игрового режима)."""
    nets = ([*GAME_NETS, *CLOUDFLARE_NETS, *ROBLOX_NETS, *GAME_EXTRA_NETS] if game_only else
            [*SMART_NETS, *TIKTOK_NETS, *NETFLIX_NETS, *EXTRA_NETS, *ROBLOX_NETS])
    ips = GAME_IPS if game_only else GAME_IPS | TIKTOK_IPS | SMART_IPS
    nets = [ipaddress.ip_network(n) for n in nets]
    v4 = list(ipaddress.collapse_addresses(
        [n for n in nets if n.version == 4] + [ipaddress.ip_network(f"{ip}/32") for ip in ips]))
    v6 = list(ipaddress.collapse_addresses(n for n in nets if n.version == 6))
    if game_only:
        v4 = without_stores(v4, GAME_LIST_MAX - len(v6))
    return ",".join(map(str, [*v4, *v6]))


def without_stores(v4, limit):
    """Вырезать из списка подсети /24 магазинов приложений — пока список не длиннее limit."""
    for ip in sorted(STORE_IPS):
        cut = ipaddress.ip_network(f"{ip}/24", strict=False)
        nxt = []
        for n in v4:
            if n.supernet_of(cut) and n != cut:
                nxt += n.address_exclude(cut)
            elif not cut.supernet_of(n):
                nxt.append(n)
        nxt = list(ipaddress.collapse_addresses(nxt))
        if len(nxt) > limit:
            break
        v4 = nxt
    return v4


async def split_loop():
    while SPLIT_RU:
        try:
            await refresh_split()
            await asyncio.sleep(DAY)
        except Exception:
            log.exception("не удалось обновить список российских сетей")
            await asyncio.sleep(3600)


# ---------- клиентский бот ----------

# Название туннеля в приложении: латиница без пробелов, на iOS не длиннее 15 символов (оставляем место под «-nl»).
TUNNEL_NAME = re.compile(r"[A-Za-z0-9_.-]{1,12}")


def title(peer):
    """Как конфиг называется в сообщениях: название клиента, если он его задал."""
    return f"{peer['label']} ({peer['name']})" if peer.get("label") else peer["name"]


def file_base(peer):
    """Имя файла конфига: название клиента, если оно годится для туннеля, иначе vpnN."""
    label = peer.get("label") or ""
    return label if TUNNEL_NAME.fullmatch(label) else peer["name"]


def vpn_key(peer, params, host, port, conf_text):
    """Ключ vpn://… для приложения AmneziaVPN («Вставить ключ») — тот же конфиг одной строкой.

    Формат как у самого AmneziaVPN (и amneziawg-installer): JSON, сжатый zlib, с 4 байтами длины
    впереди (qCompress), в base64url без «=».
    """
    obfs = obfs_params(peer, params)
    fields = dict(line.split(" = ", 1) for line in conf_text.splitlines() if " = " in line)
    inner = {k: obfs.get(k, "0") for k in ("H1", "H2", "H3", "H4", "Jc", "Jmin", "Jmax", "S1", "S2", "S3", "S4")}
    if any(obfs.get(f"I{i}") for i in range(1, 6)):
        inner.update({f"I{i}": obfs.get(f"I{i}", "") for i in range(1, 6)})
    inner.update({
        "allowed_ips": [ip.strip() for ip in fields["AllowedIPs"].split(",") if ip.strip()],
        "client_ip": peer["ip"], "client_ipv6": "", "client_priv_key": peer["priv"],
        "config": conf_text.strip(), "hostName": host, "mtu": "1280", "persistent_keep_alive": "25",
        "port": int(port), "server_pub_key": fields["PublicKey"],
    })
    dns = [d.strip() for d in fields["DNS"].split(",")]
    outer = {
        "containers": [{"awg": {"isThirdPartyConfig": True,
                                "last_config": json.dumps(inner, ensure_ascii=False, separators=(",", ":")),
                                "port": str(port), "protocol_version": "2", "transport_proto": "udp"},
                        "container": "amnezia-awg"}],
        "defaultContainer": "amnezia-awg", "description": f"aspentiv {title(peer)}",
        "dns1": dns[0], "dns2": dns[1] if len(dns) > 1 else dns[0], "hostName": host,
    }
    raw = json.dumps(outer, ensure_ascii=False, separators=(",", ":")).encode()
    packed = len(raw).to_bytes(4, "big") + zlib.compress(raw)
    return "vpn://" + base64.urlsafe_b64encode(packed).decode().rstrip("=")


def qr_png(text):
    """QR-код конфига или None, если он не помещается даже в самый ёмкий QR (около 2900 символов)."""
    try:
        qr = qrcode.QRCode(error_correction=qrcode.constants.ERROR_CORRECT_L, border=2)
        qr.add_data(text)
        qr.make(fit=True)
    except Exception:
        return None
    png = io.BytesIO()
    qr.make_image().save(png, format="PNG")
    png.seek(0)
    return png


def peer_variants(peer):
    """Файлы конфига: имя, адрес и порт подключения."""
    port = None
    if peer.get("kind") not in ROUTER_KINDS:
        port = SMART_PORT if mode_of(peer) in ("smart", "split") else GAME_PORT
    return [(f"{file_base(peer)}.conf", ENDPOINT_HOST, port)]


def peer_pub(peer):
    """Публичный ключ конфига (по нему кнопки находят конфиг)."""
    return next((k for k, p in load_state()["peers"].items() if p.get("priv") == peer.get("priv")), None)


def download_buttons(pub, mode=None):
    tiktok = [InlineKeyboardButton("🎵 Только TikTok · Android", callback_data=f"dl:tt:{pub}")]
    if mode == "split":
        return InlineKeyboardMarkup([
            [InlineKeyboardButton("📄 Файл для AmneziaWG", callback_data=f"dl:file:{pub}")],
            [InlineKeyboardButton("🔳 QR-код", callback_data=f"dl:qr:{pub}")],
            tiktok,
            [InlineKeyboardButton("📦 Все режимы сразу", callback_data=f"dl:allm:{pub}")],
            [InlineKeyboardButton("⬅️ К конфигу", callback_data=f"cfg:{pub}")],
        ])
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🍏 iPhone / 💻 Windows, Mac", callback_data=f"dl:ios:{pub}")],
        [InlineKeyboardButton("🤖 Android", callback_data=f"dl:and:{pub}")],
        *([tiktok] if mode == "smart" else []),
        [InlineKeyboardButton("📦 Все режимы сразу", callback_data=f"dl:allm:{pub}")],
        [InlineKeyboardButton("⬅️ К конфигу", callback_data=f"cfg:{pub}")],
    ])


def mode_buttons(pub, current):
    rows = [[InlineKeyboardButton(("✅ " if mode == current else "") + label,
                                 callback_data=f"mset:{mode}:{pub}")] for mode, label in MODES.items()]
    return InlineKeyboardMarkup([*rows, [back_button(pub)]])


def back_button(pub):
    return InlineKeyboardButton("⬅️ Назад", callback_data=f"cfg:{pub}")


async def show_card(query, pub, note=""):
    """Возвращает сообщение к экрану конфига (note — строка сверху: что сейчас изменилось)."""
    state = load_state()
    p = state["peers"].get(pub)
    if not p:
        await query.edit_message_text("Конфиг не найден.")
        return
    text, buttons = config_card(state, pub, p, back=len(user_peers(state, p["user"])) > 1)
    try:
        await query.edit_message_text((f"{note}\n\n" if note else "") + text, reply_markup=buttons)
    except Exception:
        pass


async def show_download(query, pub, note=""):
    """Экран «скачать новый файл» в том же сообщении — после смены режима, оператора."""
    p = load_state()["peers"].get(pub)
    if not p:
        return
    if not peer_active(p):
        await show_card(query, pub, f"{note}\nСрок закончился — продлите, и конфиг заработает с новыми настройками.")
        return
    await query.edit_message_text(f"{note}\n\n📥 Скачайте новый файл и замените им старый туннель. "
                                  + ("Выберите формат." if mode_of(p) == "split" else "На каком устройстве?"),
                                  reply_markup=download_buttons(pub, mode_of(p)))


def android_buttons(pub):
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🔑 Ключ (рекомендуется)", callback_data=f"dl:key:{pub}")],
        [InlineKeyboardButton("📄 Файл", callback_data=f"dl:file:{pub}"),
         InlineKeyboardButton("🔳 QR-код", callback_data=f"dl:qr:{pub}")],
        [InlineKeyboardButton("⬅️ Назад", callback_data=f"dl:back:{pub}")],
    ])


async def send_peer(chat_id, peer):
    """Выдача конфига: роутеру — сразу файл; телефону и компьютеру — сначала выбор устройства."""
    pub = peer_pub(peer)
    if peer.get("kind") in ROUTER_KINDS or not pub:
        await deliver_peer(chat_id, peer, "all")
        return
    prompt = "добавьте файл в AmneziaWG" if mode_of(peer) == "split" else "на каком устройстве подключаете?"
    await USER_BOT.send_message(chat_id, f"📥 {title(peer)}: {prompt}", reply_markup=download_buttons(pub, mode_of(peer)))
    if mode_of(peer) != "split":
        await maybe_video(chat_id, peer)


async def remember_smart_snapshot(peer):
    """Запоминает адреса сервисов, попавшие в файл «Только заблокированное», — чтобы потом понять, что устарели."""
    if mode_of(peer) != "smart" or SMART_FULL:
        return
    pub = peer_pub(peer)
    async with lock:
        state = load_state()
        p = state["peers"].get(pub)
        if p:
            p["smart_ips"] = sorted(SMART_IPS)
            p.pop("stale_notified", None)
            save_state(state)


async def notify_stale_smart():
    """Клиентам «Только заблокированное», у которых в файле не осталось ни одного текущего адреса сервиса,
    бот предлагает скачать файл заново (не чаще раза в 3 дня)."""
    if SMART_FULL:
        return
    async with lock:
        state = load_state()
        todo = []
        for pub, p in state["peers"].items():
            if mode_of(p) != "smart" or not peer_active(p) or not p.get("smart_ips"):
                continue
            if time.time() - p.get("stale_notified", 0) < 3 * DAY:
                continue
            old = set(p["smart_ips"])
            broken = [name for name, ips in SERVICE_IPS.items() if ips and not ips & old]
            if broken:
                p["stale_notified"] = int(time.time())
                todo.append((pub, p, broken))
        if todo:
            save_state(state)
    for pub, p, broken in todo:
        try:
            await USER_BOT.send_message(
                int(p["user"]),
                f"🔄 {title(p)}: обновите конфиг, чтобы снова работали: {', '.join(broken[:8])}"
                + (" и другие" if len(broken) > 8 else "") + ".\n\n"
                "У этих сервисов сменились адреса. Нажмите кнопку, удалите старый туннель и добавьте новый — "
                "ключи и срок те же.",
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("📥 Получить новый конфиг",
                                                                         callback_data=f"get:{pub}")]]))
        except Exception:
            pass


# «📦 Все режимы сразу»: по файлу на режим — в приложении это отдельные туннели, клиент переключается
# между ними сам. Ключ у всех один (это тот же конфиг), поэтому включать можно только один туннель.
ALL_MODES = {"smart": "osn", "split": "split", "game": "game"}
ALL_MODES_PC = {"smart": "osn", "split": "split", "pcgame": "game"}


def all_modes_buttons(pub):
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🔑 Ключи (AmneziaVPN)", callback_data=f"dl:amk:{pub}")],
        [InlineKeyboardButton("🔳 QR-коды", callback_data=f"dl:amq:{pub}"),
         InlineKeyboardButton("📄 Файлы", callback_data=f"dl:amf:{pub}")],
        [InlineKeyboardButton("⬅️ Назад", callback_data=f"dl:back:{pub}")],
    ])


ALL_MODES_HINT = {
    "amk": "👆 Нажмите на ключ — он скопируется. AmneziaVPN → «➕» → «Вставить ключ». Так с каждым ключом.",
    "amq": "👆 Отсканируйте каждый QR-код в AmneziaWG («➕» → «Сканировать QR-код») с другого экрана.",
    "amf": "👆 Добавьте все файлы в AmneziaWG (или AmneziaVPN).",
}


async def deliver_all_modes(chat_id, peer, fmt="amf"):
    """По конфигу на каждый режим — ключами, QR-кодами или файлами (fmt: amk, amq, amf)."""
    params = server_params(peer_iface(peer)[1])
    base = file_base(peer)
    ids = []
    for mode, suffix in (ALL_MODES_PC if peer.get("os") == "pc" else ALL_MODES).items():
        mp = dict(peer, mode=mode)
        _, host, port = peer_variants(mp)[0]
        name = f"{base[:14 - len(suffix)]}-{suffix}"  # имя туннеля на iOS — до 15 символов
        text = client_conf(mp, params, host, port)
        if fmt == "amk" and mode == "split":
            msg = await USER_BOT.send_document(chat_id, document=io.BytesIO(text.encode()),
                                               filename=f"{name}.conf",
                                               caption="🇷🇺 Умный VPN · откройте файл в AmneziaWG для раздельных маршрутов.")
        elif fmt == "amk":
            key = vpn_key(mp, params, host, port or params["ListenPort"], text)
            if len(key) < 4000:  # больше не влезает в одно сообщение Telegram
                msg = await USER_BOT.send_message(chat_id, f"{MODES[mode]}\n<code>{key}</code>", parse_mode="HTML")
            else:
                msg = await USER_BOT.send_document(chat_id, document=io.BytesIO(text.encode()),
                                                   filename=f"{name}.conf",
                                                   caption=f"{MODES[mode]}: ключ слишком длинный — вот файл.")
        elif fmt == "amq":
            png = qr_png(text)
            if png:
                msg = await USER_BOT.send_photo(chat_id, photo=png, caption=MODES[mode])
            else:
                msg = await USER_BOT.send_document(chat_id, document=io.BytesIO(text.encode()),
                                                   filename=f"{name}.conf",
                                                   caption=f"{MODES[mode]} · для QR слишком длинно, откройте файл.")
        else:
            msg = await USER_BOT.send_document(chat_id, document=io.BytesIO(text.encode()),
                                               filename=f"{name}.conf", caption=MODES[mode])
        ids.append(msg.message_id)
    await USER_BOT.send_message(
        chat_id, ALL_MODES_HINT[fmt] + "\nЭто режимы — переключайтесь между ними прямо в приложении. "
                                       "Включайте только один за раз.",
        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton(
            "✅ Готово — убрать", callback_data="kdone:" + ",".join(map(str, ids)))]]))


# Видео-инструкции (лежат рядом с bot.py в videos/). После первой отправки Telegram отдаёт file_id —
# дальше шлём по нему, без повторной загрузки.
VIDEO_DIR = os.environ.get("VIDEO_DIR", os.path.join(os.path.dirname(os.path.abspath(__file__)), "videos"))
VIDEOS = {"ios": ("aspentiv-iphone.mp4", "🎬 Как подключить на iPhone"),
          "android": ("aspentiv-android.mp4", "🎬 Как подключить на Android")}


def no_video(uid):
    return bool(load_state()["users"].get(str(uid), {}).get("no_video"))


RECENT_VIDEO = {}  # chat -> (какое видео, когда) — не присылать одно и то же дважды подряд


async def maybe_video(chat_id, peer, which=None):
    """Видео-инструкция при «⬇️ Скачать»: по устройству конфига (или выбранному); один раз за пару минут."""
    which = which or {"ios": "ios", "android": "android"}.get(peer.get("os"))
    if not which or peer.get("kind") in ROUTER_KINDS or no_video(chat_id):
        return
    last = RECENT_VIDEO.get(chat_id)
    if last and last[0] == which and time.time() - last[1] < 120:
        return
    RECENT_VIDEO[chat_id] = (which, time.time())
    try:
        await send_guide_video(chat_id, which, auto=True)
    except Exception:
        log.exception("видео-инструкция не отправилась")


def video_button(which):
    return InlineKeyboardButton("🎬 Видео-инструкция", callback_data=f"vid:{which}")


async def send_guide_video(chat_id, which, auto=False):
    """auto — само после скачивания конфига: с кнопкой «больше не показывать»."""
    name, caption = VIDEOS[which]
    markup = InlineKeyboardMarkup([[InlineKeyboardButton("✅ Понял, больше не показывать", callback_data="vidno:")]]
                                  if auto else [[CLOSE_BUTTON]])
    path = os.path.join(VIDEO_DIR, name)
    size = os.path.getsize(path) if os.path.exists(path) else 0
    cached = load_state().get("video_ids", {}).get(which)
    # Видео заменили (другой размер файла) — загружаем заново, старый file_id не годится.
    cached = cached.get("id") if isinstance(cached, dict) and cached.get("size") == size else None
    if cached:
        try:
            await USER_BOT.send_video(chat_id, video=cached, caption=caption, reply_markup=markup)
            return True
        except Exception:
            pass  # file_id устарел — загрузим заново
    if not size:
        return False
    with open(path, "rb") as f:
        msg = await USER_BOT.send_video(chat_id, video=f, caption=caption, reply_markup=markup,
                                        width=720, height=1280, supports_streaming=True)
    async with lock:
        state = load_state()
        state.setdefault("video_ids", {})[which] = {"id": msg.video.file_id, "size": size}
        save_state(state)
    return True


async def deliver_tiktok(chat_id, peer):
    params = server_params(peer_iface(peer)[1])
    _, host, port = peer_variants(peer)[0]
    text = client_conf(peer, params, host, port, tiktok_android=True)
    await USER_BOT.send_document(
        chat_id, document=io.BytesIO(text.encode()), filename=f"{file_base(peer)[:8]}-tiktok.conf",
        caption=(
            "🎵 Только TikTok · AmneziaWG для Android\n"
            "Для обычного TikTok из Google Play (com.zhiliaoapp.musically). "
            "Остальные приложения идут напрямую. В режиме «Блокировать соединения без VPN» "
            "они могут потерять доступ к сети.\n\n"
            "1. Остановите TikTok в настройках Android.\n"
            "2. Отключите старый туннель. В AmneziaWG нажмите «+», добавьте этот файл и включите его.\n"
            "3. Откройте TikTok. Для других приложений вернитесь к прежнему туннелю.\n"
            "Ключ и срок те же. Регион ленты определяет TikTok."
        ), reply_markup=InlineKeyboardMarkup([[CLOSE_BUTTON]]))


async def deliver_peer(chat_id, peer, how):
    """how: file — файл; qr — QR-код; key — ключ для AmneziaVPN; ios — файл и QR; all — всё (роутеры)."""
    if how in ALL_MODES_HINT and peer.get("kind") not in ROUTER_KINDS:
        await deliver_all_modes(chat_id, peer, how)
        return
    await remember_smart_snapshot(peer)
    params = server_params(peer_iface(peer)[1])
    for filename, host, port in peer_variants(peer):
        text = client_conf(peer, params, host, port)
        file_msg = None
        if how in ("file", "ios", "all"):
            file_msg = await USER_BOT.send_document(chat_id, document=io.BytesIO(text.encode()), filename=filename,
                                                    caption=f"{filename} — {peer_status(peer)}",
                                                    reply_markup=InlineKeyboardMarkup([[CLOSE_BUTTON]]))
        if peer.get("kind") in ROUTER_KINDS:
            continue
        if how in ("qr", "ios"):
            png = qr_png(text)
            if png:
                # Файл и QR пришли вместе (iPhone) — одна кнопка под QR убирает оба.
                done = (InlineKeyboardButton("✅ Готово — убрать файл и QR", callback_data=f"kdone:{file_msg.message_id}")
                        if file_msg else CLOSE_BUTTON)
                rows = [[done]]
                if how == "ios" and peer.get("os") != "pc" and no_video(chat_id):
                    rows.insert(0, [video_button("ios")])
                await USER_BOT.send_photo(chat_id, photo=png, caption=f"QR-код: {filename}",
                                          reply_markup=InlineKeyboardMarkup(rows))
            elif how == "qr" and mode_of(peer) == "split":
                await USER_BOT.send_document(chat_id, document=io.BytesIO(text.encode()), filename=filename,
                                             caption="Для QR слишком длинно. Откройте этот файл в AmneziaWG.",
                                             reply_markup=InlineKeyboardMarkup([[CLOSE_BUTTON]]))
            elif how == "qr":
                await USER_BOT.send_message(chat_id, f"{filename}: в этом режиме конфиг слишком длинный для QR-кода — "
                                                     "возьмите ключ или файл.",
                                            reply_markup=InlineKeyboardMarkup([[CLOSE_BUTTON]]))
        if how == "key":
            key = vpn_key(peer, params, host, port or params["ListenPort"], text)
            # Кнопка «Скопировать» в Telegram вмещает только 256 символов, а ключ длиннее,
            # поэтому ключ — моноширинным текстом: одно нажатие на него копирует целиком.
            # Отдельным сообщением только ключ — его удобно скопировать целиком, без лишнего текста.
            key_msg = await USER_BOT.send_message(chat_id, f"<code>{key}</code>", parse_mode="HTML")
            await USER_BOT.send_message(chat_id, "👆 Нажмите на ключ — он скопируется.\n"
                                                 "Затем AmneziaVPN → «➕» → «Вставить ключ» → «Подключиться».",
                                        reply_markup=InlineKeyboardMarkup(
                                            ([[video_button("android")]] if no_video(chat_id) else []) + [[InlineKeyboardButton(
                                                "✅ Готово", callback_data=f"kdone:{key_msg.message_id}")]]))
    if peer.get("kind") in ROUTER_KINDS:
        await USER_BOT.send_message(chat_id, router_help(peer, params))



def router_requirements(target):
    if target == NEW_ROUTER and plain_routers():
        return ("Подходит роутер с VPN-клиентом WireGuard: Keenetic, TP-Link, Asus, Xiaomi, MikroTik, OpenWrt и другие. "
                "Проверьте, что в настройках роутера есть раздел «VPN-клиент» → «WireGuard».")
    return ("Подходят только роутеры с поддержкой AmneziaWG:\n"
            "• Keenetic с KeeneticOS 4.2 или новее;\n"
            "• роутеры с прошивкой OpenWrt и пакетом amneziawg.\n"
            "Обычный WireGuard (TP-Link, Asus, MikroTik, роутеры провайдеров) не подойдёт — подключение не заработает.")


def router_help(peer, params):
    if peer_iface(peer)[0] == ROUTER_IFACE:
        text = client_conf(peer, params, ENDPOINT_HOST)
        fields = dict(line.split(" = ", 1) for line in text.splitlines() if " = " in line)
        host, _, port = fields["Endpoint"].rpartition(":")
        return (
            f"📡 Настройка роутера для {title(peer)}\n\n"
            "1. Откройте настройки роутера → «VPN-клиент» (или «VPN», «Другие подключения») → «WireGuard».\n"
            f"2. Загрузите файл {file_base(peer)}.conf. Если роутер не умеет загружать файл, впишите поля вручную:\n\n"
            f"Закрытый ключ: {fields['PrivateKey']}\n"
            f"IP-адрес: {fields['Address']}\n"
            f"DNS: {fields['DNS']}\n"
            f"MTU: {fields['MTU']}\n"
            f"Открытый ключ узла: {fields['PublicKey']}\n"
            f"Адрес конечной точки: {host}\n"
            f"Порт: {port}\n"
            f"Разрешённые IP-адреса (скопируйте целиком):\n{fields['AllowedIPs']}\n\n"
            "Keepalive: 25\n"
            "Ключ PSK: оставьте пустым\n\n"
            "3. Сохраните и включите подключение, выберите его для выхода в интернет.\n"
            "4. Проверьте с любого устройства дома: на ipinfo.io должны быть Нидерланды.\n\n"
            "Один конфиг — один роутер. Торренты через VPN заблокированы."
        )
    asc = " ".join(params.get(k, "0") for k in ("Jc", "Jmin", "Jmax", "S1", "S2", "H1", "H2", "H3", "H4"))
    return (
        f"📡 Настройка роутера Keenetic для {title(peer)}\n\n"
        "1. Откройте my.keenetic.net → «Интернет» → «Другие подключения» → «WireGuard» → "
        f"«Загрузить из файла» и выберите файл {file_base(peer)}.conf.\n"
        "2. В настройках подключения включите «Использовать для выхода в интернет».\n"
        "3. Откройте my.keenetic.net/a (командная строка) и выполните по очереди, "
        "заменив Wireguard0 на имя вашего подключения, если оно другое:\n\n"
        f"interface Wireguard0 wireguard asc {asc}\n"
        "system configuration save\n\n"
        "4. Выключите и включите подключение. Проверьте с любого устройства дома: на ipinfo.io должны быть Нидерланды.\n\n"
        "OpenWrt: установите пакеты kmod-amneziawg, amneziawg-tools, luci-proto-amneziawg "
        "и импортируйте файл в «Network → Interfaces → Add new interface → AmneziaWG».\n\n"
        "Один конфиг — один роутер. Торренты через VPN заблокированы."
    )


def pay_text():
    # Файл читается при каждом нажатии: реквизиты можно менять без перезапуска бота.
    try:
        with open(PAY_FILE) as f:
            return f.read().strip()
    except FileNotFoundError:
        return "Реквизиты не указаны — напишите администратору."


def target_label(state, target):
    if target == "pro":
        return "подписка Pro"
    if target == TOPUP:
        return "пополнение баланса"
    if target == NEW:
        return "новый конфиг для себя"
    if target == NEW_ROUTER:
        return "новый конфиг для роутера (WireGuard)"
    if target == NEW_ROUTER_AWG:
        return "новый конфиг для роутера (AmneziaWG)"
    peer = state["peers"].get(target)
    return f"продление {title(peer)} ({peer_status(peer)})" if peer else "продление удалённого конфига"


async def request_access(user):
    """Отправляет администраторам запрос доступа (один раз)."""
    async with lock:
        state = load_state()
        u = get_user(state, user)
        first = "requested" not in u
        u.setdefault("requested", int(time.time()))
        save_state(state)
    if first:
        ref = u.get("ref")
        who = f"\n👥 Пригласил: {user_name(state, ref)} (ID {ref})" if ref else "\n👤 Без приглашения"
        for admin in ADMINS:
            try:
                await ADMIN_BOT.send_message(admin, f"🙋 Запрос доступа\n{u['name']}\nID {user.id}{who}",
                                             reply_markup=access_buttons(user.id))
            except Exception:
                log.exception("не удалось отправить запрос доступа админу %s", admin)


REF_ASK = ("👥 Пришлите ID друга, который вас пригласил, — одним числом.\n"
           f"Он есть у друга в «{BTN_BALANCE}».\n\n"
           "Никто не приглашал — нажмите кнопку ниже, и администратор рассмотрит запрос.")
REF_ASK_BUTTONS = InlineKeyboardMarkup([[InlineKeyboardButton("🙋 Меня никто не пригласил", callback_data="refskip:")]])


async def gate(update, ctx, state):
    """Пускает дальше, только если доступ открыт. Новичка сначала спрашивает, кто его пригласил,
    и только потом отправляет запрос администратору."""
    user = update.effective_user
    until = blocked_until(state, user.id)
    if until:
        await update.message.reply_text(blocked_text(until))
        return False
    if is_approved(state, user.id):
        return True
    u = state["users"].get(str(user.id), {})
    if not u.get("ref") and "requested" not in u and u.get("approved") is not False:
        ctx.user_data["await"] = "ref"
        await update.message.reply_text(REF_ASK, reply_markup=REF_ASK_BUTTONS)
        return False
    await request_access(user)
    await update.message.reply_text(closed_text(state, user.id))
    return False


def parse_ref(state, uid, text):
    """ID пригласившего из текста или ссылки; None — если такого клиента нет."""
    rid = re.sub(r"^ref_", "", (text or "").strip())
    if not rid.isdigit() or rid == str(uid) or rid not in state["users"]:
        return None
    if not is_approved(state, rid) and not is_admin(rid):
        return None
    return rid


async def start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    async with lock:
        state = load_state()
        u = get_user(state, update.effective_user)
        # Ссылка друга: t.me/бот?start=ref_ID — запоминаем, кто пригласил (только новичкам).
        arg = (ctx.args or [""])[0] if getattr(ctx, "args", None) else ""
        note = ""
        if arg.startswith("ref_"):
            me = str(update.effective_user.id)
            rid = parse_ref(state, me, arg)
            if arg == f"ref_{me}":
                note = "👥 Это ваша ссылка — отправьте её другу."
            elif u.get("ref"):
                note = f"👥 Вас уже пригласил {user_name(state, u['ref'])}."
            elif user_peers(state, me) or any(p["user"] == me for p in state["payments"].values()):
                note = "👥 Вы уже клиент — ссылка приглашения работает только для новых."
            elif rid:
                u["ref"] = rid
                note = f"👥 Вас пригласил {user_name(state, rid)}."
        save_state(state)
    if note:
        await update.message.reply_text(note)
    if not await gate(update, ctx, state):
        return
    mine = user_peers(state, update.effective_user.id)
    active = sum(1 for p in mine.values() if peer_active(p))
    await update.message.reply_text(
        f"Привет! Это AspentivVPN.\n{price_summary(state, update.effective_user.id)}\n\n"
        + (f"Ваших конфигов: {len(mine)}, активных: {active}. Подробнее — «{BTN_CABINET}»." if mine
           else f"🎁 Попробуйте бесплатно {TRIAL_DAYS} дня: «{BTN_BUY}» → «Попробовать бесплатно»."
           if trial_available(state, update.effective_user.id) and not pro_active(state, update.effective_user.id)
           else f"Чтобы подключиться, нажмите «{BTN_BUY}».")
        + birthday_hint(state, update.effective_user.id),
        reply_markup=KEYBOARD)
    if u.get("source", {}).get("status") == "new":
        await invite_source(update.effective_user.id, ctx)


async def ask_payment(message, ctx, target, state, query=None):
    """Выбор срока оплаты; с query — в том же сообщении (продление с экрана конфига, с кнопкой «Назад»).
    Если вариант один (роутер) — сразу реквизиты."""
    leave_ticket(ctx)
    uid = query.from_user.id if query else message.chat_id
    options = plans(state, target, uid)
    if len(options) == 1:
        await pay_screen(message, ctx, target, 1, state, query)
        return
    rows = []
    for m, days, price in options:
        save = saving(state, target, m, price)
        if not save and not pro_active(state, uid):
            save = m * PRICE - price
        rows.append([InlineKeyboardButton(f"💳 {months_text(m)} — {price} ₽" + (f" (выгода {save} ₽)" if save > 0 else ""),
                                          callback_data=f"per:{m}:{target}")])
    if target not in KIND_BY_TARGET:
        rows.append([back_button(target)])
    text = f"Оплата: {target_label(state, target)}.\nПодписка: {tier(state, uid)}. На какой срок?"
    if pro_active(state, uid):
        text += "\nВыгода указана относительно Free за тот же срок."
    else:
        text += "\nВыгода указана относительно помесячной оплаты."
        rows.append([InlineKeyboardButton("💎 Сравнить цены Free и Pro", callback_data="pro:view")])
    bal = balance(state, uid)
    if bal:
        text += f"\n\n💰 На балансе {bal} ₽ — можно оплатить с него."
    if query:
        await query.edit_message_text(text, reply_markup=InlineKeyboardMarkup(rows))
    else:
        await message.reply_text(text, reply_markup=InlineKeyboardMarkup(rows))


async def pay_screen(message, ctx, target, months, state, query=None):
    """Оплата выбранного срока — только с баланса: хватает — кнопка «Оплатить», нет — «Пополнить»
    (после пополнения конфиг оплатится сам)."""
    uid = query.from_user.id if query else message.chat_id
    months, days, price = plan(state, target, months, uid)
    warning = f"{router_requirements(target)}\n\n" if target in (NEW_ROUTER, NEW_ROUTER_AWG) else ""
    bal = balance(state, uid)
    text = f"Оплата: {target_label(state, target)} — {price} ₽ за {days} дней.\n\n{warning}💰 На балансе: {bal} ₽."
    saved = saving(state, target, months, price)
    if saved:
        text += f"\n💎 Pro −{PRO_DISCOUNT}% · на Free {price + saved} ₽. Экономия {saved} ₽."
    if target in KIND_BY_TARGET and bonus_available(state, uid):
        text += f"\n🎁 Дополнительно {PRO_BONUS} дней в подарок."
    rows = []
    if bal >= price:
        rows.append([InlineKeyboardButton(f"✅ Оплатить {price} ₽ с баланса", callback_data=f"bal:{months}-{price}:{target}")])
    else:
        text += (f"\nНа балансе недостаточно средств. Чтобы пополнить, нажмите «Пополнить» — "
                 "после пополнения конфиг оплатится сам.")
        if saved:
            text += " Если Pro закончится до зачисления, деньги останутся на балансе."
        rows.append([InlineKeyboardButton("➕ Пополнить", callback_data=f"topb:{months}-{price}:{target}")])
    if len(plans(state, target, uid)) > 1:
        rows.append([InlineKeyboardButton("⬅️ Другой срок", callback_data=f"pln:{target}")])
    elif target not in KIND_BY_TARGET:
        rows.append([back_button(target)])
    if query:
        await query.edit_message_text(text, reply_markup=InlineKeyboardMarkup(rows))
    else:
        await message.reply_text(text, reply_markup=InlineKeyboardMarkup(rows))


def debit(state, uid, target, price, days, saved=0, bonus=0):
    state["users"][str(uid)]["balance"] -= price
    pid = str(state["next_payment"])
    state["next_payment"] += 1
    state["payments"][pid] = {"user": str(uid), "target": target, "status": "approved", "via": "balance",
                              "price": price, "days": days, "created": int(time.time()),
                              "pro_saved": saved, "bonus_days": bonus}
    return pid


async def buy_with_balance(uid, target, months, quoted=None):
    """Цена проверяется при списании, в том числе после отложенного пополнения."""
    async with lock:
        with state_db() as db:
            state = load_state_from_db(db)
            if blocked_until(state, uid) or not is_approved(state, uid):
                return False, "Покупка недоступна. Средства остались на балансе."
            u = state["users"].setdefault(str(uid), {"name": str(uid)})
            new = target in KIND_BY_TARGET
            if not new and target not in user_peers(state, uid):
                return False, "Конфиг не найден."
            if new and len(user_peers(state, uid)) >= MAX_PEERS and not is_admin(uid):
                return False, "Достигнут лимит конфигов. Средства остались на балансе."
            term, days, price = plan(state, target, int(months), uid)
            if term != int(months) or (quoted is not None and price > quoted):
                return False, "Цена изменилась. Средства остались на балансе. Выберите срок заново."
            if u.get("balance", 0) < price:
                return False, f"На балансе {u.get('balance', 0)} ₽ — не хватает на {price} ₽."
            saved = saving(state, target, term, price)
            bonus = PRO_BONUS if new and bonus_available(state, uid) else 0
            old_state = json.loads(json.dumps(state))
            if bonus:
                u["pro_used"] += 1
            pid = debit(state, uid, target, price, days, saved, bonus)
            peer = grant_in_state(state, uid, target, days + bonus, True)
            apply_or_rollback(state, old_state)
            save_state_in_db(db, state)
    result = await deliver_grant(int(uid), target, peer, True)
    for admin in ADMINS:
        try:
            await ADMIN_BOT.send_message(admin, f"💰 Оплата с баланса №{pid} — {price} ₽\n{u['name']}\nID {uid}\n"
                                                f"За: {target_label(state, target)} на {days} дней\n{result}")
        except Exception:
            pass
    text = f"💰 Оплачено с баланса: {price} ₽. Осталось {u['balance']} ₽."
    if saved:
        text += f"\n💎 Сэкономили {saved} ₽ по сравнению с Free."
    if bonus:
        text += f"\n🎁 Добавлено {bonus} бесплатных дней."
    return True, text


async def pay_from_balance(query, ctx, target, months, quoted=None):
    """Кнопка «Оплатить с баланса» — сразу, без проверки администратором."""
    ok, text = await buy_with_balance(query.from_user.id, target, months, quoted)
    if not ok and "не хватает" in text:
        text += f" Пополнить: «{BTN_BALANCE}»."
    await query.edit_message_text(text)


# ---------- баланс и приглашения ----------

def bonus_available(state, uid):
    u = state["users"].get(str(uid), {})
    return (pro_active(state, uid) and not u.get("pro_gift_only") and u.get("pro_used", 0) < MAX_PEERS
            and len(user_peers(state, uid)) < MAX_PEERS)


def bonus_token(state, uid):
    u = state["users"][str(uid)]
    return f"{u['pro_until']}-{u['pro_used']}"


def pro_screen(state, uid, confirm=False):
    u = state["users"].get(str(uid), {})
    active = pro_active(state, uid)
    bal = balance(state, uid)
    lines = [f"Подписка: {tier(state, uid)}", f"Баланс: {bal} ₽", "",
             "Free · 0 ₽ — обычные цены на конфиги.",
             f"💎 Pro · {PRO_PRICE} ₽ за 3 месяца ({PRO_DAYS} дней)",
             f"−{PRO_DISCOUNT}% на покупку и продление всех конфигов. Цены округляются до целого рубля.",
             f"🎁 При покупке Pro по {PRO_BONUS} дней каждому конфигу, включая роутеры. Действующие продлим, "
             "истёкшие включим с момента оплаты. Для нового можно взять подарок сразу или вместе с покупкой.",
             f"До {MAX_PEERS} подарков за период. Удаление конфига лимит не восстанавливает.",
             "Без автосписаний. После Pro снова действует Free.", "", "Free → Pro · экономия за тот же срок"]
    for label, base in (("1 месяц", PRICE), ("3 месяца", PRICE3), ("1 год", PRICE12), ("Роутер на месяц", ROUTER_PRICE)):
        price = pro_price(base)
        lines.append(f"{label}: {base} → {price} ₽ · {base - price} ₽")
    net = PRICE12 - pro_price(PRICE12) - PRO_PRICE
    if net > 0:
        lines += ["", f"Год VPN и один период Pro вместе — {pro_price(PRICE12) + PRO_PRICE} ₽. "
                  f"Экономия с учётом платы за Pro — {net} ₽."]
    payments = [p for p in state["payments"].values() if p["user"] == str(uid) and p["status"] == "approved"]
    saved = sum(p.get("pro_saved", 0) for p in payments)
    fees = sum(p["price"] for p in payments if p.get("target") == "pro")
    if fees or saved:
        lines += ["", f"За всё время скидки составили {saved} ₽, за Pro уплачено {fees} ₽.",
                  f"Чистая экономия: {saved - fees} ₽." if saved >= fees else
                  f"До окупаемости осталось получить скидок на {fees - saved} ₽."]
    rows = []
    if active and u.get("pro_gift_only"):
        lines.append("Сейчас действует подарочный Pro. Бонус за покупку Pro в него не входит.")
    elif active:
        lines.append(f"Подарков выдано: {u['pro_used']} из {MAX_PEERS}. Сроки конфигов — /configs.")
    elif bal < PRO_PRICE:
        amount = max(TOPUP_MIN, PRO_PRICE - bal)
        lines += ["", f"Для Pro не хватает {PRO_PRICE - bal} ₽."]
        if amount > PRO_PRICE - bal:
            lines.append(f"Минимальное пополнение — {amount} ₽. После покупки Pro на балансе останется "
                         f"{bal + amount - PRO_PRICE} ₽.")
        lines.append("После пополнения вернитесь в /pro для подтверждения.")
        rows.append([InlineKeyboardButton(f"➕ Пополнить на {amount} ₽", callback_data="pro:fund")])
    elif confirm:
        lines += ["", f"Списать {PRO_PRICE} ₽ с баланса? Сейчас конфигов: {len(user_peers(state, uid))}. "
                  f"Каждому добавим {PRO_BONUS} дней."]
        rows.append([InlineKeyboardButton(f"✅ Оплатить Pro · {PRO_PRICE} ₽",
                                          callback_data=f"pro:pay:{u.get('pro_until', 0)}")])
        rows.append([InlineKeyboardButton("Отмена", callback_data="pro:view")])
    else:
        rows.append([InlineKeyboardButton(f"💎 Подключить Pro · {PRO_PRICE} ₽", callback_data="pro:confirm")])
    if len(user_peers(state, uid)) < MAX_PEERS:
        rows.append([InlineKeyboardButton("📱 Выбрать конфиг", callback_data="menu:root")])
    return "\n".join(lines), InlineKeyboardMarkup(rows)


async def pro_cmd(update, ctx):
    state = load_state()
    if not await gate(update, ctx, state):
        return
    text, buttons = pro_screen(state, update.effective_user.id)
    await update.message.reply_text(text, reply_markup=buttons)


async def change_pro(uid, arg):
    """Однократная оплата периода или выдача нового конфига по конкретной кнопке."""
    async with lock:
        with state_db() as db:
            state = load_state_from_db(db)
            if blocked_until(state, uid) or not is_approved(state, uid):
                return "Покупка недоступна.", None
            u = state["users"].setdefault(str(uid), {"name": str(uid)})
            old_state = json.loads(json.dumps(state))
            now = int(time.time())
            if arg.startswith("pay:"):
                if arg != f"pay:{u.get('pro_until', 0)}" or pro_active(state, uid):
                    return "Эта кнопка устарела. Повторного списания нет.", None
                if balance(state, uid) < PRO_PRICE:
                    return "Недостаточно средств.", None
                mine = user_peers(state, uid)
                u.update(pro_until=now + PRO_DAYS * DAY, pro_used=len(mine), pro_notified=False, pro_gift_only=False)
                debit(state, uid, "pro", PRO_PRICE, PRO_DAYS, bonus=len(mine) * PRO_BONUS)
                for peer in mine.values():
                    peer.update(until=max(peer["until"], now) + PRO_BONUS * DAY, warned=0, paid=True)
                if mine:
                    apply_or_rollback(state, old_state)
                save_state_in_db(db, state)
                return (f"✅ Подключили Pro за {PRO_PRICE} ₽. Конфигов продлено на {PRO_BONUS} дней: {len(mine)}.", None)
            _, token, guide = arg.split(":", 2)
            if (guide not in (*OS_NAMES, "router-awg") or not bonus_available(state, uid)
                    or token != bonus_token(state, uid)):
                return "Подарок по этой кнопке недоступен. Проверьте /configs.", None
            if guide in OS_NAMES:
                u["os"] = guide
            kind = "device" if guide in OS_NAMES else "router-awg"
            _, peer = create_peer(state, uid, now + PRO_BONUS * DAY, kind)
            u["pro_used"] += 1
            apply_or_rollback(state, old_state)
            save_state_in_db(db, state)
        return f"🎁 {title(peer)} бесплатно до {fmt_date(peer['until'])}.", peer


async def pro_button(query, ctx, arg):
    uid = query.from_user.id
    state = load_state()
    if not is_approved(state, uid):
        await query.edit_message_text(closed_text(state, uid))
        return
    leave_ticket(ctx)
    ctx.user_data.pop("pay_then", None)
    if arg == "fund" and balance(state, uid) < PRO_PRICE and not pro_active(state, uid):
        await topup_screen(query.message, ctx, max(TOPUP_MIN, PRO_PRICE - balance(state, uid)), query)
        return
    notice, peer = "", None
    if arg.startswith("pay:") or (arg.startswith("gift:") and arg.count(":") == 2):
        try:
            notice, peer = await change_pro(uid, arg)
        except Exception:
            log.exception("не удалось применить Pro для %s", uid)
            await query.edit_message_text("Не удалось обновить конфиги. Проверьте баланс в /pro и напишите в поддержку.")
            return
        state = load_state()
        if notice.startswith("✅"):
            await notify_admins(f"💎 {user_name(state, uid)} · ID {uid}\n{notice}")
    text, buttons = pro_screen(state, uid, arg == "confirm")
    await query.edit_message_text((notice + "\n\n" if notice else "") + text, reply_markup=buttons)
    if peer:
        await send_peer(uid, peer)


def balance_screen(state, uid):
    u = state["users"].get(str(uid), {})
    n = u.get("ref_count", 0)
    try:
        link = f"https://t.me/{USER_BOT.username}?start=ref_{uid}"
    except Exception:  # бот ещё не знает своё имя
        link = ""
    text = (f"💰 Баланс: {u.get('balance', 0)} ₽\n"
            f"Пополнение — от {TOPUP_MIN} ₽, с баланса можно оплатить конфиги и Pro.\n\n"
            f"👥 Пригласите {REF_NEED} друзей — получите {REF_DAYS} дней бесплатно. Друг считается, "
            f"когда оплатит VPN.\nОплатили: {n % REF_NEED}/{REF_NEED} (всего друзей: {n}).\n\n"
            f"Ваш ID: <code>{uid}</code>" + (f"\nСсылка для друга: {link}" if link else ""))
    rows = [[InlineKeyboardButton("➕ Пополнить баланс", callback_data="top:")],
            [InlineKeyboardButton(BTN_PRO, callback_data="pro:view")]]
    if not u.get("ref") and not any(p["user"] == str(uid) and p["status"] == "approved"
                                    for p in state["payments"].values()):
        rows.append([InlineKeyboardButton("✏️ Меня пригласил друг", callback_data="refset:")])
    return text, InlineKeyboardMarkup(rows)


async def balance_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    state = load_state()
    if not await gate(update, ctx, state):
        return
    text, buttons = balance_screen(state, update.effective_user.id)
    await update.message.reply_text(text, parse_mode="HTML", reply_markup=buttons,
                                    link_preview_options=LinkPreviewOptions(is_disabled=True))


TOPUP_AMOUNTS = sorted({150, PRO_PRICE, 300, 500, 1000})


async def topup_screen(message, ctx, amount, query=None, then=None, manual=False):
    """Реквизиты для пополнения. then — (за что, месяцев, цена): после пополнения бот сам оплатит это с баланса."""
    ctx.user_data["pay_for"] = TOPUP
    ctx.user_data["pay_amount"] = amount
    then = then or ctx.user_data.get("pay_then")
    if then:
        ctx.user_data["pay_then"] = then
    ctx.user_data.pop("await", None)
    after = f"\n\nПосле пополнения бот сам оплатит: {target_label(load_state(), then[0])}." if then else ""
    if ck_on() and not manual:
        names = {"sbp": "🏦 Оплатить по СБП", "card": "💳 Оплатить картой", "sberPay": "💳 SberPay"}
        rows = [[InlineKeyboardButton(names.get(t, f"💳 {t}"), callback_data=f"ckp:{t}:{amount}")]
                for t in CK_PAYTYPES]
        if STARS_ON:
            rows.append([InlineKeyboardButton(f"⭐️ Звёздами — {stars_for(amount)} ⭐️ (−{STARS_DISCOUNT:g}%)",
                                              callback_data=f"stp:{amount}")])
        if os.path.exists(PAY_FILE):
            rows.append([InlineKeyboardButton("📷 Перевод со скриншотом", callback_data=f"ckm:{amount}")])
        rows.append([InlineKeyboardButton("⬅️ Другая сумма", callback_data="top:")])
        text = (f"➕ Пополнение баланса на {amount} ₽.\n\nВыберите способ оплаты — "
                f"деньги зачислятся автоматически, через минуту после оплаты.{after}")
        markup = InlineKeyboardMarkup(rows)
    else:
        # Номер для перевода не показываем сразу: клиент запрашивает, админ одобряет — тогда бот присылает реквизиты.
        ctx.user_data.pop("pay_for", None)
        text = (f"➕ Пополнение баланса на {amount} ₽ переводом по СБП.\n\nНажмите «Запросить реквизиты» — "
                f"администратор подтвердит запрос, и бот пришлёт номер для перевода.{after}")
        rows = [[InlineKeyboardButton("📲 Запросить реквизиты", callback_data=f"rqp:{amount}")],
                [InlineKeyboardButton("⬅️ Другая сумма", callback_data="top:")]]
        if STARS_ON and not manual and not os.path.exists(PAY_FILE):
            rows[0] = [InlineKeyboardButton(f"⭐️ Оплатить {stars_for(amount)} ⭐️", callback_data=f"stp:{amount}")]
            text = (f"➕ Пополнение баланса на {amount} ₽.\n\nОплатите звёздами Telegram — "
                    f"{stars_for(amount)} ⭐️, баланс пополнится сразу.{after}")
        elif STARS_ON and not manual:
            text += (f"\n\nИли оплатите звёздами Telegram — {stars_for(amount)} ⭐️, на {STARS_DISCOUNT:g}% дешевле, "
                     "баланс пополнится сразу.")
            rows.insert(0, [InlineKeyboardButton(f"⭐️ Звёздами — {stars_for(amount)} ⭐️ (−{STARS_DISCOUNT:g}%)",
                                                 callback_data=f"stp:{amount}")])
        markup = InlineKeyboardMarkup(rows)
    if query:
        await query.edit_message_text(text, reply_markup=markup)
    else:
        await message.reply_text(text, reply_markup=markup)


# ---------- Telegram Stars ----------

def star_rub():
    """Сколько рублей баланса даёт одна звезда: как в тарифе на месяц."""
    return STAR_RUB if STAR_RUB > 0 else STAR_PRICE / (1 - STARS_DISCOUNT / 100)


def stars_for(amount):
    """Сколько звёзд за пополнение на amount ₽ (округляем вверх)."""
    return max(1, -int(-round(amount / star_rub(), 4) // 1))


async def stars_invoice(bot, uid, amount, then):
    # payload: t:сумма:месяцев:за что — по нему после оплаты зачисляем и, если нужно, покупаем
    months, target = (then[1], then[0]) if then else (0, "")
    if then and len(then) > 2:
        months = f"{months}-{then[2]}"
    stars = stars_for(amount)  # число звёзд фиксируем в счёте: курс может поменяться до оплаты
    await bot.send_invoice(
        chat_id=uid, title=f"Пополнение баланса на {amount} ₽",
        description="Сервис aspentiv VPN: пополнение баланса для покупки и продления подписки.",
        payload=f"t:{amount}:{stars}:{months}:{target}", currency="XTR",
        prices=[LabeledPrice(f"Пополнение на {amount} ₽", stars)])
    await stars_shop_hint(bot, uid)


async def stars_shop_hint(bot, uid):
    if STARS_SHOP:
        await bot.send_message(
            uid, f"Нет звёзд? Их можно купить в @{STARS_SHOP} за рубли, затем вернуться и нажать «Заплатить» в счёте выше.",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⭐️ Купить звёзды",
                                                                     url=f"https://t.me/{STARS_SHOP}")]]))


def parse_stars_payload(payload):
    """t:сумма:звёзд:мес:за что — пополнение баланса. -> (рублей на баланс, then, звёзд)"""
    kind, _, rest = (payload or "").partition(":")
    amount, _, rest = rest.partition(":")
    months, _, target = rest.partition(":")
    if kind != "t" or not amount.isdigit() or not months.isdigit():
        return None
    # t:сумма:звёзд:мес:за что (звёзд — сколько выставили в счёте)
    stars = months
    months, _, target = target.partition(":")
    months, sep, quote = months.partition("-")
    if not months.isdigit() or (sep and not quote.isdigit()) or int(amount) < TOPUP_MIN:
        return None
    then = (target, int(months), int(quote)) if sep else (target, int(months))
    return int(amount), then if target else None, int(stars)


async def on_precheckout(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.pre_checkout_query
    parsed = parse_stars_payload(q.invoice_payload)
    ok = bool(parsed) and q.currency == "XTR" and q.total_amount == parsed[2] \
        and not blocked_until(load_state(), q.from_user.id)
    await q.answer(ok=ok, error_message=None if ok else "Оплата сейчас недоступна, напишите в поддержку.")


async def on_stars_paid(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    pay = update.message.successful_payment
    uid = update.effective_user.id
    parsed = parse_stars_payload(pay.invoice_payload)
    if not parsed:
        return
    amount, then, _ = parsed
    async with lock:
        state = load_state()
        if pay.telegram_payment_charge_id in state["stars"]:
            return
        state["stars"][pay.telegram_payment_charge_id] = {"user": str(uid), "amount": amount,
                                                          "stars": pay.total_amount, "at": time.time()}
        u = state["users"].setdefault(str(uid), {"name": update.effective_user.full_name or str(uid)})
        u["balance"] = u.get("balance", 0) + amount
        save_state(state)
    banned = full_banned(state, uid)
    if not banned:
        await update.message.reply_text(f"💰 Оплата получена, баланс пополнен на {amount} ₽. Теперь {u['balance']} ₽.",
                                        reply_markup=KEYBOARD)
    extra = "\nПолный бан. Платёж учтён без покупки." if banned else ""
    if then and not banned:
        ok, text = await buy_with_balance(uid, *then)
        extra = f"\n{text}"
        await update.message.reply_text(text)
    for admin in ADMINS:
        try:
            await ADMIN_BOT.send_message(admin, f"⭐️ Звёзды: +{amount} ₽ ({pay.total_amount} ⭐️) — "
                                                f"{u.get('name', uid)} (ID {uid}).{extra}\n"
                                                f"Возврат: /refund {uid} {pay.telegram_payment_charge_id}")
        except Exception:
            pass


async def admin_refund(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """/refund ID charge_id — вернуть звёзды клиенту и списать сумму с его баланса."""
    if len(ctx.args or []) != 2 or not ctx.args[0].isdigit():
        await update.message.reply_text("Формат: /refund ID_клиента charge_id (есть в уведомлении об оплате).")
        return
    uid, charge = ctx.args
    p = load_state()["stars"].get(charge)
    if not p or p["user"] != uid or p.get("refunded"):
        await update.message.reply_text("Такой оплаты звёздами нет или она уже возвращена.")
        return
    try:
        await USER_BOT.refund_star_payment(int(uid), charge)
    except Exception as e:
        await update.message.reply_text(f"Telegram не принял возврат: {e}")
        return
    async with lock:
        state = load_state()
        state["stars"][charge]["refunded"] = time.time()
        u = state["users"].setdefault(uid, {"name": uid})
        u["balance"] = u.get("balance", 0) - p["amount"]
        save_state(state)
    await update.message.reply_text(f"↩️ Вернул {p['stars']} ⭐️, с баланса списано {p['amount']} ₽ "
                                    f"(теперь {u['balance']} ₽).")


# ---------- Ckassa: автоматическое пополнение ----------

def ck_on():
    return bool(CK_TOKEN and CK_KEY and CK_SERVICE)


async def ck_call(method, body):
    """POST в Shop API Ckassa (BasicAuth shopToken:secKey). Возвращает JSON; ошибка API — исключение."""
    import httpx
    auth = base64.b64encode(f"{CK_TOKEN}:{CK_KEY}".encode()).decode()
    async with httpx.AsyncClient(timeout=60) as client:
        r = await client.post(f"{CK_URL}/{method}", json=body,
                              headers={"Authorization": f"Basic {auth}", "Content-Type": "application/json"})
    try:
        data = r.json()
    except ValueError:
        data = {}
    if r.status_code != 200 or not isinstance(data, dict) or data.get("code") and not data.get("state"):
        raise RuntimeError(f"Ckassa {method}: HTTP {r.status_code} {str(data or r.text)[:300]}")
    return data


async def ck_create(uid, amount, pay_type, then):
    """Создать платёж на amount ₽ и вернуть ссылку на оплату."""
    async with lock:
        state = load_state()
        order = state["next_ck"]
        state["next_ck"] = order + 1
        save_state(state)
    body = {"serviceCode": CK_SERVICE, "amount": str(amount * 100), "comission": "0",
            "properties": [{"name": CK_PROP, "value": str(order)}],
            "orderBestBefore": int(time.time() + CK_TTL)}
    if pay_type != "card":
        body["payType"] = pay_type
    data = await ck_call("do/payment/anonymous", body)
    num, url = str(data.get("regPayNum") or ""), data.get("payUrl")
    if not num or not url:
        raise RuntimeError(f"Ckassa: нет номера платежа или ссылки: {str(data)[:300]}")
    async with lock:
        state = load_state()
        state["ckassa"][num] = {"user": str(uid), "amount": amount, "then": then, "order": order,
                                "created": time.time(), "status": "wait"}
        save_state(state)
    return num, url


async def ck_credit(num):
    """Платёж num оплачен: зачислить на баланс один раз, затем оплатить «then», если было."""
    async with lock:
        with state_db() as db:
            state = load_state_from_db(db)
            p = state["ckassa"].get(num)
            if not p or p["status"] != "wait":
                return
            p["status"] = "done"
            p["paid"] = time.time()
            u = state["users"].setdefault(p["user"], {"name": p["user"]})
            u["balance"] = u.get("balance", 0) + p["amount"]
            save_state_in_db(db, state)
    uid = int(p["user"])
    try:
        await USER_BOT.send_message(uid, f"💰 Оплата получена, баланс пополнен на {p['amount']} ₽. "
                                         f"Теперь {u['balance']} ₽.", reply_markup=KEYBOARD)
    except Exception:
        pass
    extra = ""
    if p.get("then"):
        ok, text = await buy_with_balance(uid, *p["then"])
        extra = f"\n{text}"
        try:
            await USER_BOT.send_message(uid, text)
        except Exception:
            pass
    for admin in ADMINS:
        try:
            await ADMIN_BOT.send_message(admin, f"💳 Ckassa: +{p['amount']} ₽ — {u.get('name', uid)} (ID {uid}), "
                                                f"платёж {num}.{extra}")
        except Exception:
            pass


async def ck_check(num):
    """Спросить у Ckassa статус платежа; оплачен — зачислить. Возвращает статус."""
    data = await ck_call("check/payment/state", {"regPayNum": num})
    st = str(data.get("state", "")).lower()
    if st in CK_PAID:
        await ck_credit(num)
    elif st in CK_FAILED:
        async with lock:
            state = load_state()
            p = state["ckassa"].get(num)
            if p and p["status"] == "wait":
                p["status"] = "failed"
                save_state(state)
    return st


async def ckassa_loop():
    """Каждые 30 с проверяем неоплаченные платежи (не нужен свой HTTPS-сервер для уведомлений)."""
    while True:
        await asyncio.sleep(30)
        if not ck_on():
            continue
        try:
            state = load_state()
            now = time.time()
            for num, p in list(state["ckassa"].items()):
                if p["status"] != "wait":
                    continue
                age = now - p["created"]
                if age > CK_TTL + 3600:
                    async with lock:
                        st = load_state()
                        if st["ckassa"].get(num, {}).get("status") == "wait":
                            st["ckassa"][num]["status"] = "expired"
                            save_state(st)
                    continue
                # первые 2 часа — каждые 30 с, потом раз в 5 минут
                if age > 7200 and int(now // 30) % 10:
                    continue
                try:
                    await ck_check(num)
                except Exception as e:
                    logging.warning("Ckassa %s: %s", num, e)
            # старые записи чистим через 30 дней
            if any(now - p["created"] > 30 * 86400 for p in state["ckassa"].values()):
                async with lock:
                    st = load_state()
                    st["ckassa"] = {k: v for k, v in st["ckassa"].items() if now - v["created"] <= 30 * 86400}
                    save_state(st)
        except Exception as e:
            await report_error("Проверка оплат Ckassa", e)


async def request_requisites(uid, amount, then=None):
    """Клиент просит реквизиты для перевода: админу — запрос с кнопками. -> (отправлен ли, текст для клиента)."""
    async with lock:
        state = load_state()
        if any(r["user"] == str(uid) and r["status"] == "pending" and time.time() - r["created"] < 6 * 3600
               for r in state["pay_req"].values()):
            return False, "⏳ Запрос реквизитов уже отправлен — дождитесь ответа администратора."
        rid = str(state["next_pay_req"])
        state["next_pay_req"] += 1
        state["pay_req"][rid] = {"user": str(uid), "amount": amount, "then": list(then) if then else None,
                                 "status": "pending", "created": time.time()}
        save_state(state)
        name = user_name(state, uid)
    for admin in ADMINS:
        try:
            await ADMIN_BOT.send_message(
                admin, f"📲 Запрос реквизитов №{rid}\n{name} · ID {uid}\nПополнение на {amount} ₽"
                       + (f"\nЗатем: {target_label(state, then[0])}" if then else ""),
                reply_markup=InlineKeyboardMarkup([[
                    InlineKeyboardButton("✅ Показать реквизиты", callback_data=f"prq:ok:{rid}"),
                    InlineKeyboardButton("❌ Отказать", callback_data=f"prq:no:{rid}")]]))
        except Exception:
            pass
    return True, (f"⏳ Запрос на пополнение {amount} ₽ отправлен. Как только администратор "
                  "подтвердит, бот пришлёт реквизиты для перевода.")


async def referral_credit(uid):
    """Друг (uid) впервые оплатил VPN: засчитываем пригласившему; за каждых REF_NEED — подарок."""
    async with lock:
        state = load_state()
        u = state["users"].get(str(uid), {})
        rid = u.get("ref")
        if not rid or u.get("ref_counted") or rid not in state["users"] or full_banned(state, rid):
            return
        u["ref_counted"] = int(time.time())
        r = state["users"][rid]
        r["ref_count"] = r.get("ref_count", 0) + 1
        n = r["ref_count"]
        gift = ""
        if n % REF_NEED == 0:
            old_state = json.loads(json.dumps(state))
            mine = [(k, p) for k, p in user_peers(state, rid).items() if p.get("kind") not in ROUTER_KINDS]
            # Подарок — к конфигу, который кончается раньше всех; нет конфигов — на баланс.
            if mine:
                pub, peer = min(mine, key=lambda kv: kv[1]["until"] if peer_active(kv[1]) else float("inf"))
                peer["until"] = max(peer["until"], time.time()) + REF_DAYS * DAY
                peer["warned"] = 0
                apply_or_rollback(state, old_state)
                gift = f"🎁 Подарок: {title(peer)} продлён на {REF_DAYS} дней, до {fmt_date(peer['until'])}."
            else:
                r["balance"] = r.get("balance", 0) + PRICE
                gift = f"🎁 Подарок: {PRICE} ₽ на баланс — это месяц VPN."
        save_state(state)
    left = REF_NEED - n % REF_NEED
    text = (f"👥 Ваш друг {u.get('name', uid)} оплатил VPN — засчитан ({n % REF_NEED or REF_NEED}/{REF_NEED}).\n"
            + (gift if gift else f"Ещё {left} — и {REF_DAYS} дней бесплатно."))
    try:
        await USER_BOT.send_message(int(rid), text, reply_markup=KEYBOARD)
    except Exception:
        pass
    if gift:
        for admin in ADMINS:
            try:
                await ADMIN_BOT.send_message(admin, f"👥 {user_name(state, rid)} (ID {rid}) пригласил {n} друзей. {gift}")
            except Exception:
                pass


async def buy(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    state = load_state()
    if not await gate(update, ctx, state):
        return
    if len(user_peers(state, update.effective_user.id)) >= MAX_PEERS and not is_admin(update.effective_user.id):
        await update.message.reply_text(
            f"У вас уже {MAX_PEERS} конфигов — это максимум. Продлите или удалите ненужный в «{BTN_LIST}». Подписка Free / Pro — /pro.")
        return
    text, buttons = root_menu(state, update.effective_user.id)
    await update.message.reply_text(text, reply_markup=buttons)


def trial_available(state, uid):
    return TRIAL_DAYS > 0 and not state["users"].get(str(uid), {}).get("trial_used")


def root_menu(state, uid):
    """Первый экран покупки; новым клиентам — с кнопкой пробного периода."""
    text, buttons = buy_menu(state, uid)["root"]
    if pro_active(state, uid):
        if bonus_available(state, uid):
            text += f"\n🎁 Выберите устройство или роутер, чтобы получить {PRO_BONUS} дней бесплатно."
        return text, buttons
    if not trial_available(state, uid):
        return text, buttons
    trial = [InlineKeyboardButton(f"🎁 Попробовать бесплатно {TRIAL_DAYS} дня", callback_data="trial:start")]
    return (f"{text}\n\n🎁 Новым клиентам — {TRIAL_DAYS} дня бесплатно на одно устройство. "
            "Понравится — продлите этот же конфиг, переустанавливать ничего не нужно.",
            InlineKeyboardMarkup([trial, *buttons.inline_keyboard]))


async def start_trial(query, ctx):
    user = query.from_user
    async with lock:
        state = load_state()
        u = get_user(state, user)
        if not is_approved(state, user.id):
            save_state(state)
            await query.edit_message_text(closed_text(state, user.id))
            return
        if pro_active(state, user.id) or (len(user_peers(state, user.id)) >= MAX_PEERS and not is_admin(user.id)):
            await query.edit_message_text("Пробный период недоступен. Проверьте конфиги в /configs и подписку в /pro.")
            return
        if not trial_available(state, user.id):
            await query.edit_message_text("Пробный период уже использован. Чтобы продолжить — оплатите конфиг.")
            return
        old_state = json.loads(json.dumps(state))
        pub, peer = create_peer(state, user.id, time.time() + TRIAL_DAYS * DAY)
        peer["trial"] = True
        peer["warned"] = 1  # напоминание «за 3 дня» для пробного не нужно
        u["trial_used"] = int(time.time())
        apply_or_rollback(state, old_state)
        save_state(state)

    await query.edit_message_reply_markup(reply_markup=None)
    await USER_BOT.send_message(
        user.id, f"🎁 Пробный период до {fmt_date(peer['until'])}.\n"
                 f"Понравится — «{BTN_LIST}» → «🔄 Продлить», этот же конфиг продолжит работать.",
        reply_markup=KEYBOARD)
    await send_peer(user.id, peer)
    for admin in ADMINS:
        try:
            await ADMIN_BOT.send_message(admin, f"🎁 Пробный период: {u['name']}, ID {user.id}, "
                                                f"{title(peer)} до {fmt_date(peer['until'])}")
        except Exception:
            pass


def op_picker(prefix, suffix=""):
    """Выбор оператора; кнопка шлёт «prefix:код[suffix]»."""
    codes = list(OPERATORS)
    rows = [[InlineKeyboardButton(OPERATORS[c], callback_data=f"{prefix}:{c}{suffix}") for c in codes[i:i + 2]]
            for i in range(0, len(codes), 2)]
    return InlineKeyboardMarkup(rows)


OP_QUESTION = ("📶 Какой у вас мобильный оператор?\n\n"
               "Конфиг подстроится под его сеть: так меньше обрывов и быстрее подключение. "
               "Дома по Wi-Fi он тоже будет работать. Если мобильным интернетом не пользуетесь — "
               "выберите «Только Wi-Fi».")


async def remember_os(user, os_):
    async with lock:
        state = load_state()
        get_user(state, user)["os"] = os_
        save_state(state)
    return state


async def remember_op(user, op):
    async with lock:
        state = load_state()
        get_user(state, user)["op"] = op
        save_state(state)
    return state


def buy_menu(state, uid):
    month, _, year = (p for _, _, p in plans(state, NEW, uid))
    router = price_for(state, NEW_ROUTER_AWG, uid)

    def screen(guide, target, price, back):
        rows = []
        if bonus_available(state, uid):
            rows.append([InlineKeyboardButton(f"🎁 Получить на {PRO_BONUS} дней за 0 ₽",
                                              callback_data=f"pro:gift:{bonus_token(state, uid)}:{guide}")])
        label = f"{price} ₽ за {DAYS} дней" if target != NEW else f"{price} ₽/мес, год {year} ₽"
        rows.append([InlineKeyboardButton(f"💳 Купить — {label}", callback_data=f"buy:{target}:{guide}")])
        rows.append([InlineKeyboardButton("⬅️ Назад", callback_data=f"menu:{back}")])
        return GUIDES[guide], InlineKeyboardMarkup(rows)

    return {
        "root": (f"Что подключаем? Цены за {DAYS} дней · {tier(state, uid)}.", InlineKeyboardMarkup([
            [InlineKeyboardButton(f"📱 Для устройства — {month} ₽", callback_data="menu:device")],
            [InlineKeyboardButton(f"📡 Для роутера (до 5 устройств) — {router} ₽", callback_data="menu:router")],
            [InlineKeyboardButton(BTN_PRO, callback_data="pro:view")],
            [InlineKeyboardButton("🛒 Что выбрать?", callback_data="menu:what")],
        ])),
        "device": ("📱 Какое устройство? Один конфиг — одно устройство.", InlineKeyboardMarkup([
            [InlineKeyboardButton("🍏 iPhone / iPad", callback_data="menu:ios"),
             InlineKeyboardButton("🤖 Android", callback_data="menu:android")],
            [InlineKeyboardButton("💻 Компьютер (Windows, macOS, Linux)", callback_data="menu:pc")],
            [InlineKeyboardButton("⬅️ Назад", callback_data="menu:root")],
        ])),
        "router": ("📡 Какой у вас роутер?\n\n"
                   "Подходят только роутеры с AmneziaWG: Keenetic (KeeneticOS 4.2 и новее) и OpenWrt.\n\n"
                   "TP-Link, Asus, Xiaomi, MikroTik и роутеры провайдеров не подходят: они умеют только обычный "
                   "WireGuard, а его провайдеры режут. Для них купите конфиг «Для устройства» на каждое устройство.\n\n"
                   "Модель написана на наклейке снизу роутера.", InlineKeyboardMarkup([
            [InlineKeyboardButton("✅ У меня Keenetic или OpenWrt", callback_data="menu:router-awg")],
            [InlineKeyboardButton("📱 Другой роутер — купить для устройства", callback_data="menu:device")],
            [InlineKeyboardButton("⬅️ Назад", callback_data="menu:root")],
        ])),
        "what": (GUIDES["what"].format(month=month, router=router), InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Назад", callback_data="menu:root")]])),
        "ios": screen("ios", NEW, month, "device"),
        "android": screen("android", NEW, month, "device"),
        "pc": screen("pc", NEW, month, "device"),
        "router-awg": screen("router-awg", NEW_ROUTER_AWG, router, "router"),
    }


async def on_screenshot(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if ctx.user_data.get("await") == "birthday":
        await update.message.reply_text("Пришлите день и месяц текстом, например 09.05, или напишите «отмена».")
        return
    if (ctx.user_data.get("await") or "").startswith("source:"):
        await source_image(update, ctx)
        return
    msg = update.message
    if msg.photo:
        file = await msg.photo[-1].get_file()
    elif msg.document and (msg.document.mime_type or "").startswith("image/"):
        file = await msg.document.get_file()
    else:
        await msg.reply_text("Пришлите картинку.")
        return
    data = bytes(await file.download_as_bytearray())

    # Скриншот проблемы в разделе поддержки — вложение к обращению, а не оплата.
    # Все фото альбома и всё, что клиент пришлёт дальше, попадают в то же обращение.
    if ctx.user_data.get("await") == "ticket":
        ctx.user_data.pop("await")
        ctx.user_data["album"] = msg.media_group_id
        await create_ticket(update, ctx, text=msg.caption or "(скриншот без описания)", photo=data)
        return
    if (ctx.user_data.get("await") or "").startswith("ticket_more:"):
        tid = ctx.user_data["await"].partition(":")[2]
        await ticket_followup(update, ctx, tid, msg.caption or "(скриншот)", photo=data)
        return

    state = load_state()
    if not await gate(update, ctx, state):
        return
    target = ctx.user_data.pop("pay_for", None)
    if target is None:
        # Реквизиты выданы по одобренному запросу — этот скриншот и есть перевод.
        req = None
        async with lock:
            state = load_state()
            for rid, r in sorted(state["pay_req"].items(), key=lambda kv: int(kv[0]), reverse=True):
                if r["user"] == str(update.effective_user.id) and r["status"] == "ok" \
                        and time.time() - r.get("at", 0) < 24 * 3600:
                    req = r
                    break
        if req:
            await submit_payment(update.effective_user, TOPUP, data, msg.caption, msg, 1, req["amount"],
                                 tuple(req["then"]) if req.get("then") else None, request_id=rid)
            return
    if target is None:
        # Оплату принимаем только после выбора, за что она.
        await msg.reply_text(
            "Чтобы оплатить, сначала нажмите «Пополнить»:\n"
            f"• новый конфиг — «{BTN_BUY}» → устройство → «💳 Купить» → срок → «➕ Пополнить»;\n"
            f"• продление — «{BTN_LIST}» → конфиг → «🔄 Продлить» → «➕ Пополнить»;\n"
            f"• просто баланс — «{BTN_BALANCE}» → «➕ Пополнить баланс».\n"
            "После этого пришлите скриншот перевода.\n\n"
            f"Если это скриншот проблемы — нажмите «{BTN_SUPPORT}» и пришлите его там.",
            reply_markup=KEYBOARD)
        return
    months = ctx.user_data.pop("pay_months", 1)
    amount = ctx.user_data.pop("pay_amount", None)
    then = ctx.user_data.pop("pay_then", None) if target == TOPUP else None
    await submit_payment(update.effective_user, target, data, msg.caption, msg, months, amount, then)


# ---------- локальная проверка пополнений ----------

try:
    import receipt_ocr
except ModuleNotFoundError as e:
    if e.name != "receipt_ocr":
        raise
    receipt_ocr = None

receipt_tasks = set()


def ocr_installed():
    return receipt_ocr is not None and (receipt_ocr.ROOT / "ready").is_file()


async def admin_ocr(update, ctx):
    if not is_admin(update.effective_user.id):
        return
    action = " ".join(ctx.args or []).strip().lower()
    async with lock:
        state = load_state()
        if action in ("on", "off"):
            state["settings"]["ocr_auto"] = action == "on"
            save_state(state)
    mode = "включено" if state["settings"].get("ocr_auto", True) else "отключено"
    text = (f"OCR · проверяется только сумма. Автозачисление {mode}. Лимит {receipt_ocr.LIMIT} ₽ на клиента за 24 часа.\n"
            "Отключить — /ocr off. Включить — /ocr on.\n"
            "Скриншот можно подделать. Банк не подтверждает зачисление через OCR."
            if ocr_installed() else "Локальный проверяющий модуль не установлен. Заявки проверяются вручную.")
    await update.message.reply_text(text)


def credit_receipt(state, payment, by):
    """Call only for a pending top-up, in the same transaction as the decision."""
    u = state["users"].setdefault(payment["user"], {"name": payment["user"]})
    u["balance"] = u.get("balance", 0) + payment["price"]
    payment.update(status="approved", by=by, credited_at=time.time())
    if by == "amount_ocr":
        payment["via"] = "amount_ocr"
    return u["balance"]


async def notify_receipt(payment, amount_after):
    uid = int(payment["user"])
    result = f"✅ Баланс пополнен на {payment['price']} ₽, теперь {amount_after} ₽."
    try:
        await USER_BOT.send_message(uid, result, reply_markup=KEYBOARD)
    except Exception:
        log.warning("Не удалось уведомить клиента %s о пополнении", uid)
    if payment.get("then"):
        try:
            ok, text = await buy_with_balance(uid, *payment["then"])
        except Exception:
            log.exception("Ошибка покупки после пополнения клиента %s", uid)
            text = "Проверьте баланс и конфиги. При обработке покупки произошла ошибка."
        result += f"\n{text}"
        try:
            await USER_BOT.send_message(uid, text)
        except Exception:
            pass
    return result


async def settle_receipt(pid, rows, delivered):
    async with lock:
        with state_db() as db:
            state = load_state_from_db(db)
            p = state["payments"].get(pid)
            if not p or p.get("target") != TOPUP:
                return None
            uid = p["user"]
            requisites = pay_text()
            report = (receipt_ocr.inspect(rows, p["price"])
                      if rows is not None else {"summary": "Распознавание недоступно."})
            why = receipt_ocr.decision(state, pid, report, requisites, time.time(), delivered)
            balance_after = None
            if p["status"] != "pending":
                verdict = "Уже одобрено" if p["status"] == "approved" else "Уже отклонено"
            else:
                if blocked_until(state, uid) or not is_approved(state, uid) or state["users"].get(uid, {}).get("approved") is False:
                    why = "Доступ клиента ограничен"
                if why:
                    verdict = f"⚠️ Вручную · {why}"
                else:
                    balance_after = credit_receipt(state, p, "amount_ocr")
                    verdict = f"✅ Автозачисление +{p['price']} ₽"
            note = f"🤖 OCR · {verdict}\n{report['summary']}\nПоступление в банк не проверено."
            p["ocr_note"] = note
            save_state_in_db(db, state)
    return p, balance_after


async def check_receipt(pid, data, messages, caption):
    try:
        rows = await receipt_ocr.read(data) if data else None
    except Exception as exc:
        log.warning("OCR №%s: %s", pid, type(exc).__name__)
        rows = None
    result = await settle_receipt(pid, rows, bool(ADMINS) and set(messages) == ADMINS)
    if result is None:
        return
    p, amount_after = result
    note = p["ocr_note"]
    # An admin may have clicked a pending button while OCR was running.
    if p["status"] != "pending" and amount_after is None:
        return
    if amount_after is not None:
        note += "\n" + await notify_receipt(p, amount_after)
    for admin in ADMINS:
        try:
            if admin in messages:
                await ADMIN_BOT.edit_message_caption(chat_id=admin, message_id=messages[admin],
                    caption=(caption + "\n\n" + note)[:900],
                    reply_markup=payment_buttons(pid) if p["status"] == "pending" else None)
                continue
        except Exception:
            pass
        try:
            await ADMIN_BOT.send_message(admin, f"Пополнение №{pid} · {p['price']} ₽ · ID {p['user']}\n{note}")
        except Exception:
            log.warning("Не удалось сообщить администратору %s о проверке №%s", admin, pid)


async def receipt_job(pid, data, messages, caption):
    try:
        await check_receipt(pid, data, messages, caption)
    except Exception:
        log.exception("Ошибка проверки пополнения №%s", pid)
        for admin in ADMINS:
            try:
                await ADMIN_BOT.send_message(admin, f"⚠️ Ошибка OCR №{pid}. Сверьте статус в /pending и перевод в банке.")
            except Exception:
                pass


async def submit_payment(user, target, data, comment, reply_to, months=1, amount=None, then=None, request_id=None):
    scan = target == TOPUP and ocr_installed()
    async with lock:
        with state_db() as db:
            state = load_state_from_db(db)
            u = get_user(state, user)
            pid = str(state["next_payment"])
            state["next_payment"] += 1
            if target == TOPUP:
                price, days = int(amount or TOPUP_MIN), 0
            else:
                months, days, price = plan(state, target, months, user.id)
            p = {"user": str(user.id), "target": target, "status": "pending", "price": price,
                 "days": days, "created": time.time()}
            state["payments"][pid] = p
            if then:
                p["then"] = list(then)
            r = state["pay_req"].get(request_id)
            if (r and target == TOPUP and r["user"] == p["user"] and r["status"] == "ok" and r["amount"] == price
                    and 0 <= p["created"] - r.get("at", 0) < 86400):
                r.update(status="used", payment=pid)
                p["request"] = request_id
            if scan:
                p["receipt_sha"] = receipt_ocr.digest(data)
                p["ocr_note"] = "🤖 Идёт проверка. Если результата нет, сверьте перевод в банке."
            save_state_in_db(db, state)
    term = f" на {days} дней" if days else ""
    if then:
        term += f"\nПосле пополнения — оплата: {target_label(state, then[0])}"
    caption = (f"Оплата №{pid} — {price} ₽\n{u['name'][:100]}\nID {user.id}\n"
               f"За: {target_label(state, target)}{term}")
    if comment:
        caption += f"\nКомментарий клиента: {comment[:120]}"
    caption = caption[:340]
    initial = caption + ("\n\n" + p["ocr_note"] if scan else
                         "\n⚠️ Проверьте сумму и поступление в банке." if target == TOPUP else "")
    photo_id, document, messages = None, False, {}
    for admin in ADMINS:
        try:
            sent = await ADMIN_BOT.send_photo(admin, photo=io.BytesIO(data), caption=initial,
                                              reply_markup=payment_buttons(pid))
            photo_id = photo_id or sent.photo[-1].file_id
        except Exception:
            try:
                sent = await ADMIN_BOT.send_document(admin, document=io.BytesIO(data), filename="receipt.jpg",
                                                     caption=initial, reply_markup=payment_buttons(pid))
                if not photo_id:
                    photo_id, document = sent.document.file_id, True
            except Exception:
                log.warning("Не удалось доставить оплату №%s админу %s", pid, admin)
                continue
        messages[admin] = sent.message_id
    if photo_id:
        async with lock:
            state = load_state()
            state["payments"][pid]["document" if document else "photo"] = photo_id
            save_state(state)
    if scan:
        # Keep a bounded number of images in RAM. Excess requests remain manual.
        if len(receipt_tasks) >= 5 or len(data) > receipt_ocr.MAX_BYTES:
            data = None
        task = asyncio.create_task(receipt_job(pid, data, messages, caption))
        receipt_tasks.add(task)
        task.add_done_callback(receipt_tasks.discard)
    await reply_to.reply_text(
        "Скриншот принят. Проверяем пополнение. Если потребуется, администратор сверит перевод вручную."
        if messages else "Заявка сохранена, но скриншот не доставлен. Обратитесь в поддержку.")


# ---------- конец проверки пополнений ----------


def config_card(state, pub, p, back=True):
    """Экран одного конфига: что он такое и все действия с ним."""
    row = [InlineKeyboardButton("⬇️ Скачать", callback_data=f"get:{pub}")]
    if not is_admin(p["user"]):
        row.append(InlineKeyboardButton(f"🔄 Продлить — {price_for(state, pub)} ₽", callback_data=f"renew:{pub}"))
    rows = [row, [InlineKeyboardButton("🏓 Пинг", callback_data=f"png:{pub}"),
                  InlineKeyboardButton("✏️ Название", callback_data=f"ren:{pub}")]]
    if p.get("kind") not in ROUTER_KINDS and os.environ.get("OP_PROFILES", "0") == "1":
        rows.append([InlineKeyboardButton(f"📶 Оператор: {OPERATORS.get(p.get('op'), 'не выбран')}",
                                          callback_data=f"opc:{pub}")])
    if p.get("kind") not in ROUTER_KINDS:
        rows.append([InlineKeyboardButton(f"🔀 Режим: {MODES[mode_of(p)]}", callback_data=f"mode:{pub}")])
    rows.append([InlineKeyboardButton("🗑 Удалить", callback_data=f"del:{pub}")])
    if back:
        rows.append([InlineKeyboardButton("⬅️ Все конфиги", callback_data="cfgl:")])
    icon = "📡" if p.get("kind") in ROUTER_KINDS else "📱"
    device = f"\n{OS_NAMES[p['os']]}" if p.get("os") in OS_NAMES else ""
    return f"{icon} {title(p)} — {peer_status(p)}{device}", InlineKeyboardMarkup(rows)


def config_list(state, uid):
    """Список конфигов кнопками: выбрал — открылся экран конфига в том же сообщении."""
    mine = sorted(user_peers(state, uid).items(), key=lambda kv: kv[1]["name"])
    rows = []
    for pub, p in mine:
        icon = "📡" if p.get("kind") in ROUTER_KINDS else "📱"
        mark = "🟢" if peer_active(p) else "⚪️"
        rows.append([InlineKeyboardButton(f"{mark} {icon} {title(p)}", callback_data=f"cfg:{pub}")])
    return "📄 Ваши конфиги — выберите, какой изменить или скачать:", InlineKeyboardMarkup(rows)


async def list_configs(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    state = load_state()
    mine = user_peers(state, update.effective_user.id)
    if not mine:
        await update.message.reply_text(f"Конфигов пока нет. Нажмите «{BTN_BUY}».")
        return
    if len(mine) == 1:
        pub, p = next(iter(mine.items()))
        text, buttons = config_card(state, pub, p, back=False)
    else:
        text, buttons = config_list(state, update.effective_user.id)
    await update.message.reply_text(text, reply_markup=buttons)


def news_screen(show_all=False):
    """«Что нового»: последние 3 записи или все (сколько влезет в сообщение) и кнопка переключения."""
    news = load_state()["news"][::-1]
    if not news:
        return "Пока обновлений не было.", None
    shown = news if show_all else news[:3]
    text = "🆕 Что нового\n\n"
    for n in shown:
        item = f"📅 {fmt_day(n['date'])}\n{n['text']}\n\n"
        if len(text) + len(item) > 3900:
            break
        text += item
    if len(news) <= 3:
        return text.strip(), None
    button = (InlineKeyboardButton("🔼 Только последние", callback_data="newsv:short") if show_all else
              InlineKeyboardButton(f"📜 Показать все ({len(news)})", callback_data="newsv:all"))
    return text.strip(), InlineKeyboardMarkup([[button]])


async def news_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    text, buttons = news_screen()
    await update.message.reply_text(text, reply_markup=buttons or KEYBOARD)


async def help_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(HELP_TEXT, reply_markup=HELP_BUTTONS)


# ---------- опросы ----------

def poll_results(poll, mine=None):
    """Результаты опроса с процентами и полосками; mine — номер варианта, за который голосовал этот человек."""
    votes = list(poll["votes"].values())
    total = len(votes)
    lines = []
    for i, opt in enumerate(poll["opts"]):
        n = votes.count(i)
        pct = round(100 * n / total) if total else 0
        bar = "▓" * round(pct / 10) + "░" * (10 - round(pct / 10))
        lines.append(f"{'✅ ' if i == mine else ''}{opt}\n{bar} {pct}% ({n})")
    return "\n\n".join(lines) + f"\n\nВсего голосов: {total}" + (" · опрос закрыт" if poll.get("closed") else "")


def poll_buttons(pid, poll):
    if poll.get("closed"):
        return None
    rows = [[InlineKeyboardButton(opt, callback_data=f"pv:{pid}:{i}")] for i, opt in enumerate(poll["opts"])]
    rows.append([InlineKeyboardButton("🔄 Обновить результаты", callback_data=f"pv:{pid}:r")])
    return InlineKeyboardMarkup(rows)


async def on_poll_vote(query, arg):
    """Голос клиента: записываем и показываем ему общие результаты в процентах. Голос можно поменять."""
    pid, _, choice = arg.partition(":")
    uid = str(query.from_user.id)
    async with lock:
        state = load_state()
        poll = state["polls"].get(pid)
        if not poll:
            await query.answer("Опрос не найден.")
            return
        if choice.isdigit() and not poll.get("closed") and int(choice) < len(poll["opts"]):
            poll["votes"][uid] = int(choice)
            save_state(state)
    await query.answer("Голос учтён" if choice.isdigit() and not poll.get("closed") else "")
    text = f"🗳 {poll['q']}\n\n" + poll_results(poll, poll["votes"].get(uid))
    try:
        await query.edit_message_text(text, reply_markup=poll_buttons(pid, poll))
    except Exception:
        pass  # результаты не изменились — Telegram не даёт отредактировать сообщение на тот же текст


async def on_user_button(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    uid = query.from_user.id
    action, _, arg = query.data.partition(":")
    until = blocked_until(load_state(), uid)
    if until and action not in ("close", "kdone"):
        await query.answer(blocked_text(until), show_alert=True)
        return
    if action == "bday":
        await birthday_button(query, ctx, arg)
        return
    if ctx is not None:
        birthday_leave(ctx)
    if action == "claimgift":
        await gift_claim_button(query, arg)
        return
    if action not in ("gwj", "gwr", "gws", "ckp", "ckc"):  # там ответ — всплывающим окном
        await query.answer()

    if action == "src":
        await source_button(query, ctx, arg)
        return
    if ctx is not None:
        leave_source(ctx)
    if action == "pro":
        await pro_button(query, ctx, arg)
        return

    if action == "close":
        try:
            await query.message.delete()
        except Exception:
            await query.edit_message_reply_markup(None)  # старше 48 часов — хотя бы убрать кнопки
        return

    if action in ("dl", "dd"):
        how, _, pub = arg.partition(":")
        peer = load_state()["peers"].get(pub)
        if not peer or peer["user"] != str(uid):
            await query.edit_message_text("Конфиг не найден.")
            return
        if not peer_active(peer):
            await query.edit_message_text(f"{title(peer)}: срок закончился, сначала продлите его.")
            return
        # Сообщения из старого меню стран могут оставаться в чате Telegram.
        if action == "dd" or how in ("de", "defile"):
            await query.edit_message_text("Эта локация отключена. Скачать конфиг для Нидерландов:",
                                          reply_markup=download_buttons(pub))
            return
        if how in ("and", "key") and mode_of(peer) == "split":
            await query.edit_message_text(
                "🇷🇺 Умный VPN · скачайте файл и импортируйте в AmneziaWG через «+». "
                "При импорте ключа в AmneziaVPN часть маршрутов может игнорироваться.",
                reply_markup=download_buttons(pub, "split"))
        elif how == "and":
            await query.edit_message_text(f"🤖 {title(peer)}: как добавить?\n"
                                          "🔑 Ключ — для AmneziaVPN, проще всего.\n"
                                          "📄 Файл — для AmneziaWG.",
                                          reply_markup=android_buttons(pub))
            await maybe_video(query.message.chat_id, peer, "android")
        elif how == "allm":
            await query.edit_message_text(f"📦 {title(peer)}: все режимы сразу. Как прислать?",
                                          reply_markup=all_modes_buttons(pub))
        elif how in ("nl", "back"):
            prompt = "добавьте файл в AmneziaWG" if mode_of(peer) == "split" else "на каком устройстве подключаете?"
            await query.edit_message_text(f"📥 {title(peer)}: {prompt}", reply_markup=download_buttons(pub, mode_of(peer)))
        elif how in ("ios", "key", "file", "qr", "amk", "amq", "amf", "tt"):
            try:
                if how == "tt":
                    if peer.get("kind") in ROUTER_KINDS or mode_of(peer) not in ("split", "smart"):
                        await show_card(query, pub, "Выберите «Умный VPN» или «Основной» на телефоне.")
                        return
                    await deliver_tiktok(uid, peer)
                else:
                    await deliver_peer(query.message.chat_id, peer, how)
            except NetworkError:
                await query.message.reply_text("Telegram не подтвердил отправку. Если сообщение не пришло, повторите скачивание.")
                return
            await show_card(query, pub, "✅ Отправил ниже 👇")
            if how == "ios" and peer.get("os") != "pc":
                await maybe_video(query.message.chat_id, peer, "ios")
        return

    if action == "gwp":
        # Победитель выбрал, какой конфиг продлить призом.
        gid, _, pub = arg.partition(":")
        async with lock:
            state = load_state()
            g = state["giveaways"].get(gid, {})
            days = g.get("pending", {}).get(str(uid))
            peer = state["peers"].get(pub)
            if days and peer and peer["user"] == str(uid):
                old_state = json.loads(json.dumps(state))
                got = gw_extend(state, pub, days)
                g["pending"].pop(str(uid))
                apply_or_rollback(state, old_state)
                save_state(state)
            else:
                got = None
        await query.edit_message_text(f"🎉 Готово: {got}." if got else "Приз уже получен.")
        if got:
            await notify_admins(f"🎉 Розыгрыш №{gid}, приз {user_name(state, uid)}: {got}.")
        return

    if action == "gws":
        # Рулетка: одна прокрутка; результат — кубик-слот Telegram (решает сервер Telegram, не бот).
        async with lock:
            state = load_state()
            g = state["giveaways"].get(arg)
            ok = bool(g and g.get("kind") == "roulette" and g["status"] == "running" and str(uid) not in g["users"])
            if ok:
                get_user(state, query.from_user)
                g["users"].append(str(uid))
                save_state(state)
        if not ok:
            await query.answer("Рулетка закончилась." if not g or g["status"] != "running" else "Вы уже крутили 👍",
                               show_alert=True)
            return
        await query.answer()
        try:
            await query.edit_message_reply_markup(None)
        except Exception:
            pass
        dice = await ctx.bot.send_dice(uid, emoji="🎰")
        await asyncio.sleep(2.5)  # дождаться, пока барабаны остановятся
        value = dice.dice.value
        days = g["days"] if value == ROULETTE_JACKPOT else ROULETTE_SMALL_DAYS if value in ROULETTE_TRIPLES else 0
        if not days:
            await ctx.bot.send_message(uid, "🎰 В этот раз не повезло. Следите за новыми розыгрышами!")
            return
        async with lock:
            state = load_state()
            state["giveaways"][arg].setdefault("prizes", {})[str(uid)] = days
            save_state(state)
        got, buttons = await gw_prize(arg, str(uid), days)
        head = "🏆 ДЖЕКПОТ 777!" if value == ROULETTE_JACKPOT else "🎉 Три одинаковых!"
        word = "день" if days % 10 == 1 and days % 100 != 11 else \
            "дня" if days % 10 in (2, 3, 4) and days % 100 not in (12, 13, 14) else "дней"
        await ctx.bot.send_message(uid, f"{head} Приз: +{days} {word} VPN. "
                                        f"{'Подарок: ' + got + '.' if not buttons else got[0].upper() + got[1:]}",
                                   reply_markup=buttons or KEYBOARD)
        await notify_admins(f"🎰 Рулетка №{arg}: {user_name(load_state(), uid)} (ID {uid}) выиграл +{days} дн. "
                            f"({'777' if value == ROULETTE_JACKPOT else 'три одинаковых'}).")
        return

    if action in ("gwj", "gwr"):
        async with lock:
            state = load_state()
            g = state["giveaways"].get(arg)
            if not g or g["status"] not in ("soon", "running"):
                save_state(state)
                g = None
            else:
                get_user(state, query.from_user)
                key = "users" if action == "gwj" else "remind"
                fresh = str(uid) not in g[key]
                if fresh and (action == "gwr" or g["status"] == "running"):
                    g[key].append(str(uid))
                save_state(state)
        if not g:
            await query.answer("Розыгрыш уже закончился.", show_alert=True)
            return
        if action == "gwr":
            await query.answer("🔔 Напомню, когда розыгрыш начнётся!" if fresh else "Уже напомню 👍", show_alert=True)
            return
        if g["status"] != "running":
            await query.answer("Розыгрыш ещё не начался.", show_alert=True)
            return
        await query.answer("🎉 Вы участвуете! Итоги — " + fmt_date(g["end"]) if fresh else "Вы уже участвуете 👍",
                           show_alert=True)
        try:
            await query.edit_message_text(gw_text(g), reply_markup=gw_client_buttons(arg, g))
        except Exception:
            pass
        return

    if action == "rsn":
        await query.edit_message_text("Хорошо, ваши конфиги остаются как есть.")
        return
    if action in ("rsy", "rsp", "mset") and arg.partition(":")[0] == "full":
        await query.edit_message_text("Этот режим отключён. Откройте «Мои конфиги» и скачайте основной режим.")
        return
    if action in ("rsy", "rsp") and arg.partition(":")[0] in MODES:
        mode, _, pub = arg.partition(":")
        mine = device_peers(load_state(), uid)
        if not mine:
            await query.edit_message_text("Действующих конфигов нет — сначала продлите конфиг.")
            return
        if action == "rsy" and len(mine) > 1:
            rows = [[InlineKeyboardButton(f"📱 {title(p)} — сейчас {MODES[mode_of(p)]}", callback_data=f"rsp:{mode}:{k}")]
                    for k, p in mine.items()]
            await query.edit_message_text(f"Для какого конфига прислать «{MODES[mode]}»?",
                                          reply_markup=InlineKeyboardMarkup(rows))
            return
        pub = pub if pub in mine else next(iter(mine))
        async with lock:
            state = load_state()
            if pub in state["peers"]:
                state["peers"][pub]["mode"] = mode
                save_state(state)
        prompt = "Откройте файл в AmneziaWG." if mode == "split" else "На каком устройстве подключаете?"
        await query.edit_message_text(f"✅ {title(mine[pub])}: режим «{MODES[mode]}». {prompt}",
                                      reply_markup=download_buttons(pub, mode))
        return

    if action == "kdone":
        # «✅ Готово» под ключом: убираем и ключ, и подсказку — ключ в чате больше не нужен.
        ids = [query.message.message_id] + [int(i) for i in arg.split(",") if i.isdigit()]
        try:
            await ctx.bot.delete_messages(query.message.chat_id, ids)
        except Exception:
            pass
        return

    if action == "cfgl":
        state = load_state()
        text, buttons = config_list(state, uid)
        try:
            await query.edit_message_text(text, reply_markup=buttons)
        except Exception:
            pass
        return

    if action == "newsv":
        text, buttons = news_screen(show_all=arg == "all")
        try:
            await query.edit_message_text(text, reply_markup=buttons)
        except Exception:
            pass
        return

    if action == "refresh":
        # «🔄 Обновить меню» под оповещением: присылаем свежую клавиатуру с кнопками.
        await query.message.reply_text("Меню обновлено 👇", reply_markup=KEYBOARD)
        return

    if action == "pv":
        await on_poll_vote(query, arg)
        return

    if action == "tku":
        kind, _, tid = arg.partition(":")
        await on_client_ticket_button(query, ctx, kind, tid)
        return

    if action == "menu":
        if arg == "root":
            text, buttons = root_menu(load_state(), uid)
        else:
            menu = buy_menu(load_state(), uid)
            text, buttons = menu.get(arg, menu["root"])
        await query.edit_message_text(text, reply_markup=buttons)
        return

    if action == "trial":
        await query.edit_message_reply_markup(reply_markup=None)
        await query.message.reply_text("На каком устройстве будете пользоваться? Конфиг настроится под него.",
                                       reply_markup=InlineKeyboardMarkup(
                                           [[InlineKeyboardButton(n, callback_data=f"tos:{k}")] for k, n in OS_NAMES.items()]))
        return

    if action == "tos" and arg in OS_NAMES:
        await remember_os(query.from_user, arg)
        await start_trial(query, ctx)
        return

    if action in ("opt", "opb") and arg in OPERATORS:
        state = await remember_op(query.from_user, arg)
        if action == "opt":
            await start_trial(query, ctx)
            return
        if not is_approved(state, uid):
            await query.edit_message_text(closed_text(state, uid))
            return
        await query.edit_message_text(f"📶 Оператор: {OPERATORS[arg]}.")
        await ask_payment(query.message, ctx, NEW, state)
        return

    if action == "mset":
        mode, _, pub = arg.partition(":")
        async with lock:
            state = load_state()
            p = state["peers"].get(pub)
            if not p or p["user"] != str(uid) or p.get("kind") in ROUTER_KINDS or mode not in MODES:
                await query.edit_message_text("Конфиг не найден.")
                return
            p["mode"] = mode
            save_state(state)
        await show_download(query, pub, f"✅ Режим: {MODES[mode]}."
                            + (" Импортируйте файл в AmneziaWG. Трафик вне списка идёт напрямую с вашего устройства." if mode == "split" else
                               " Работают игры, Telegram, Discord и YouTube." if mode == "game" else
                               " Сети Discord, включая голос, Roblox и DNS — через VPN. На ПК импортируйте файл в AmneziaWG и перезапустите Discord." if mode == "pcgame" else ""))
        return

    if action == "ops":
        op, _, pub = arg.partition(":")
        async with lock:
            state = load_state()
            peer = state["peers"].get(pub)
            if not peer or peer["user"] != str(uid) or op not in OPERATORS:
                await query.edit_message_text("Конфиг не найден.")
                return
            peer["op"] = op
            get_user(state, query.from_user)["op"] = op
            save_state(state)
        await show_download(query, pub, f"✅ Оператор: {OPERATORS[op]}.")
        return

    if action == "vidno":
        async with lock:
            state = load_state()
            get_user(state, query.from_user)["no_video"] = True
            save_state(state)
        try:
            await query.message.delete()
        except Exception:
            await query.edit_message_reply_markup(None)
        return

    if action == "vid" and arg in VIDEOS:
        if not await send_guide_video(query.message.chat_id, arg):
            await query.message.reply_text(f"Видео-инструкция пока не загружена. Нажмите «{BTN_SUPPORT}».")
        return

    if action in ("rfd", "tpc"):
        banned = support_ban_text(load_state(), uid)
        if banned:
            await query.edit_message_text(banned)
            return
        reasons = REFUND_REASONS if action == "rfd" else SUPPORT_TOPICS
        if arg in reasons:
            topic, ask = reasons[arg]
            ctx.user_data.pop("pay_for", None)
            ctx.user_data.pop("album", None)
            ctx.user_data["await"] = "ticket"
            ctx.user_data["ticket_topic"] = topic
            await query.edit_message_text(f"{topic.partition(' ')[2]}\n\n{ask}\n\nАдминистратор ответит здесь. "
                                          "Если передумали — напишите «отмена».")
            return
        if action == "tpc":
            ctx.user_data["await"] = "ticket"
            ctx.user_data.pop("ticket_topic", None)
            await query.edit_message_text(SUPPORT_TEXT, reply_markup=SUPPORT_BUTTONS)
            return
        await query.edit_message_text(
            "↩️ Возврат средств. Что случилось?",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("💸 Пополнил ошибочно", callback_data="rfd:mis")],
                [InlineKeyboardButton("🔧 Конфиг не работает", callback_data="rfd:bad")],
                [InlineKeyboardButton("✍️ Свой вопрос", callback_data="rfd:own")],
                [InlineKeyboardButton("⬅️ Назад", callback_data="tpc:")]]))
        return
    if action == "help":
        # Инструкция открывается в том же сообщении, а не новым — чат не засоряется.
        try:
            await query.edit_message_text((buy_menu(load_state(), uid)["what"][0] if arg == "what" else GUIDES.get(arg, HELP_TEXT)), reply_markup=HELP_BUTTONS,
                                          parse_mode="HTML" if arg == "mode" else None)
        except Exception:
            pass  # та же инструкция уже открыта
        return

    if action == "buy":
        state = load_state()
        if not is_approved(state, uid):
            await query.edit_message_text(closed_text(state, uid))
            return
        await query.edit_message_reply_markup(reply_markup=None)  # инструкция остаётся на экране
        target, _, os_ = arg.partition(":")
        if os_ in OS_NAMES:
            state = await remember_os(query.from_user, os_)
        await ask_payment(query.message, ctx, target, state)
        return

    if action == "per":
        m, _, target = arg.partition(":")
        await pay_screen(query.message, ctx, target, int(m), load_state(), query)
        return
    if action == "pln":
        await ask_payment(query.message, ctx, arg, load_state(), query=query)
        return
    if action in ("bal", "topb"):
        term, _, target = arg.partition(":")
        m, sep, quote = term.partition("-")
        if not m.isdigit() or (sep and not quote.isdigit()):
            await query.edit_message_text("Откройте оплату заново.")
            return
        quoted = int(quote) if sep else None
    if action == "bal":
        await pay_from_balance(query, ctx, target, int(m), quoted)
        return
    if action in ("top", "topb"):
        need = 0
        if action == "topb":
            # «Пополнить» с экрана оплаты: после пополнения бот сам оплатит эту покупку.
            state = load_state()
            months, days, price = plan(state, target, int(m), uid)
            if months != int(m) or (quoted is not None and price > quoted):
                ctx.user_data.pop("pay_then", None)
                await pay_screen(query.message, ctx, target, months, state, query)
                return
            ctx.user_data["pay_then"] = (target, months, price)
            need = price - balance(state, uid)
        elif query.message.text and query.message.text.startswith("💰 Баланс"):
            ctx.user_data.pop("pay_then", None)
        ctx.user_data["await"] = "topup"
        amounts = [a for a in TOPUP_AMOUNTS if a >= TOPUP_MIN]
        if need > TOPUP_MIN:
            # ровно столько, сколько не хватает на покупку, и суммы больше — меньшие не помогут
            amounts = [need] + [a for a in amounts if a > need]
        rows = [[InlineKeyboardButton(f"{a} ₽", callback_data=f"topa:{a}") for a in amounts[i:i + 2]]
                for i in range(0, len(amounts), 2)]
        if action == "topb":
            rows.append([InlineKeyboardButton("⬅️ Назад", callback_data=f"per:{m}:{target}")])
        hint = f"\nДля этой оплаты нужно не меньше {need} ₽." if need > TOPUP_MIN else ""
        await query.edit_message_text(f"➕ На сколько пополнить?{hint}\nНажмите сумму или напишите свою числом "
                                      f"(от {TOPUP_MIN} ₽).", reply_markup=InlineKeyboardMarkup(rows))
        return
    if action == "topa":
        await topup_screen(query.message, ctx, int(arg), query)
        return
    if action == "rqp":
        amount = int(arg)
        if amount < TOPUP_MIN:
            return
        ok, text = await request_requisites(uid, amount, ctx.user_data.pop("pay_then", None))
        await query.edit_message_text(text)
        return
    if action == "stp":
        amount = int(arg)
        if not STARS_ON or amount < TOPUP_MIN:
            return
        ctx.user_data.pop("await", None)
        ctx.user_data.pop("pay_for", None)
        await stars_invoice(ctx.bot, uid, amount, ctx.user_data.pop("pay_then", None))
        return
    if action == "ckm":
        await topup_screen(query.message, ctx, int(arg), query, manual=True)
        return
    if action == "ckp":
        pay_type, _, amount = arg.partition(":")
        amount = int(amount)
        if not ck_on() or amount < TOPUP_MIN:
            await query.answer("Оплата сейчас недоступна", show_alert=True)
            return
        ctx.user_data.pop("await", None)
        await query.answer("⏳ Создаю ссылку на оплату…")
        try:
            num, url = await ck_create(uid, amount, pay_type, ctx.user_data.get("pay_then"))
        except Exception as e:
            await report_error("Ckassa: не создан платёж", e)
            await query.edit_message_text("Не получилось создать оплату. Попробуйте ещё раз чуть позже "
                                          "или напишите в поддержку.",
                                          reply_markup=InlineKeyboardMarkup(
                                              [[InlineKeyboardButton("⬅️ Назад", callback_data=f"topa:{amount}")]]))
            return
        ctx.user_data.pop("pay_then", None)
        ctx.user_data.pop("pay_for", None)
        await query.edit_message_text(
            f"➕ Пополнение на {amount} ₽.\n\nНажмите «Оплатить» и завершите оплату. Баланс пополнится "
            f"автоматически — бот пришлёт сообщение. Ссылка действует сутки.",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton(f"💳 Оплатить {amount} ₽", url=url)],
                [InlineKeyboardButton("🔄 Я оплатил — проверить", callback_data=f"ckc:{num}")]]))
        return
    if action == "ckc":
        p = load_state()["ckassa"].get(arg)
        if not p or p["user"] != str(uid):
            await query.answer("Платёж не найден", show_alert=True)
            return
        if p["status"] == "wait":
            try:
                await ck_check(arg)
            except Exception as e:
                logging.warning("Ckassa %s: %s", arg, e)
            p = load_state()["ckassa"][arg]
        msg = {"done": "✅ Оплата получена, баланс пополнен.",
               "failed": "❌ Оплата не прошла. Создайте новую ссылку: «➕ Пополнить».",
               "expired": "⌛️ Ссылка устарела. Создайте новую: «➕ Пополнить»."}.get(
            p["status"], "⏳ Оплата пока не поступила. Если уже оплатили — подождите минуту, бот сам пришлёт сообщение.")
        await query.answer(msg, show_alert=True)
        return
    if action == "refskip":
        # Вход без приглашения: обычный запрос доступа администратору.
        ctx.user_data.pop("await", None)
        state = load_state()
        if is_approved(state, uid):
            await query.edit_message_text("У вас уже есть доступ 👍")
            return
        await request_access(query.from_user)
        await query.edit_message_text(closed_text(load_state(), uid))
        return

    if action == "refset":
        ctx.user_data["await"] = "ref_set"
        await query.edit_message_text("✏️ Пришлите ID друга, который вас пригласил, — одним числом.")
        return

    if action == "payfor":
        pending = ctx.user_data.pop("pending_photo", None)
        if not pending:
            await query.edit_message_text("Пришлите скриншот ещё раз.")
            return
        await query.edit_message_text(f"Оплата: {target_label(load_state(), arg)}.")
        await submit_payment(query.from_user, arg, pending[0], pending[1], query.message)
        return

    state = load_state()
    peer = state["peers"].get(arg)
    if not peer or peer["user"] != str(uid):
        await query.edit_message_text("Конфиг не найден.")
        return
    if action == "renew":
        await ask_payment(query.message, ctx, arg, state, query=query)
    elif action == "ren":
        ctx.user_data["await"] = f"rename:{arg}"
        ctx.user_data["rename_msg"] = (query.message.chat_id, query.message.message_id)
        await query.edit_message_text(
            f"✏️ Напишите новое название для {title(peer)}, например «Телефон мамы».\n"
            "Латиницей без пробелов (mama-phone) — так же будет называться и туннель в приложении.",
            reply_markup=InlineKeyboardMarkup([[back_button(arg)]]))
    elif action == "cfg":
        many = len(user_peers(state, uid)) > 1
        text, buttons = config_card(state, arg, peer, back=many)
        await query.edit_message_text(text, reply_markup=buttons)
    elif action == "png":
        await query.edit_message_text(await check_peer(arg, peer), reply_markup=InlineKeyboardMarkup([[
            InlineKeyboardButton("🔄 Ещё раз", callback_data=f"png:{arg}"), back_button(arg)]]))
    elif action in ("mode", "mgame", "mback"):
        if peer.get("kind") in ROUTER_KINDS:
            await query.edit_message_text("Режимы доступны только для устройств.")
            return
        cur = mode_of(peer)
        await query.edit_message_text(
            f"🔀 {html.escape(title(peer))}: сейчас «{MODES[cur]}».\n\n" + MODE_TEXT + ("" if SMART_FULL else "\n\n" + SMART_LIST),
            parse_mode="HTML", reply_markup=mode_buttons(arg, cur))
    elif action == "ads":
        await show_card(query, arg, "DNS-фильтр отключён. Скачайте обновлённый конфиг.")
    elif action == "opc":
        buttons = op_picker("ops", f":{arg}")
        await query.edit_message_text(f"📶 {title(peer)}: какой у вас оператор?", reply_markup=InlineKeyboardMarkup(
            [*buttons.inline_keyboard, [back_button(arg)]]))
    elif action == "get":
        if not peer_active(peer):
            await show_card(query, arg, "Срок закончился — сначала продлите.")
            return
        prompt = "добавьте файл в AmneziaWG" if mode_of(peer) == "split" else "на каком устройстве подключаете?"
        await query.edit_message_text(f"📥 {title(peer)}: {prompt}", reply_markup=download_buttons(arg, mode_of(peer)))
        if mode_of(peer) != "split":
            await maybe_video(query.message.chat_id, peer)
    elif action == "del":
        await query.edit_message_text(
            f"Удалить {title(peer)}? Оплаченные дни не вернутся.",
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton("Да, удалить", callback_data=f"delyes:{arg}"),
                InlineKeyboardButton("Отмена", callback_data=f"delno:{arg}"),
            ]]))
    elif action == "delno":
        await show_card(query, arg)
    elif action == "delyes":
        async with lock:
            state = load_state()
            old_state = json.loads(json.dumps(state))
            state["peers"].pop(arg, None)
            apply_or_rollback(state, old_state)
            save_state(state)
        state = load_state()
        if user_peers(state, uid):
            text, buttons = config_list(state, uid)
            await query.edit_message_text(f"🗑 {title(peer)} удалён.\n\n{text}", reply_markup=buttons)
        else:
            await query.edit_message_text(f"🗑 {title(peer)} удалён.")


# ---------- админ-бот ----------

ABTN_PAY = "⏳ Оплаты"
ABTN_SOURCE = "🎁 Откуда узнали"
ABTN_REVIEWS = "😂 День отзывов"
ABTN_USERS = "👥 Клиенты"
ABTN_BIRTHDAYS = "🎂 Дни рождения"
ABTN_GIFTS = "🎁 Подарки"
ABTN_GIVE = "💰 Выдать деньги"
ABTN_STATS = "📊 Статистика"
ABTN_RESEND = "📤 Разослать конфиги"
ABTN_NEWS = "📢 Оповестить об обновлении"
ABTN_TICKETS = "📨 Жалобы"
ABTN_POLL = "🗳 Опрос"
ABTN_SERVERS = "🖥 Серверы"
ABTN_FORECAST = "💸 Прогноз"
ABTN_GIVEAWAY = "🎉 Розыгрыш"
ABTN_WARN = "⚠️ Предупреждение"
ADMIN_KEYBOARD = ReplyKeyboardMarkup([[ABTN_PAY, ABTN_TICKETS], [ABTN_USERS, ABTN_GIVE], [ABTN_STATS, ABTN_FORECAST],
                                      [ABTN_RESEND, ABTN_NEWS], [ABTN_POLL, ABTN_GIVEAWAY], [ABTN_SERVERS, ABTN_WARN], [ABTN_GIFTS, ABTN_BIRTHDAYS],
                                      [ABTN_SOURCE, ABTN_REVIEWS], [BTN_CLEAR]],
                                     resize_keyboard=True)


def admin_only(func):
    async def wrapper(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
        if update.effective_user and is_admin(update.effective_user.id):
            await func(update, ctx)
    return wrapper


# ---------- подарки клиентам ----------

def gift_client(state, uid):
    return (uid in state["users"] and not is_admin(uid) and state["users"][uid].get("approved") is not False
            and not blocked_until(state, uid) and is_approved(state, uid))


def gift_message(gift):
    lines = ["🎁 Вам подарок от AspentivVPN!"]
    if gift["wish"]:
        lines += ["", gift["wish"]]
    if gift["pro"]:
        lines += ["", f"💎 Pro +{gift['pro']} дн. · скидка {PRO_DISCOUNT}% на конфиги"]
    if gift["vpn"]:
        lines += ["", f"⚡️ VPN +{gift['vpn']} дн. на каждый активный конфиг.",
                  "Если активных конфигов нет, включим один на этот срок."]
    return "\n".join(lines + ["", "Нажмите «Забрать подарок». Дни добавятся к оставшемуся сроку."])


def gift_report(gift):
    values = list(gift["recipients"].values())
    pending = values.count("pending")
    claimed = sum(isinstance(v, int) for v in values)
    target = f"ID {gift['uid']}" if gift.get("uid") else "Всем"
    return (f"🎁 {target} · {fmt_date(gift['created'])} · Pro +{gift['pro']} дн. · VPN +{gift['vpn']} дн.\n"
            f"Получателей — {len(values)}, забрали — {claimed}, не доставлено — {pending}.")


def gift_leave(ctx):
    ctx.user_data.pop("gift", None)
    if ctx.user_data.get("await") == "gift":
        ctx.user_data.pop("await")


async def gift_reset(update, ctx):
    ctx.user_data.pop("birthday_request", None)
    gift_leave(ctx)


def gift_step(ctx, draft, step, text, rows=()):
    token = secrets.token_hex(8)
    draft.update(token=token, step=step)
    ctx.user_data.update(gift=draft)
    ctx.user_data["await"] = "gift"
    buttons = [[InlineKeyboardButton(label, callback_data=f"gift:{token}:{value}") for label, value in row]
               for row in [*rows, [("Отмена", "cancel")]]]
    return text, InlineKeyboardMarkup(buttons)


def gift_days(ctx, draft, kind):
    label = "💎 Сколько дней Pro подарить?" if kind == "pro" else "⚡️ Сколько дней VPN добавить каждому активному конфигу?"
    note = ("Дни Pro и VPN задаются отдельно. Бонус за покупку Pro не начисляется." if kind == "pro" else
            "Если на момент получения нет активных конфигов, включим один.")
    optional = kind == "pro" or draft["pro"] > 0
    rows = [[(f"{n} дн.", str(n)) for n in group] for group in ((1, 3, 7), (14, 30, 90))]
    if optional:
        rows.append([("Без Pro" if kind == "pro" else "Без VPN", "0")])
    return gift_step(ctx, draft, kind, f"{label}\n{note}\n\nВыберите срок или пришлите число от "
                     f"{0 if optional else 1} до 3650.", rows)


@admin_only
async def admin_gifts(update, ctx):
    gift_leave(ctx)
    label = "🎁 Подарки\n\nКому отправить поздравление с кнопкой «Забрать подарок»?"
    rows = [[("👥 Всем клиентам", "all"), ("👤 Одному", "one")]]
    text, markup = gift_step(ctx, {}, "scope", label, rows)
    recent = [(key, g) for key, g in load_state().get("gifts", {}).items()
              if g["admin"] == str(update.effective_user.id)]
    extra = []
    for key, gift in reversed(recent[-3:]):
        text += "\n\n" + gift_report(gift)
        if "pending" in gift["recipients"].values():
            extra.append([InlineKeyboardButton(f"Повторить недоставленные · {fmt_date(gift['created'])}",
                                               callback_data=f"giftretry:{key}")])
    await update.message.reply_text(text, reply_markup=InlineKeyboardMarkup([*markup.inline_keyboard, *extra]))


def gift_wish_step(ctx, draft, error=False):
    prompt = ("💌 Напишите пожелание одним сообщением до 1000 символов. "
              "Можно использовать эмодзи и переносы строк. Перед отправкой вы увидите, как выглядит подарок.")
    if error:
        prompt = "Нужно от 1 до 1000 символов.\n\n" + prompt
    if draft.get("wish"):
        prompt += f"\n\nПредыдущий текст\n{draft['wish']}"
    return gift_step(ctx, draft, "wish", prompt, [[("Без пожелания", "skip")]])


def gift_input(ctx, draft, value, button=False):
    step = draft["step"]
    if step == "scope":
        if button and value == "one":
            return gift_step(ctx, draft, "uid", "👤 Пришлите Telegram ID клиента из раздела «Клиенты».")
        if not button or value != "all":
            return None
        draft["uid"] = None
        return gift_days(ctx, draft, "pro")
    if step == "uid":
        if not re.fullmatch(r"[1-9][0-9]{0,18}", value) or not gift_client(load_state(), value):
            return gift_step(ctx, draft, "uid", "Клиент недоступен. Проверьте ID и блокировки. Пришлите ID заново.")
        draft["uid"] = value
        return gift_days(ctx, draft, "pro")
    if step in ("vpn", "pro"):
        if (not re.fullmatch(r"[0-9]{1,4}", value) or int(value) > 3650
                or (step == "vpn" and int(value) == 0 and not draft["pro"])):
            return gift_days(ctx, draft, step)
        draft[step] = int(value)
        if step == "pro":
            return gift_days(ctx, draft, "vpn")
        return gift_wish_step(ctx, draft)
    if step == "confirm" and button and value == "edit":
        return gift_wish_step(ctx, draft)
    if step != "wish":
        return None
    if button:
        if value != "skip":
            return None
        value = ""
    elif not value.strip() or len(value) > 1000:
        return gift_wish_step(ctx, draft, error=True)
    state = load_state()
    uid = draft["uid"]
    candidates = draft.get("audience") or ([uid] if uid else state["users"])
    audience = [u for u in candidates if gift_client(state, u)]
    if not audience:
        gift_leave(ctx)
        return "Нет доступных получателей. Проверьте клиентов и откройте /gifts.", None
    draft.update(wish=value, audience=audience)
    who = f"{user_name(state, uid)} · ID {uid}" if uid else f"Все доступные клиенты · {len(audience)} чел."
    preview = (f"👀 Предпросмотр · {who}\n\n{gift_message(draft)}\n\n"
               "Каждый сможет забрать подарок один раз. Срок получения не ограничен.")
    return gift_step(ctx, draft, "confirm", preview, [
        [("✏️ Изменить пожелание", "edit")],
        [(f"✅ Отправить · {len(audience)} чел.", "send")]])


async def gift_publish(admin, draft):
    token = draft["token"]
    async with lock:
        with state_db() as db:
            state = load_state_from_db(db)
            gifts = state.setdefault("gifts", {})
            if token in gifts or not is_admin(admin) or draft["step"] != "confirm":
                return False
            audience = {u: "pending" for u in draft["audience"] if gift_client(state, u)}
            if not audience:
                return False
            gifts[token] = dict(admin=str(admin), uid=draft["uid"], created=int(time.time()), pro=draft["pro"], vpn=draft["vpn"],
                                wish=draft["wish"], recipients=audience)
            save_state_in_db(db, state)
    return True


async def gift_deliver(query, key):
    gift = load_state().get("gifts", {}).get(key)
    if not gift or gift["admin"] != str(query.from_user.id) or not is_admin(query.from_user.id):
        return
    button = InlineKeyboardMarkup([[InlineKeyboardButton("🎁 Забрать подарок", callback_data=f"claimgift:{key}")]])
    for uid, status in gift["recipients"].items():
        if status != "pending" or not gift_client(load_state(), uid):
            continue
        try:
            await USER_BOT.send_message(int(uid), gift_message(gift), reply_markup=button)
        except Exception:
            log.warning("Не удалось доставить подарок %s клиенту %s", key, uid)
        else:
            async with lock:
                with state_db() as db:
                    state = load_state_from_db(db)
                    recipients = state["gifts"][key]["recipients"]
                    if recipients.get(uid) == "pending":
                        recipients[uid] = "sent"
                        save_state_in_db(db, state)
        await asyncio.sleep(.06)
    gift = load_state()["gifts"][key]
    retry = None
    if "pending" in gift["recipients"].values():
        retry = InlineKeyboardMarkup([[InlineKeyboardButton("Повторить недоставленные", callback_data=f"giftretry:{key}")]])
    if query.data.startswith("giftretry:"):
        await query.message.reply_text(gift_report(gift), reply_markup=retry)
    else:
        await query.edit_message_text(gift_report(gift), reply_markup=retry)


async def gift_admin_button(query, ctx, action, arg):
    if action == "giftretry":
        await query.answer()
        await gift_deliver(query, arg)
        return
    if action == "giftto":
        if not re.fullmatch(r"[1-9][0-9]{0,18}", arg) or not gift_client(load_state(), arg):
            await query.answer("Этот клиент недоступен.", show_alert=True)
            return
        await query.answer()
        text, markup = gift_days(ctx, {"uid": arg}, "pro")
        await query.message.reply_text(text, reply_markup=markup)
        return
    key, _, value = arg.partition(":")
    draft = ctx.user_data.get("gift")
    if not draft or key != draft["token"]:
        await query.answer("Кнопка устарела. Откройте /gifts.", show_alert=True)
        return
    await query.answer()
    if value == "cancel":
        gift_leave(ctx)
        await query.edit_message_text("Подарок отменён.")
        return
    if value == "send" and draft["step"] == "confirm":
        if not await gift_publish(query.from_user.id, draft):
            gift_leave(ctx)
            await query.edit_message_text("Рассылка уже создана или нет доступных получателей. Проверьте /gifts.")
            return
        gift_leave(ctx)
        await gift_deliver(query, key)
        return
    screen = gift_input(ctx, draft, value, button=True)
    if screen:
        await query.edit_message_text(screen[0], reply_markup=screen[1])


async def claim_gift(uid, key):
    """Получатель и начисления фиксируются в одной транзакции. Повторный клик безопасен."""
    uid = str(uid)
    async with lock:
        applied = False
        try:
            with state_db() as db:
                state = load_state_from_db(db)
                gift = state.get("gifts", {}).get(key)
                if not gift or uid not in gift["recipients"] or not gift_client(state, uid):
                    return False, "Подарок недоступен."
                if isinstance(gift["recipients"][uid], int):
                    return False, "Подарок уже получен. Проверьте /pro и /configs."
                old = json.loads(json.dumps(state))
                now = time.time()
                lines = ["🎁 Подарок получен!"]
                if gift["wish"]:
                    lines += ["", gift["wish"], ""]
                u = state["users"][uid]
                if gift["pro"]:
                    if not pro_active(state, uid):
                        u.update(pro_gift_only=True, pro_used=0)
                    u.update(pro_until=max(u.get("pro_until", 0), int(now)) + gift["pro"] * DAY, pro_notified=False)
                    lines.append(f"💎 Pro до {fmt_date(u['pro_until'])} · /pro")
                if gift["vpn"]:
                    mine = list(user_peers(state, uid).values())
                    active = [p for p in mine if p["until"] > now]
                    days = gift["vpn"] * DAY
                    if not active and mine:
                        active = [max(mine, key=lambda p: (p.get("kind") not in ROUTER_KINDS, p["until"]))]
                    if active:
                        for p in active:
                            p.update(until=max(p["until"], now) + days, warned=0)
                    else:
                        _, peer = create_peer(state, uid, now + days)
                        active = [peer]
                    lines += ["", "⚡️ Ваши конфиги · /configs"]
                    lines += [f"{title(p)} до {fmt_date(p['until'])}" for p in active]
                gift["recipients"][uid] = int(now)
                if gift["vpn"]:
                    apply_or_rollback(state, old)
                    applied = True
                save_state_in_db(db, state)
        except Exception:
            if applied:
                write_server_conf(old)
            raise
    return True, "\n".join(lines)


async def gift_claim_button(query, key):
    try:
        ok, text = await claim_gift(query.from_user.id, key)
    except Exception:
        log.exception("Ошибка начисления подарка %s", key)
        await query.answer("Не удалось начислить подарок. Попробуйте ещё раз позже.", show_alert=True)
        return
    if not ok:
        await query.answer(text, show_alert=True)
        return
    await query.answer("Подарок получен!")
    gift = load_state()["gifts"][key]
    buttons = []
    if gift["vpn"]:
        buttons.append([InlineKeyboardButton("📄 Мои конфиги", callback_data="cfgl:")])
    if gift["pro"]:
        buttons.append([InlineKeyboardButton("💎 Моя подписка", callback_data="pro:view")])
    await query.edit_message_text(text, reply_markup=InlineKeyboardMarkup(buttons))


# ---------- дни рождения ----------

BIRTHDAY_TZ = ZoneInfo("Europe/Moscow")
BIRTHDAY_INVITE = ("🎂 Когда у вас день рождения?\n\n"
                   "Хотим поздравлять вас лично. Можно указать только день и месяц, без года. "
                   "Дата сохранится в профиле, а в день рождения бот напомнит администраторам. "
                   "Это добровольно. Изменить или удалить дату можно в личном кабинете.")
BIRTHDAY_ASK = ("🎂 Напишите день и месяц рождения в формате ДД.ММ, например 09.05. Год не нужен.\n\n"
                "Сохраним дату для напоминания администраторам о поздравлении. "
                "Изменить или удалить её можно через /birthday. Для отмены напишите «отмена».")


def birthday_hint(state, uid):
    u = state["users"].get(str(uid), {})
    if u.get("birthday") or u.get("birthday_skip") or not gift_client(state, str(uid)):
        return ""
    return "\n\n🎂 Хотите получать поздравления? Укажите день и месяц рождения через /birthday."


def birthday_date(value):
    match = re.fullmatch(r"([0-9]{1,2})[./-]([0-9]{1,2})", value.strip())
    if not match:
        return None
    day, month = map(int, match.groups())
    try:
        return datetime(2000, month, day).strftime("%d.%m")
    except ValueError:
        return None


def birthday_today(value, now):
    if value == "29.02" and now.month == 2 and now.day == 28:
        import calendar
        return not calendar.isleap(now.year)
    return value == now.strftime("%d.%m")


def birthday_leave(ctx):
    if ctx.user_data.get("await") == "birthday":
        ctx.user_data.pop("await")


def birthday_screen(state, uid, ctx, edit=False):
    current = state["users"][uid].get("birthday")
    if current and not edit:
        birthday_leave(ctx)
        return (f"🎂 День рождения · {current}\nВ этот день администраторы получат напоминание.",
                InlineKeyboardMarkup([[InlineKeyboardButton("✏️ Изменить", callback_data="bday:edit"),
                                       InlineKeyboardButton("Удалить дату", callback_data=f"bday:remove:{current}")]]))
    ctx.user_data["await"] = "birthday"
    return BIRTHDAY_ASK, InlineKeyboardMarkup([[InlineKeyboardButton("Отмена", callback_data="bday:cancel")]])


async def birthday_cmd(update, ctx):
    uid = str(update.effective_user.id)
    if update.effective_chat.id != int(uid):
        await update.message.reply_text("Откройте /birthday в личном чате с ботом.")
        return
    state = load_state()
    if not gift_client(state, uid):
        await update.message.reply_text("Раздел доступен клиентам после /start и одобрения доступа.")
        return
    text, markup = birthday_screen(state, uid, ctx)
    await update.message.reply_text(text, reply_markup=markup)


async def birthday_button(query, ctx, arg):
    uid = str(query.from_user.id)
    if query.message.chat_id != int(uid):
        await query.answer("Откройте /birthday в личном чате с ботом.", show_alert=True)
        return
    action, _, expected = arg.partition(":")
    async with lock:
        state = load_state()
        u = state["users"].get(uid, {})
        valid = gift_client(state, uid)
        if valid and action in ("remove", "delete", "skip"):
            if action == "skip":
                valid = not expected and not u.get("birthday")
            else:
                valid = bool(expected) and expected == u.get("birthday")
            if valid and action in ("delete", "skip"):
                u.pop("birthday", None)
                u["birthday_skip"] = True
                save_state(state)
    if not valid:
        await query.answer("Кнопка устарела. Проверьте /birthday.", show_alert=True)
        return
    await query.answer()
    birthday_leave(ctx)
    if action in ("open", "edit"):
        leave_ticket(ctx)
        ctx.user_data.pop("source_photo", None)
        text, markup = birthday_screen(state, uid, ctx, edit=action == "edit")
        await query.edit_message_text(text, reply_markup=markup)
    elif action == "remove":
        await query.edit_message_text(f"Удалить дату {expected} из профиля и отключить напоминания?",
                                      reply_markup=InlineKeyboardMarkup([[
                                          InlineKeyboardButton("Да, удалить", callback_data=f"bday:delete:{expected}"),
                                          InlineKeyboardButton("Назад", callback_data="bday:open")]]))
    else:
        text = {"delete": "Дата удалена из профиля.", "skip": "Больше не будем спрашивать дату."}
        await query.edit_message_text(text.get(action, "Ввод отменён.") + " Вернуться можно через /birthday.")


async def birthday_answer(update, ctx):
    uid = str(update.effective_user.id)
    if update.effective_chat.id != int(uid):
        return
    text = update.message.text.strip()
    if text.lower() in ("отмена", "cancel"):
        birthday_leave(ctx)
        await update.message.reply_text("Ввод отменён.")
        return
    value = birthday_date(text)
    if not value:
        await update.message.reply_text("Проверьте дату. Нужны только день и месяц, например 09.05. Для выхода — «отмена».")
        return
    async with lock:
        state = load_state()
        allowed = gift_client(state, uid)
        if allowed:
            u = state["users"][uid]
            u["birthday"] = value
            u.pop("birthday_skip", None)
            save_state(state)
    birthday_leave(ctx)
    if allowed:
        await update.message.reply_text(f"✅ День рождения сохранён · {value}. Изменить или удалить дату — /birthday.",
                                        reply_markup=CABINET_KEYBOARD)
    else:
        await update.message.reply_text("Доступ закрыт. Дата не сохранена.")


def birthday_invitable(state, uid):
    u = state["users"].get(uid, {})
    return gift_client(state, uid) and not (u.get("birthday") or u.get("birthday_skip") or u.get("birthday_invited"))


def birthday_greet(uid, label="🎁 Поздравить"):
    return InlineKeyboardButton(label, callback_data=f"giftto:{uid}")


@admin_only
async def admin_birthdays(update, ctx):
    if update.effective_chat.id != update.effective_user.id:
        await update.message.reply_text("Откройте /birthdays в личном чате с админ-ботом.")
        return
    state = load_state()
    now = datetime.fromtimestamp(time.time(), BIRTHDAY_TZ)
    clients = [uid for uid in state["users"] if gift_client(state, uid)]
    dates = [uid for uid in clients if state["users"][uid].get("birthday")]
    today = [uid for uid in dates if birthday_today(state["users"][uid]["birthday"], now)]
    audience = [uid for uid in clients if birthday_invitable(state, uid)]
    text = (f"🎂 Дни рождения · {now:%d.%m}\nУказали дату — {len(dates)} из {len(clients)}. "
            f"Сегодня именинников — {len(today)}.\nНапоминания приходят с 09:00 по Москве. "
            "Подарки отправляете вы.")
    rows = [[birthday_greet(uid, f"🎁 {user_name(state, uid)[:35]} · {uid}")] for uid in today[:50]]
    ctx.user_data.pop("birthday_request", None)
    if audience:
        token = secrets.token_hex(8)
        ctx.user_data["birthday_request"] = (token, audience)
        text += f"\n\nЗапрос даты для {len(audience)} чел. Предпросмотр\n\n{BIRTHDAY_INVITE}"
        rows.extend([[InlineKeyboardButton(f"📨 Отправить запрос · {len(audience)} чел.", callback_data=f"bdask:send:{token}")],
                     [InlineKeyboardButton("Отмена", callback_data=f"bdask:cancel:{token}")]])
    else:
        text += "\n\nНовых получателей для запроса нет."
    await update.message.reply_text(text, reply_markup=InlineKeyboardMarkup(rows) if rows else None)


async def birthday_broadcast(query, ctx, arg):
    action, _, token = arg.partition(":")
    draft = ctx.user_data.get("birthday_request")
    if (not is_admin(query.from_user.id) or query.message.chat_id != query.from_user.id
            or not draft or draft[0] != token or action not in ("send", "cancel")):
        await query.answer("Откройте /birthdays заново.", show_alert=True)
        return
    ctx.user_data.pop("birthday_request")
    await query.answer()
    if action == "cancel":
        await query.edit_message_text("Рассылка отменена.")
        return
    buttons = InlineKeyboardMarkup([[InlineKeyboardButton("🎂 Указать дату", callback_data="bday:open")],
                                    [InlineKeyboardButton("Не хочу указывать", callback_data="bday:skip")]])
    sent = failed = 0
    for uid in draft[1]:
        if not birthday_invitable(load_state(), uid):
            continue
        try:
            await USER_BOT.send_message(int(uid), BIRTHDAY_INVITE, reply_markup=buttons)
        except Exception:
            failed += 1
        else:
            sent += 1
            async with lock:
                state = load_state()
                if uid in state["users"]:
                    state["users"][uid]["birthday_invited"] = True
                    save_state(state)
        await asyncio.sleep(.06)
    await query.edit_message_text(f"🎂 Запросов отправлено — {sent}. Не доставлено — {failed}. Статистика — /birthdays.")


async def birthday_reminders():
    now = datetime.fromtimestamp(time.time(), BIRTHDAY_TZ)
    if now.hour < 9:
        return
    state = load_state()
    for uid, user in state["users"].items():
        if not birthday_today(user.get("birthday"), now) or not gift_client(state, uid):
            continue
        for admin in ADMINS:
            current = load_state()
            u = current["users"].get(uid, {})
            if (not gift_client(current, uid) or not birthday_today(u.get("birthday"), now)
                    or u.get("birthday_notified", {}).get(str(admin)) == now.year):
                continue
            try:
                await ADMIN_BOT.send_message(admin, f"🎂 Сегодня день рождения у {user_name(current, uid)} · ID {uid}.\n"
                                             "Поздравьте клиента и выберите подарок.",
                                             reply_markup=InlineKeyboardMarkup([[birthday_greet(uid)]]))
            except Exception:
                log.warning("Не удалось доставить напоминание администратору %s", admin)
                continue
            async with lock:
                latest = load_state()
                if uid in latest["users"]:
                    latest["users"][uid].setdefault("birthday_notified", {})[str(admin)] = now.year
                    save_state(latest)
            await asyncio.sleep(.06)


# ---------- конец раздела подарков ----------


# ---------- день отзывов ----------

REVIEW_DAYS = 7
REVIEW_COUNT = 3
REVIEW_PRIVACY = ("Для рассылки выберите отзывы с разрешения авторов. Заранее закройте на скриншотах "
                  "имена, аватары, телефоны, ключи и другие личные данные.")
REVIEW_CONFIRM = ("Сверьте порядок фото и авторов. Клиенты получат три скриншота одним альбомом. "
                  "Бот не добавит к ним ID и подписи. Каждому автору начислим 7 дней на один конфиг. "
                  "Публикация возможна один раз в день.\n\n" + REVIEW_PRIVACY)
REVIEW_BUTTON = "✅ Разослать и выдать по 7 дней"
REVIEW_CAPTION = ("😂 День отзывов · AspentivVPN\n\n"
                  "Три отзыва, которые нас рассмешили. Спасибо авторам! "
                  "Каждому из них мы подарили 7 дней VPN 🎁")


def gift_device_days(state, uid, days):
    """Продлеваем один конфиг устройства, при отсутствии создаём его в пределах лимита."""
    mine = user_peers(state, uid)
    devices = [p for p in mine.values() if p.get("kind") not in ROUTER_KINDS]
    if devices or len(mine) >= MAX_PEERS:
        peer = max(devices or mine.values(), key=lambda p: p["until"])
        peer.update(until=max(peer["until"], time.time()) + days * DAY, warned=0)
        return peer, False
    _, peer = create_peer(state, uid, time.time() + days * DAY)
    return peer, True


def review_client(state, uid):
    return (uid in state["users"] and not is_admin(uid) and state["users"][uid].get("approved") is not False
            and not blocked_until(state, uid) and is_approved(state, uid))


def review_recipient(state, uid):
    """Настройка влияет только на получение альбома. Авторство и подарки независимы."""
    return review_client(state, uid) and not state["users"][uid].get("reviews_muted")


async def set_review_feed(query, arg):
    mode, _, uid = arg.partition(":")
    if mode not in ("on", "off") or not re.fullmatch(r"[1-9][0-9]{0,18}", uid) or is_admin(uid):
        await query.answer("Некорректная кнопка.", show_alert=True)
        return
    async with lock:
        with state_db() as db:
            state = load_state_from_db(db)
            user = state["users"].get(uid)
            if user is not None:
                if mode == "off":
                    user["reviews_muted"] = True
                    # Включение рассылки в будущем не должно возвращать старые альбомы.
                    for event in state.get("review_days", {}).values():
                        if uid in event["pending"]:
                            event["pending"].remove(uid)
                            event["total"] -= 1
                            if not event["pending"]:
                                event.pop("files", None)
                else:
                    user.pop("reviews_muted", None)
                save_state_in_db(db, state)
    if user is None:
        await query.answer("Клиент не найден.", show_alert=True)
        return
    await query.answer("Смешные отзывы отключены" if mode == "off" else "Смешные отзывы включены")
    await query.edit_message_text(user_card(state, uid), reply_markup=user_buttons(uid))


def check_review(state, items, item):
    uid = item["uid"]
    if not review_client(state, uid):
        return "Проверьте ID. Нужен клиент с открытым доступом."
    if any(other["uid"] == uid for other in items):
        return "Этот автор уже в подборке. Выберите трёх разных клиентов."
    if any(other["unique"] == item["unique"] for other in items):
        return "Этот скриншот уже в подборке. Пришлите другой."
    return None


def review_items(state, admin):
    return state.get("review_drafts", {}).get(str(admin), {}).get("items", [])


def review_controls(state, admin):
    draft = state["review_drafts"][str(admin)]
    items, token = draft["items"], draft["token"]
    rows = []
    lines = [f"😂 День отзывов · {len(items)} из {REVIEW_COUNT}", ""]
    for n, item in enumerate(items, 1):
        uid = item["uid"]
        lines.append(f"{n}. {user_name(state, uid)[:100]} · ID {uid}")
    if len(items) == REVIEW_COUNT:
        count = sum(review_recipient(state, uid) for uid in state["users"])
        lines.extend(["", f"Получателей на момент проверки: {count}.", REVIEW_CONFIRM])
        rows.append([InlineKeyboardButton(REVIEW_BUTTON, callback_data=f"reviews:go:{token}")])
    else:
        lines.extend(["Пришлите скриншоты по одному. В подписи к каждому фото укажите только Telegram ID "
                      "автора из раздела «Клиенты». Можно отправить фото, затем ID отдельным сообщением.",
                      f"Три разных автора получат по {REVIEW_DAYS} дней после вашего подтверждения.",
                      REVIEW_PRIVACY])
    if items:
        rows.append([InlineKeyboardButton(f"Убрать №{i+1}", callback_data=f"reviews:drop{i}:{token}")
                     for i in range(len(items))])
    rows.append([InlineKeyboardButton("Отменить подборку", callback_data=f"reviews:cancel:{token}")])
    return "\n".join(lines), InlineKeyboardMarkup(rows)


async def show_reviews(message, admin, state, ctx):
    ctx.user_data.pop("review_image", None)
    event = state.get("review_days", {}).get(fmt_day(time.time()))
    if event:
        ctx.user_data.pop("await", None)
        text, buttons = review_report(event)
        await message.reply_text(text, reply_markup=buttons)
        return
    items = review_items(state, admin)
    ctx.user_data["await"] = "reviews"
    if len(items) == REVIEW_COUNT:
        try:
            await ADMIN_BOT.send_media_group(int(admin), [InputMediaPhoto(item["file"]) for item in items])
        except Exception:
            _, controls = review_controls(state, admin)
            await message.reply_text("Не удалось показать альбом. Повторите /reviews или замените фото.",
                                     reply_markup=InlineKeyboardMarkup(controls.inline_keyboard[1:]))
            return
    text, buttons = review_controls(state, admin)
    await message.reply_text(text, reply_markup=buttons)


@admin_only
async def admin_reviews(update, ctx):
    admin = str(update.effective_user.id)
    async with lock:
        state = load_state()
        if fmt_day(time.time()) not in state.get("review_days", {}):
            state.setdefault("review_drafts", {}).setdefault(admin, {"items": [], "token": secrets.token_hex(8)})
            save_state(state)
    await show_reviews(update.message, admin, state, ctx)


@admin_only
async def review_image(update, ctx):
    msg = update.message
    if ctx.user_data.get("await") != "reviews":
        await msg.reply_text("Сначала откройте /reviews в админ-боте.")
        return
    ctx.user_data.pop("review_image", None)
    if msg.media_group_id:
        await msg.reply_text("Пришлите каждый отзыв отдельно с ID автора, без альбома.")
        return
    photo = msg.photo[-1] if msg.photo else msg.document
    if (photo.file_size or 0) > 8 * 1024 * 1024:
        await msg.reply_text("Отправьте скриншот размером до 8 МБ.")
        return
    if not msg.photo:
        if photo.mime_type not in ("image/png", "image/jpeg"):
            await msg.reply_text("Подходит фото или файл PNG/JPEG.")
            return
        try:
            data = await (await photo.get_file()).download_as_bytearray()
            converted = await ADMIN_BOT.send_photo(update.effective_user.id, io.BytesIO(data))
            photo = converted.photo[-1]
        except Exception:
            await msg.reply_text("Не удалось прочитать файл. Пришлите скриншот как фото.")
            return
    ctx.user_data["review_image"] = {"file": photo.file_id, "unique": photo.file_unique_id}
    await add_review(update, ctx, (msg.caption or "").strip())


async def add_review(update, ctx, uid):
    admin, msg = str(update.effective_user.id), update.message
    ctx.user_data["await"] = "reviews"
    image = ctx.user_data.get("review_image")
    if not image:
        await msg.reply_text("Сначала отправьте фото отзыва. Вернуться к подборке — /reviews.")
        return
    if not re.fullmatch(r"[1-9][0-9]{0,18}", uid):
        await msg.reply_text("Теперь отправьте Telegram ID автора этого скриншота одним числом.")
        return
    async with lock:
        state = load_state()
        draft = state.get("review_drafts", {}).get(admin)
        if not draft or len(draft["items"]) >= REVIEW_COUNT:
            error = "Подборка закрыта или заполнена. Откройте /reviews."
        else:
            item = dict(image, uid=uid)
            error = check_review(state, draft["items"], item)
            if not error:
                draft["items"].append(item)
                draft["token"] = secrets.token_hex(8)
                save_state(state)
    if error:
        await msg.reply_text(error)
        return
    await show_reviews(msg, admin, state, ctx)


async def commit_review_day(admin, token):
    """Одновременно применяем три подарка и записываем очередь рассылки."""
    async with lock:
        with state_db() as db:
            state = load_state_from_db(db)
            draft = state.get("review_drafts", {}).get(admin)
            day = fmt_day(time.time())
            if (not is_admin(admin) or not draft or draft["token"] != token or len(draft["items"]) != REVIEW_COUNT
                    or day in state.get("review_days", {})):
                return "Подборка уже обработана или устарела. Проверьте /reviews."
            items = draft["items"]
            for i, item in enumerate(items):
                error = check_review(state, items[:i], item)
                if error:
                    return f"Отзыв №{i+1}. {error} Проверьте /reviews."
            old = json.loads(json.dumps(state))
            rewards = {item["uid"]: gift_device_days(state, item["uid"], REVIEW_DAYS) for item in items}
            audience = [uid for uid in state["users"] if review_recipient(state, uid)]
            state.setdefault("review_days", {})[day] = {
                "admin": admin, "token": token, "created": int(time.time()),
                "winners": {uid: peer["name"] for uid, (peer, new) in rewards.items()},
                "files": [item["file"] for item in items] if audience else [], "pending": audience, "total": len(audience), "sent": 0}
            del state["review_drafts"][admin]
            apply_or_rollback(state, old)
            save_state_in_db(db, state)
    return day, rewards


async def notify_review_authors(rewards):
    failed = []
    for uid, (peer, new) in rewards.items():
        try:
            intro = "" if load_state()["users"].get(uid, {}).get("reviews_muted") else "Ваш отзыв попал в «День отзывов»! "
            await USER_BOT.send_message(int(uid), f"🎁 {intro}"
                                        f"Дарим {REVIEW_DAYS} дней VPN. {title(peer)} действует "
                                        f"до {fmt_date(peer['until'])}. Конфиги — /configs.", reply_markup=KEYBOARD)
            if new:
                await send_peer(int(uid), peer)
        except Exception:
            failed.append(uid)
            log.exception("не удалось уведомить автора %s", uid)
    return failed


async def broadcast_reviews(day):
    """Админский file_id нельзя отправить клиентским ботом. Загружаем файлы один раз на рассылку."""
    event = load_state()["review_days"][day]
    pending = event["pending"]
    if not pending:
        return event
    files = []
    for fid in event["files"]:
        file = await ADMIN_BOT.get_file(fid)
        files.append(bytes(await file.download_as_bytearray()))
    for uid in pending:
        current = load_state()
        if uid not in current["review_days"][day]["pending"]:
            continue
        eligible = review_recipient(current, uid)
        if eligible:
            media = [InputMediaPhoto(photo, caption=REVIEW_CAPTION if n == 0 else None,
                                     filename=f"review-{n+1}.jpg" if isinstance(photo, bytes) else None)
                     for n, photo in enumerate(files)]
            try:
                sent = await USER_BOT.send_media_group(int(uid), media)
            except Exception:
                log.warning("не удалось доставить подборку клиенту %s", uid)
                continue
            if isinstance(files[0], bytes):
                files = [msg.photo[-1].file_id for msg in sent]
        async with lock:
            state = load_state()
            event = state["review_days"][day]
            if uid not in event["pending"]:
                continue
            event["pending"].remove(uid)
            event["sent"] += int(eligible)
            if not event["pending"]:
                event.pop("files", None)
            save_state(state)
        await asyncio.sleep(0.18)
    return load_state()["review_days"][day]


def review_report(event):
    text = (f"🎁 По {REVIEW_DAYS} дней получили {len(event['winners'])} автора. "
            f"Альбом отправлен {event['sent']} из {event['total']} клиентов.")
    buttons = None
    if event["pending"]:
        text += f"\nОсталось доставить: {len(event['pending'])}. Повторная отправка не начислит дни заново."
        buttons = InlineKeyboardMarkup([[InlineKeyboardButton("Повторить недоставленные",
                                                              callback_data=f"reviews:retry:{event['token']}")]])
    return text, buttons


async def on_reviews_button(query, ctx, arg):
    admin = str(query.from_user.id)
    action, _, token = arg.partition(":")
    if action in ("cancel", "drop0", "drop1", "drop2"):
        async with lock:
            state = load_state()
            draft = state.get("review_drafts", {}).get(admin)
            ok = bool(draft and token == draft["token"])
            if ok and action == "cancel":
                del state["review_drafts"][admin]
            elif ok and int(action[-1]) < len(draft["items"]):
                draft["items"].pop(int(action[-1]))
                draft["token"] = secrets.token_hex(8)
            else:
                ok = False
            if ok:
                save_state(state)
        if not ok:
            await query.answer("Эта кнопка устарела. Откройте /reviews.", show_alert=True)
            return
        await query.answer()
        ctx.user_data.pop("await", None)
        ctx.user_data.pop("review_image", None)
        await query.edit_message_text("Подборка отменена." if action == "cancel" else "Отзыв убран.")
        if action != "cancel":
            await show_reviews(query.message, admin, state, ctx)
        return
    await query.answer()
    failed = []
    if action == "go":
        try:
            result = await commit_review_day(admin, token)
        except Exception:
            log.exception("ошибка выдачи подарков за отзывы")
            await query.message.reply_text("Рассылка не началась. Проверьте подборку через /reviews.")
            return
        if isinstance(result, str):
            await query.message.reply_text(result)
            return
        day, rewards = result
        ctx.user_data.pop("await", None)
        ctx.user_data.pop("review_image", None)
        failed = await notify_review_authors(rewards)
    elif action == "retry":
        events = load_state().get("review_days", {})
        day = next((d for d, e in events.items() if e["token"] == token and e["pending"]), None)
        if day is None:
            await query.message.reply_text("Нет недоставленных отзывов по этой кнопке.")
            return
    else:
        return
    try:
        await query.edit_message_text("Подарки выданы. Рассылаю альбом…")
    except Exception:
        log.warning("не удалось обновить экран рассылки")
    try:
        event = await broadcast_reviews(day)
    except Exception:
        log.exception("рассылка отзывов прервана")
        event = load_state()["review_days"][day]
    text, buttons = review_report(event)
    if failed:
        text += "\nЛичное уведомление не доставлено авторам с ID " + ", ".join(failed)
    await query.message.reply_text(text, reply_markup=buttons or ADMIN_KEYBOARD)


# ---------- откуда узнали о сервисе ----------

SOURCE_DAYS = 14
SOURCE_QUESTION = (
    "Откуда вы узнали об AspentivVPN?\n"
    "Например, из ответа нейросети, от друга или из Telegram-канала. Укажите название, если помните.\n\n"
    f"🎁 За скриншот администратор может подарить {SOURCE_DAYS} дней на один конфиг. "
    "Участие добровольное. Свой ответ и статус можно посмотреть в /source."
)
SOURCE_SKIP = InlineKeyboardMarkup([[InlineKeyboardButton("Пропустить", callback_data="src:skip")]])
SOURCE_INVITE = InlineKeyboardMarkup([
    [InlineKeyboardButton("✍️ Ответить", callback_data="src:write")],
    [InlineKeyboardButton("Пропустить", callback_data="src:skip")],
])
SOURCE_IMAGE = (
    "Спасибо, ответ записан! Для участия в акции пришлите один скриншот, где видно упоминание AspentivVPN. "
    "Закройте имена, номера телефонов и личную переписку. Не присылайте чеки и ключи VPN.\n\n"
    "Подойдёт фото или файл PNG/JPEG до 8 МБ. Перед отправкой администратору бот попросит подтверждение."
)
SOURCE_LATER = InlineKeyboardMarkup([
    [InlineKeyboardButton("Оставить только ответ", callback_data="src:skip")],
    [InlineKeyboardButton("Изменить ответ", callback_data="src:write")],
])


def source_record(state, uid):
    return state["users"].get(str(uid), {}).get("source", {})


def source_open(state, uid):
    return (not is_admin(uid) and not blocked_until(state, uid) and is_approved(state, uid)
            and source_record(state, uid).get("status") in ("new", "invited", "answered", "retry"))


def leave_source(ctx):
    if (ctx.user_data.get("await") or "").startswith("source:"):
        ctx.user_data.pop("await")
    ctx.user_data.pop("source_photo", None)


async def invite_source(uid, ctx=None):
    """После /start или одобрения доступа. Существующих клиентов в акцию не включаем."""
    async with lock:
        state = load_state()
        entry = source_record(state, uid)
        if entry.get("status") != "new" or not source_open(state, uid):
            return
        entry["status"] = "invited"
        save_state(state)
    hint = "Напишите ответ одним сообщением." if ctx is not None else "Чтобы написать ответ, нажмите «Ответить»."
    await USER_BOT.send_message(int(uid), f"{SOURCE_QUESTION}\n\n{hint}", reply_markup=SOURCE_INVITE)
    if ctx is not None:
        ctx.user_data["await"] = "source:text"


def source_prompt(state, uid, ctx, write=False):
    leave_source(ctx)
    entry = source_record(state, uid)
    if not source_open(state, uid):
        status = {"pending": "⏳ Скриншот на проверке. Бот сообщит о решении.",
                  "approved": f"✅ Вы уже получили {SOURCE_DAYS} дней. Срок конфига — /configs.",
                  "rejected": "Администратор отклонил заявку. По вопросам напишите в /support."}
        return status.get(entry.get("status"), "Эта акция доступна только новым клиентам."), None
    if entry.get("text") and not write:
        ctx.user_data["await"] = "source:image"
        return f"Ваш ответ: {entry['text']}\n\n{SOURCE_IMAGE}", SOURCE_LATER
    ctx.user_data["await"] = "source:text"
    return SOURCE_QUESTION + "\n\nНапишите ответ одним сообщением, до 200 символов.", SOURCE_SKIP


async def source_cmd(update, ctx):
    state = load_state()
    if not await gate(update, ctx, state):
        return
    text, buttons = source_prompt(state, update.effective_user.id, ctx)
    await update.message.reply_text(text, reply_markup=buttons)


async def source_answer(update, ctx):
    uid, msg = update.effective_user.id, update.message
    text = " ".join(msg.text.split())
    if text.lower() in ("отмена", "пропустить", "cancel"):
        leave_source(ctx)
        await msg.reply_text("Вернуться к вопросу можно через /source.")
        return
    if ctx.user_data.get("await") != "source:text":
        await msg.reply_text("Пришлите один скриншот или откройте /source, чтобы изменить ответ.")
        return
    if not 2 <= len(text) <= 200:
        await msg.reply_text("Напишите от 2 до 200 символов.", reply_markup=SOURCE_SKIP)
        return
    async with lock:
        state = load_state()
        if source_open(state, uid):
            source_record(state, uid).update(text=text, status="answered", answered=int(time.time()))
            save_state(state)
    prompt, buttons = source_prompt(state, uid, ctx)
    await msg.reply_text(prompt, reply_markup=buttons)


async def source_image(update, ctx):
    msg, uid = update.message, update.effective_user.id
    state = load_state()
    if not source_open(state, uid):
        prompt, buttons = source_prompt(state, uid, ctx)
        await msg.reply_text(prompt, reply_markup=buttons)
        return
    if ctx.user_data.get("await") == "source:text":
        await msg.reply_text("Сначала напишите, откуда узнали о нас.", reply_markup=SOURCE_SKIP)
        return
    valid_file = msg.document and msg.document.mime_type in ("image/png", "image/jpeg")
    if msg.media_group_id or not (msg.photo or valid_file):
        await msg.reply_text("Отправьте один скриншот как фото или файл PNG/JPEG, без альбома.")
        return
    image = msg.photo[-1] if msg.photo else msg.document
    if (image.file_size or 0) > 8 * 1024 * 1024:
        await msg.reply_text("Размер скриншота должен быть до 8 МБ.")
        return
    token = secrets.token_hex(6)
    ctx.user_data["source_photo"] = (token, image.file_id)
    await msg.reply_text(
        f"Отправить этот скриншот администратору с ответом «{source_record(state, uid)['text']}»? "
        "Проверьте, что личные данные скрыты.",
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("✅ Отправить на проверку", callback_data=f"src:send:{token}")],
            [InlineKeyboardButton("Отмена", callback_data="src:skip")]]))


async def source_button(query, ctx, arg):
    uid = query.from_user.id
    if arg == "skip":
        leave_source(ctx)
        await query.edit_message_text("Вернуться к вопросу можно через /source.")
        return
    if arg == "write":
        leave_ticket(ctx)
        text, buttons = source_prompt(load_state(), uid, ctx, write=True)
        await query.edit_message_text(text, reply_markup=buttons)
        return
    draft = ctx.user_data.get("source_photo")
    if not draft or arg != f"send:{draft[0]}" or ctx.user_data.get("await") != "source:image":
        await query.edit_message_text("Эта кнопка устарела. Проверьте статус в /source.")
        return
    token, file_id = draft
    leave_source(ctx)
    async with lock:
        state = load_state()
        entry = source_record(state, uid)
        accepted = source_open(state, uid) and bool(entry.get("text"))
        if accepted:
            entry.update(status="pending", token=token, photo=file_id, submitted=int(time.time()))
            save_state(state)
    if not accepted:
        await query.edit_message_text("Заявка недоступна. Проверьте статус в /source.")
        return
    # В базе только file_id клиентского бота до решения. При сбое заявка доступна через /sources.
    for admin in ADMINS:
        try:
            await send_source_review(admin, uid, state)
        except Exception:
            log.exception("не удалось отправить скриншот источника админу %s", admin)
    await query.edit_message_text("⏳ Заявка принята. После проверки бот сообщит о решении. Статус — /source.")


async def send_source_review(admin, uid, state):
    entry = source_record(state, uid)
    caption = (f"🎁 Откуда узнали · {fmt_date(entry['submitted'])}\n"
               f"{user_name(state, uid)[:150]} · ID {uid}\nОтвет клиента: {entry['text']}")
    suffix = f"{uid}:{entry['token']}"
    buttons = InlineKeyboardMarkup([
        [InlineKeyboardButton(f"🎁 Выдать {SOURCE_DAYS} дней", callback_data=f"origin:yes:{suffix}")],
        [InlineKeyboardButton("🔄 Другой скриншот", callback_data=f"origin:retry:{suffix}"),
         InlineKeyboardButton("❌ Отклонить", callback_data=f"origin:no:{suffix}")]])
    try:
        file = await USER_BOT.get_file(entry["photo"])
        data = await file.download_as_bytearray()
        await ADMIN_BOT.send_photo(int(admin), photo=io.BytesIO(data), caption=caption, reply_markup=buttons)
    except Exception:
        log.warning("скриншот клиента %s не доставлен, доступна повторная проверка", uid)
        await ADMIN_BOT.send_message(int(admin), caption + "\nСкриншот не загрузился. Повторите /sources.",
                                     reply_markup=InlineKeyboardMarkup([buttons.inline_keyboard[1]]))


@admin_only
async def admin_sources(update, ctx):
    state = load_state()
    answers = [(uid, u["source"]) for uid, u in state["users"].items() if u.get("source", {}).get("text")]
    pending = [uid for uid, entry in answers if entry["status"] == "pending"]
    given = sum(entry["status"] == "approved" for _, entry in answers)
    lines = [f"Откуда узнали · ответов {len(answers)}, на проверке {len(pending)}, выдано подарков {given}."]
    if answers:
        lines.append("\nПоследние ответы")
        for uid, entry in sorted(answers, key=lambda row: row[1]["answered"], reverse=True)[:8]:
            lines.append(f"ID {uid} · {entry['text']}")
    await update.message.reply_text("\n".join(lines), link_preview_options=LinkPreviewOptions(is_disabled=True))
    for uid in pending:
        await send_source_review(update.effective_user.id, uid, state)


async def decide_source(admin, verdict, uid, token):
    """Статус и срок сохраняем вместе. Старые кнопки и второй администратор не дублируют подарок."""
    async with lock:
        with state_db() as db:
            state = load_state_from_db(db)
            entry = source_record(state, uid)
            if (not is_admin(admin) or verdict not in ("yes", "no", "retry")
                    or entry.get("status") != "pending" or entry.get("token") != token):
                return None
            peer, new = None, False
            if verdict == "yes":
                if blocked_until(state, uid) or not is_approved(state, uid) or is_admin(uid):
                    return "blocked"
                old = json.loads(json.dumps(state))
                peer, new = gift_device_days(state, uid, SOURCE_DAYS)
                entry["reward"] = peer["name"]
                apply_or_rollback(state, old)
            entry.update(status={"yes": "approved", "no": "rejected", "retry": "retry"}[verdict],
                         reviewed=int(time.time()), admin=str(admin))
            entry.pop("photo", None)
            entry.pop("token", None)
            save_state_in_db(db, state)
    return peer, new


async def review_source(query, arg):
    verdict, _, rest = arg.partition(":")
    uid, _, token = rest.partition(":")
    try:
        result = await decide_source(query.from_user.id, verdict, uid, token)
    except Exception:
        log.exception("не удалось обработать заявку на подарок %s", uid)
        await query.answer("Ошибка выдачи. Проверьте заявку в /sources.", show_alert=True)
        return
    if result is None:
        await query.answer("Заявка уже рассмотрена или кнопка устарела.", show_alert=True)
        return
    if result == "blocked":
        await query.answer("У клиента нет доступа. Подарок не выдан.", show_alert=True)
        return
    peer, new = result
    if peer:
        outcome = f"🎁 +{SOURCE_DAYS} дней · {title(peer)} до {fmt_date(peer['until'])}"
        notice = f"Спасибо за скриншот! {outcome}. Открыть конфиг — /configs."
    elif verdict == "retry":
        outcome = "Запрошен другой скриншот"
        notice = "Администратор попросил другой скриншот. Откройте /source и пришлите новое фото."
    else:
        outcome = "Заявка отклонена"
        notice = f"Администратор отклонил заявку на {SOURCE_DAYS} дней за скриншот. По вопросам — /support."
    try:
        await query.answer()
    except Exception:
        log.warning("истёк ответ на кнопку проверки источника")
    try:
        await USER_BOT.send_message(int(uid), notice, reply_markup=KEYBOARD)
        if new:
            await send_peer(int(uid), peer)
    except Exception:
        outcome += "\nНе удалось доставить сообщение клиенту."
        log.exception("не удалось уведомить клиента %s о решении", uid)
    if query.message.photo:
        await query.edit_message_caption(f"{query.message.caption}\n\n{outcome}")
    else:
        await query.edit_message_text(f"{query.message.text}\n\n{outcome}")


def payment_buttons(pid):
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("✅ Одобрить", callback_data=f"ok:{pid}"),
        InlineKeyboardButton("❌ Отклонить", callback_data=f"no:{pid}"),
    ]])


def access_buttons(uid):
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("✅ Пустить", callback_data=f"acc:yes:{uid}"),
        InlineKeyboardButton("❌ Отказать", callback_data=f"acc:no:{uid}"),
    ]])


def user_buttons(uid):
    """Кнопки под карточкой клиента; если конфигов несколько, бот спросит, с каким из них работать."""
    copy = InlineKeyboardButton(f"📋 ID {uid}", copy_text=CopyTextButton(str(uid)))
    back = [InlineKeyboardButton("⬅️ К списку", callback_data="usrb:")]
    if is_admin(uid):
        return InlineKeyboardMarkup([[copy], back])
    state = load_state()
    rev = state["users"].get(str(uid), {}).get("ban_version", 0)
    if full_banned(state, uid):
        return InlineKeyboardMarkup([
            [InlineKeyboardButton("🔓 Снять полный бан", callback_data=f"fban:lift:{uid}:{rev}")], [copy], back])
    rows = [[
        InlineKeyboardButton("➕ Продлить", callback_data=f"uact:ext:{uid}"),
        InlineKeyboardButton("⛔️ Отключить", callback_data=f"uact:take:{uid}"),
    ], [
        InlineKeyboardButton("🏓 Пинг", callback_data=f"uact:png:{uid}"),
        InlineKeyboardButton("💰 Деньги", callback_data=f"money:{uid}"),
    ]]
    muted = state["users"].get(str(uid), {}).get("reviews_muted")
    rows.append([InlineKeyboardButton("🔔 Показывать смешные отзывы", callback_data=f"revfeed:on:{uid}") if muted
                 else InlineKeyboardButton("🔕 Скрыть смешные отзывы", callback_data=f"revfeed:off:{uid}")])
    rows.append([InlineKeyboardButton("✅ Разблокировать", callback_data=f"unblk:{uid}") if blocked_until(state, uid)
                 else InlineKeyboardButton("🚫 Заблокировать VPN", callback_data=f"blk:{uid}")])
    rows.append([InlineKeyboardButton("⛔ Полный бан", callback_data=f"fban:ask:{uid}:{rev}")])
    if state["users"].get(str(uid), {}).get("support_ban_until", 0) > time.time():
        rows.append([InlineKeyboardButton("🔓 Снять бан за спам", callback_data=f"unspam:{uid}")])
    if gift_client(state, str(uid)):
        rows.append([InlineKeyboardButton("🎁 Подарить", callback_data=f"giftto:{uid}")])
    return InlineKeyboardMarkup(rows + [[copy], back])


async def full_ban_button(query, arg):
    action, _, rest = arg.partition(":")
    uid, _, version = rest.partition(":")
    if (not is_admin(query.from_user.id) or not re.fullmatch(r"[1-9][0-9]{0,18}", uid)
            or is_admin(uid) or action not in ("ask", "lift", "ban", "unban")):
        await query.answer("Действие недоступно.", show_alert=True)
        return
    enable = action in ("ask", "ban")
    confirm = action in ("ban", "unban")
    async with lock:
        applied = False
        try:
            with state_db() as db:
                state = load_state_from_db(db)
                u = state["users"].get(uid)
                valid = (u is not None and version == str(u.get("ban_version", 0))
                         and full_banned(state, uid) != enable)
                if valid and confirm:
                    old = json.loads(json.dumps(state))
                    if enable:
                        u["full_ban"] = {"admin": str(query.from_user.id), "at": int(time.time())}
                    else:
                        u.pop("full_ban")
                    u["ban_version"] = int(version) + 1
                    apply_or_rollback(state, old)
                    applied = True
                    save_state_in_db(db, state)
        except Exception:
            if applied:
                write_server_conf(old)
            raise
    if not valid:
        await query.answer("Карточка устарела. Откройте клиента заново.", show_alert=True)
        return
    if confirm:
        if enable and USER_APP is not None:
            USER_APP.drop_user_data(int(uid))
        await query.answer("Полный бан включён." if enable else "Полный бан снят.")
        await query.edit_message_text(user_card(state, uid), reply_markup=user_buttons(uid))
        return
    await query.answer()
    label = "⛔ Включить полный бан" if enable else "🔓 Снять полный бан"
    info = ("Отключатся все конфиги, команды, платежи, поддержка и рассылки до ручного снятия бана. "
            "Баланс сохранится. Сроки продолжат идти." if enable else
            "Клиент снова сможет пользоваться ботом и действующими конфигами. Отдельные ограничения сохранятся.")
    await query.edit_message_text(
        f"{label}?\n{user_name(state, uid)} · ID {uid}\n\n{info}",
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton(label, callback_data=f"fban:{'ban' if enable else 'unban'}:{uid}:{version}")],
            [InlineKeyboardButton("Отмена", callback_data=f"uc:{uid}")]]))


async def set_block(uid, until):
    """Блокирует (until > 0) или разблокирует клиента; VPN включается/выключается сразу."""
    async with lock:
        state = load_state()
        old_state = json.loads(json.dumps(state))
        u = state["users"].setdefault(str(uid), {"name": str(uid)})
        if until:
            u["blocked_until"] = int(until)
        else:
            u.pop("blocked_until", None)
        apply_or_rollback(state, old_state)
        save_state(state)
    try:
        await USER_BOT.send_message(int(uid), blocked_text(until) if until else "✅ Доступ разблокирован — VPN снова работает.")
    except Exception:
        pass


def user_card(state, uid, hs=None):
    """Одно сообщение на клиента: все его конфиги со сроками, подключением и оператором."""
    hs = last_handshakes() if hs is None else hs
    lines = [f"{user_name(state, uid)} · ID {uid}", f"Подписка: {tier(state, uid)}"]
    u = state["users"].get(str(uid), {})
    if not is_admin(uid) and not full_banned(state, uid):
        lines.append("🔕 Смешные отзывы отключены" if u.get("reviews_muted") else "🔔 Смешные отзывы включены")
    if u.get("source", {}).get("text"):
        lines.append(f"Откуда узнал: {u['source']['text']}")
    extra = []
    bu = blocked_until(state, uid)
    if full_banned(state, uid):
        lines.append("⛔ ПОЛНЫЙ БАН · VPN и бот отключены до ручной разблокировки")
        bu = u.get("blocked_until", 0)
    if bu > time.time():
        lines.append("🚫 ЗАБЛОКИРОВАН" + (" навсегда" if bu >= FOREVER else f" до {fmt_date(bu)}") + " — VPN не работает")
    if u.get("support_ban_until", 0) > time.time():
        lines.append(f"🔇 Обращения запрещены за спам до {fmt_date(u['support_ban_until'])}")
    if u.get("balance"):
        extra.append(f"💰 {u['balance']} ₽")
    if u.get("ref_count"):
        extra.append(f"👥 привёл {u['ref_count']}")
    if u.get("ref"):
        extra.append(f"пришёл от {user_name(state, u['ref'])} (ID {u['ref']})")
    if extra:
        lines.append(" · ".join(extra))
    for pub, p in sorted(user_peers(state, uid).items(), key=lambda kv: kv[1]["name"]):
        icon = "📡" if p.get("kind") in ROUTER_KINDS else "📱"
        lines.append(f"\n{icon} {title(p)} — {peer_status(p)}")
        extra = []
        if peer_active(p):
            h = hs.get(pub, 0)
            extra.append("🔌 подключён сейчас" if is_online(h)
                         else f"💤 не подключён, последний раз: {fmt_date(h) if h else 'ни разу'}")
        if p.get("op") in OPERATORS:
            extra.append(f"📶 {OPERATORS[p['op']]}")
        if extra:
            lines.append("    " + " · ".join(extra))
    return "\n".join(lines)


def extend_buttons(pub):
    """На сколько продлить: быстрые варианты или своё число дней."""
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(f"+{d} дн.", callback_data=f"exd:{d}:{pub}") for d in (7, 30, 90, 365)],
        [InlineKeyboardButton("✏️ Своё число дней", callback_data=f"exc:{pub}"),
         InlineKeyboardButton("⬅️ Назад", callback_data=f"exb:{pub}")],
    ])


async def extend_peer(pub, days):
    """Продление конфига администратором на любое число дней (клиенту приходит уведомление)."""
    peer = load_state()["peers"].get(pub)
    if not peer:
        return "Конфиг удалён."
    return await grant(int(peer["user"]), pub, days, paid=False)


async def check_peer(pub, peer):
    """Проверка связи с конфигом: когда было рукопожатие, трафик и пинг от сервера до устройства."""
    iface = peer_iface(peer)[0]
    handshake = rx = tx = 0
    for line in run(["awg", "show", iface, "dump"]).splitlines()[1:]:
        f = line.split("\t")
        if f[0] == pub:
            handshake, rx, tx = int(f[4]), int(f[5]), int(f[6])
    head = f"🏓 {title(peer)}\n"
    if not peer_active(peer):
        return head + "⚪️ Срок закончился — конфиг отключён на сервере."
    # Рукопожатие повторяется каждые 2 минуты, пока туннель включён.
    if not handshake or time.time() - handshake > 180:
        when = "ни разу" if not handshake else f"последний раз {fmt_date(handshake)}"
        return head + (f"🔴 Сейчас не подключён (подключался {when}).\n\n"
                       "Включите VPN в приложении и нажмите «🏓 Пинг» ещё раз.")
    proc = await asyncio.create_subprocess_exec(
        "ping", "-c", "5", "-i", "0.3", "-W", "2", "-q", peer["ip"],
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    out = (await proc.communicate())[0].decode()
    loss = next((w for w in out.replace(",", " ").split() if w.endswith("%")), "?")
    rtt = next((line.split("=")[1].split("/")[1] for line in out.splitlines() if "min/avg" in line), None)
    text = head + f"🟢 Подключён, трафик: ↓{tx / 2**20:.0f} МБ ↑{rx / 2**20:.0f} МБ\n"
    if rtt is None:
        return text + ("Пинг: устройство не ответило. Так бывает на iPhone и при экономии батареи — "
                       "если сайты открываются, всё в порядке.")
    ms = round(float(rtt))
    grade = "отлично" if ms < 80 else "нормально" if ms < 150 else "высокий — возможны лаги в играх и звонках"
    return text + f"Пинг до сервера: {ms} мс ({grade}), потери: {loss}"


def grant_in_state(state, uid, target, days, paid):
    state["users"].setdefault(str(uid), {"name": str(uid)})["approved"] = True
    if target in KIND_BY_TARGET:
        _, peer = create_peer(state, uid, time.time() + days * DAY, KIND_BY_TARGET[target])
    else:
        peer = state["peers"][target]
        peer["until"] = max(peer["until"], time.time()) + days * DAY
        peer["warned"] = 0
        if paid:
            peer["paid"] = True
    return peer


async def grant(uid, target, days, paid=True):
    async with lock:
        state = load_state()
        if target not in KIND_BY_TARGET and target not in user_peers(state, uid):
            return "Конфиг уже удалён клиентом — продлевать нечего."
        old_state = json.loads(json.dumps(state))
        peer = grant_in_state(state, uid, target, days, paid)
        apply_or_rollback(state, old_state)
        save_state(state)
    return await deliver_grant(uid, target, peer, paid)


async def deliver_grant(uid, target, peer, paid):
    head = "Оплата подтверждена!" if paid else "Подарок от администратора!"
    try:
        if target in KIND_BY_TARGET:
            await USER_BOT.send_message(uid, f"{head} Ваш новый конфиг {title(peer)} "
                                             f"активен до {fmt_date(peer['until'])}:", reply_markup=KEYBOARD)
            await send_peer(uid, peer)
        else:
            await USER_BOT.send_message(uid, f"{head} {title(peer)} продлён до "
                                             f"{fmt_date(peer['until'])}. Если он уже есть в приложении — "
                                             "просто включите его.", reply_markup=KEYBOARD)
        sent = ""
    except Exception:
        log.exception("не удалось отправить клиенту %s", uid)
        sent = "\nКлиенту написать не удалось — он ещё не нажимал /start в клиентском боте."
    if paid:
        try:
            await referral_credit(uid)
        except Exception:
            log.exception("приглашение не засчиталось")
    return f"{title(peer)}: {peer_status(peer)}{sent}"


async def take(pub):
    async with lock:
        state = load_state()
        old_state = json.loads(json.dumps(state))
        peer = state["peers"].get(pub)
        if peer:
            peer["until"] = 0
            apply_or_rollback(state, old_state)
            save_state(state)
        return peer


@admin_only
async def admin_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "Админ-панель aspentiv.\n\n"
        "Скриншоты оплат приходят сюда сами — с кнопками «Одобрить» / «Отклонить». "
        "После одобрения клиент сразу получает новый конфиг или продление.\n\n"
        f"{ABTN_PAY} — неразобранные оплаты и запросы доступа\n"
        f"{ABTN_REVIEWS} — выбрать три отзыва, разослать альбом и выдать по 7 дней (/reviews)\n"
        f"{ABTN_SOURCE} — ответы новых клиентов и проверка скриншотов (/sources)\n"
        f"{ABTN_USERS} — клиенты и их конфиги: продлить, отключить, удалить неоплаченные; кто ждёт решения\n"
        f"{ABTN_BIRTHDAYS} — именинники и запрос дат у клиентов (/birthdays)\n"
        f"{ABTN_GIFTS} — поздравление с днями Pro и VPN одному клиенту или всем (/gifts)\n"
        f"{ABTN_GIVE} — начислить (или списать) деньги на баланс клиента по ID\n"
        f"{ABTN_STATS} — кто подключён и трафик\n"
        f"{ABTN_FORECAST} — ближайшие оплаты и сколько придёт, если все продлят\n"
        f"{ABTN_GIVEAWAY} — розыгрыш дней VPN: победители, срок, досрочно завершить или отменить\n"
        f"{ABTN_RESEND} — отправить всем клиентам актуальные файлы их конфигов\n"
        f"{ABTN_NEWS} — написать всем клиентам, что нового (попадёт в «{BTN_NEWS}»)\n"
        f"{ABTN_TICKETS} — обращения клиентов: ответить, дать конфиг, вернуть деньги, отклонить\n\n"
        "Команды: /send ID текст — написать клиенту, /broadcast текст — написать всем, "
        "/backup — бэкап сейчас (и так приходит каждую ночь), /restore — восстановить из бэкапа."
        + waiting_line(load_state()),
        reply_markup=ADMIN_KEYBOARD)


@admin_only
async def admin_pending(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await send_waiting(update.message)


async def send_waiting(message):
    """Запросы доступа и непроверенные оплаты — отдельными сообщениями с кнопками решения."""
    state = load_state()
    waiting, pending = waiting_items(state)
    for uid in waiting:
        await message.reply_text(f"🙋 Запрос доступа\n{user_name(state, uid)}\nID {uid}",
                                        reply_markup=access_buttons(uid))
    if not pending and not waiting:
        await message.reply_text("Никто не ждёт: запросов доступа и неразобранных оплат нет.")
        return
    for pid, p in pending:
        caption = (f"Оплата №{pid} от {fmt_date(p['created'])}\n{user_name(state, p['user'])}\nID {p['user']}\n"
                   f"За: {target_label(state, p.get('target', NEW))}")
        if p.get("target") == TOPUP:
            caption += f"\nСумма — {p['price']} ₽\n" + p.get("ocr_note", "")
        if p.get("document"):
            await message.reply_document(p["document"], caption=caption, reply_markup=payment_buttons(pid))
        elif p.get("photo"):
            await message.reply_photo(p["photo"], caption=caption, reply_markup=payment_buttons(pid))
        else:
            await message.reply_text(caption, reply_markup=payment_buttons(pid))


def last_handshakes():
    """Время последнего рукопожатия каждого конфига на сервере: {публичный ключ: unix-время, 0 — ни разу}."""
    result = {}
    for iface in [IFACE] + ([ROUTER_IFACE] if plain_routers() else []):
        try:
            dump = run(["awg", "show", iface, "dump"])
        except Exception:
            continue
        for line in dump.splitlines()[1:]:
            f = line.split("\t")
            result[f[0]] = int(f[4])
    return result


def is_online(handshake):
    # Пока туннель включён, рукопожатие повторяется каждые 2 минуты.
    return bool(handshake) and time.time() - handshake < 180


def user_groups(state):
    """Конфиги по группам: действующие (подключены сейчас и нет), закончившиеся или неоплаченные;
    и клиенты без конфигов."""
    active = sorted(((k, p) for k, p in state["peers"].items() if peer_active(p)), key=lambda kv: kv[1]["until"])
    hs = last_handshakes()
    off = sorted(((k, p) for k, p in state["peers"].items() if not peer_active(p)), key=lambda kv: -kv[1]["until"])
    with_peers = {p["user"] for p in state["peers"].values()}
    none = [uid for uid in state["users"] if uid not in with_peers and not is_admin(uid)]
    return {"act": active, "on": [kv for kv in active if is_online(hs.get(kv[0], 0))],
            "idle": [kv for kv in active if not is_online(hs.get(kv[0], 0))], "off": off, "none": none, "hs": hs}


def waiting_line(state):
    """Строка для приветствия админа: кто ждёт решения (пусто — никто)."""
    waiting, pending = waiting_items(state)
    if not waiting and not pending:
        return "\n\n✅ Никто не ждёт решения."
    parts = []
    if waiting:
        parts.append(f"запросов доступа: {len(waiting)}")
    if pending:
        parts.append(f"оплат на проверке: {len(pending)}")
    return f"\n\n🙋 Ждут решения — {', '.join(parts)}. Показать: «⏳ Оплаты»."


WAIT_REMIND_AFTER = 3600       # напомнить, если ждут дольше часа
WAIT_REMIND_EVERY = 3 * 3600   # и не чаще раза в 3 часа


async def waiting_loop():
    """Напоминание админам: запрос доступа или оплата ждут решения дольше часа."""
    last = 0
    while True:
        await asyncio.sleep(900)
        try:
            state = load_state()
            waiting, pending = waiting_items(state)
            now = time.time()
            old = [u for u in waiting if now - state["users"][u].get("requested", now) > WAIT_REMIND_AFTER] + \
                  [pid for pid, p in pending if now - p.get("created", now) > WAIT_REMIND_AFTER]
            if not old or now - last < WAIT_REMIND_EVERY:
                continue
            last = now
            await notify_admins(f"⏰ Ждут вашего решения больше часа: {len(waiting) + len(pending)}"
                                f" ({len(waiting)} запросов доступа, {len(pending)} оплат).",
                                InlineKeyboardMarkup([[InlineKeyboardButton("🙋 Показать", callback_data="usrw:")]]))
        except Exception:
            log.exception("напоминание о заявках не удалось")


def waiting_items(state):
    """Кто ждёт решения админа: запросы доступа и непроверенные оплаты."""
    pending = [(pid, p) for pid, p in state["payments"].items() if p["status"] == "pending"]
    waiting = [uid for uid, u in state["users"].items()
               if u.get("requested") and "approved" not in u and not full_banned(state, uid) and not is_approved(state, uid)]
    return waiting, pending


AUTODEL_DAYS = 5


def stale_peers(state, days=0):
    """Неоплаченные и закончившиеся конфиги, которые можно удалить: срок кончился больше days дней назад
    (неоплаченные — созданы больше days дней назад). Конфиги с непроверенной оплатой продления не трогаем."""
    now = time.time()
    paying = {p.get("target") for p in state["payments"].values() if p["status"] == "pending"}
    result = []
    for pub, p in state["peers"].items():
        if is_admin(p["user"]) or peer_active(p) or pub in paying:
            continue
        since = p["until"] or p.get("made", 0)
        if days == 0 or (since and now - since >= days * DAY):
            result.append(pub)
    return result


def remove_peers(state, pubs):
    for pub in pubs:
        state["peers"].pop(pub, None)


def users_menu(state):
    g = user_groups(state)
    waiting, pending = waiting_items(state)
    rows = []
    if waiting or pending:
        rows.append([InlineKeyboardButton(f"🙋 Ждут решения ({len(waiting) + len(pending)})", callback_data="usrw:")])
    rows += [
        [InlineKeyboardButton(f"🟢 Действуют ({len(g['act'])})", callback_data="usr:act")],
        [InlineKeyboardButton(f"⚪️ Закончились / не оплачены ({len(g['off'])})", callback_data="usr:off")],
        [InlineKeyboardButton(f"👤 Без конфига ({len(g['none'])})", callback_data="usr:none")],
    ]
    return f"👥 Клиентов: {len(state['users'])}. Кого показать?", InlineKeyboardMarkup(rows)


def cleanup_buttons(state):
    auto = state["settings"].get("autodel")
    stale = stale_peers(state)
    rows = []
    if stale:
        rows.append([InlineKeyboardButton(f"🗑 Удалить все неоплаченные ({len(stale)})", callback_data="cln:ask")])
    rows.append([InlineKeyboardButton(
        f"⏰ Автоудаление через {AUTODEL_DAYS} дн.: {'✅ вкл' if auto else '❌ выкл'}", callback_data="cln:auto")])
    return rows


@admin_only
async def admin_users(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    text, buttons = users_menu(load_state())
    await update.message.reply_text(text, reply_markup=buttons)


USERS_PAGE = 15


def group_users(state, groups, group):
    """ID клиентов группы в порядке их конфигов (у кого срок кончается раньше — выше)."""
    if group == "none":
        return list(groups["none"])
    return list(dict.fromkeys(p["user"] for _, p in groups["act" if group == "all" else group]))


async def show_user_group(query, ctx, group, page=0):
    """Список клиентов группы кнопками — в том же сообщении, по USERS_PAGE на страницу."""
    state = load_state()
    groups = user_groups(state)
    if group == "act":
        await query.edit_message_text(f"🟢 Действуют: {len(groups['act'])}. Кого показать?", reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton(f"🔌 Подключены сейчас ({len(groups['on'])})", callback_data="usr:on")],
            [InlineKeyboardButton(f"💤 Не подключены ({len(groups['idle'])})", callback_data="usr:idle")],
            [InlineKeyboardButton(f"📋 Все действующие ({len(groups['act'])})", callback_data="usr:all")],
            [InlineKeyboardButton("⬅️ Группы", callback_data="usrg:")],
        ]))
        return
    ctx.user_data["usr_group"] = (group, page)
    uids = group_users(state, groups, group)
    names = {"on": "🔌 Подключены сейчас", "idle": "💤 Не подключены", "all": "🟢 Действуют",
             "off": "⚪️ Закончились / не оплачены", "none": "👤 Без конфига"}
    pages = max(1, (len(uids) + USERS_PAGE - 1) // USERS_PAGE)
    page = min(page, pages - 1)
    rows = []
    for uid in uids[page * USERS_PAGE:(page + 1) * USERS_PAGE]:
        peers = user_peers(state, uid)
        online = any(is_online(groups["hs"].get(k, 0)) for k in peers)
        mark = "🔌" if online else "🟢" if any(peer_active(p) for p in peers.values()) else "⚪️"
        label = f"{mark} {user_name(state, uid)[:40]}" + (f" · {len(peers)}" if len(peers) > 1 else "")
        if full_banned(state, uid):
            label = "⛔ " + label
        if state["users"].get(uid, {}).get("reviews_muted"):
            label += " 🔕"
        rows.append([InlineKeyboardButton(label, callback_data=f"uc:{uid}")])
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton("◀️", callback_data=f"usrp:{group}:{page - 1}"))
    if page < pages - 1:
        nav.append(InlineKeyboardButton("▶️", callback_data=f"usrp:{group}:{page + 1}"))
    if nav:
        rows.append(nav)
    if uids:
        rows.append([InlineKeyboardButton("📋 Все карточки сразу", callback_data=f"usra:{group}")])
    rows.append([InlineKeyboardButton("⬅️ Группы", callback_data="usrg:")])
    if group == "off":
        rows[-1:-1] = cleanup_buttons(state)
    text = f"{names.get(group, group)}: {len(uids)}" + (f" · стр. {page + 1}/{pages}" if pages > 1 else "")
    await query.edit_message_text(text + ("\nВыберите клиента:" if uids else "\nЗдесь пока никого."),
                                  reply_markup=InlineKeyboardMarkup(rows))


async def send_all_cards(message, group):
    """«📋 Все карточки сразу»: карточки клиентов группы отдельными сообщениями (до 40)."""
    state = load_state()
    groups = user_groups(state)
    uids = group_users(state, groups, group)
    for uid in uids[:40]:
        await message.reply_text(user_card(state, uid, groups["hs"]), reply_markup=user_buttons(uid))
    if len(uids) > 40:
        await message.reply_text(f"Показаны первые 40 из {len(uids)}.")


@admin_only
async def admin_give_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    ctx.user_data["await"] = "give"
    await update.message.reply_text(
        "Пришлите ID клиента и сумму через пробел.\n"
        "Например: 123456789 300 — начислить 300 ₽, 123456789 -100 — списать 100 ₽.\n\n"
        "Клиенту придёт сообщение. ID видно в его оплатах и в «👥 Клиенты».")


async def give_money(uid, amount):
    """Начислить (amount > 0) или списать деньги с баланса клиента. Возвращает текст итога."""
    async with lock:
        state = load_state()
        u = state["users"].setdefault(str(uid), {"name": str(uid)})
        old = u.get("balance", 0)
        u["balance"] = max(0, old + amount)
        if amount > 0:
            u.setdefault("approved", True)  # начислили деньги — значит, пускаем
        save_state(state)
    diff = u["balance"] - old
    text = (f"🎁 Администратор начислил {diff} ₽ на баланс." if diff > 0 else
            f"Администратор списал {-diff} ₽ с баланса.") + f" Теперь {u['balance']} ₽."
    sent = ""
    if diff:
        try:
            await USER_BOT.send_message(int(uid), text, reply_markup=KEYBOARD)
        except Exception:
            sent = "\nКлиенту написать не удалось — он ещё не нажимал /start в клиентском боте."
    return f"{user_name(state, uid)}: баланс {old} → {u['balance']} ₽{sent}"


@admin_only
async def admin_text(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if ctx.user_data.get("await") == "gift" and ctx.user_data.get("gift"):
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
    waiting = ctx.user_data.pop("await", None)
    if waiting == "reviews":
        await add_review(update, ctx, update.message.text.strip())
        return
    if waiting in ("gw_winners", "gw_days"):
        text = update.message.text.strip()
        hi = 100 if waiting == "gw_winners" else 365
        if not text.isdigit() or not 1 <= int(text) <= hi:
            ctx.user_data["await"] = waiting
            await update.message.reply_text(f"Нужно число от 1 до {hi}.")
            return
        draft = ctx.user_data.setdefault("gw_draft", {})
        draft["winners" if waiting == "gw_winners" else "days"] = int(text)
        screen = gw_days_step(text) if waiting == "gw_winners" else gw_start_step(text)
        try:
            await update.message.delete()
        except Exception:
            pass
        chat, mid = ctx.user_data.pop("gw_msg", (None, None))
        try:
            await ctx.bot.edit_message_text(screen[0], chat_id=chat, message_id=mid, reply_markup=screen[1])
        except Exception:
            await update.message.reply_text(screen[0], reply_markup=screen[1])
        return
    if waiting and waiting.startswith(("tk_reply:", "tk_give:", "tk_spam:")):
        await admin_ticket_text(update, ctx, waiting)
        return
    if waiting == "poll":
        lines = [l.strip() for l in update.message.text.splitlines() if l.strip()]
        if len(lines) < 3 or len(lines) > 11:
            ctx.user_data["await"] = "poll"
            await update.message.reply_text("Нужно: первая строка — вопрос, дальше от 2 до 10 вариантов, каждый с новой "
                                            "строки. Пришлите ещё раз.")
            return
        ctx.user_data["poll_draft"] = {"q": lines[0][:250], "opts": [o[:60] for o in lines[1:]]}
        draft = ctx.user_data["poll_draft"]
        await update.message.reply_text(
            f"Клиенты получат:\n\n🗳 {draft['q']}\n\n" + "\n".join(f"• {o}" for o in draft["opts"])
            + f"\n\nРазослать {len(load_state()['users'])} клиентам?",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🗳 Да, разослать", callback_data="poll:yes"),
                                                InlineKeyboardButton("Отмена", callback_data="poll:no")]]))
        return
    if waiting == "warn":
        await warn_preview(update.message, ctx, update.message.text.strip())
        return
    if waiting == "news":
        ctx.user_data["news_text"] = update.message.text.strip()
        users = len(load_state()["users"])
        await update.message.reply_text(
            f"Клиенты получат:\n\n{news_message(time.time(), ctx.user_data['news_text'])}\n\n"
            f"Разослать {users} клиентам? Запись появится в «{BTN_NEWS}».",
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton("📢 Да, разослать", callback_data="news:yes"),
                InlineKeyboardButton("Отмена", callback_data="news:no"),
            ]]))
        return
    if waiting == "resend":
        await resend_confirm(update, ctx)
        return
    if waiting and waiting.startswith("extend:"):
        # Своё число дней: ответ удаляем, исходное сообщение снова становится карточкой клиента.
        text = update.message.text.strip()
        pub = waiting.partition(":")[2]
        chat_id, msg_id = ctx.user_data.get("extend_msg", (update.effective_chat.id, None))
        try:
            await update.message.delete()
        except Exception:
            pass
        if not text.isdigit() or not 1 <= int(text) <= 3650:
            ctx.user_data["await"] = waiting
            note, markup = "Нужно число дней от 1 до 3650, например 45.", None
        else:
            ctx.user_data.pop("extend_msg", None)
            result = await extend_peer(pub, int(text))
            state = load_state()
            uid = state["peers"].get(pub, {}).get("user")
            note = result.split("\n")[0] + (f"\n\n{user_card(state, uid)}" if uid else "")
            markup = user_buttons(uid) if uid else None
        try:
            if msg_id:
                await ctx.bot.edit_message_text(note, chat_id=chat_id, message_id=msg_id, reply_markup=markup)
            else:
                await ctx.bot.send_message(chat_id, note, reply_markup=markup)
        except Exception:
            pass
        return
    if (waiting or "").startswith("money:"):
        amount = update.message.text.replace("₽", "").replace("+", "").strip()
        if not amount.lstrip("-").isdigit() or int(amount) == 0:
            ctx.user_data["await"] = waiting
            await update.message.reply_text("Нужно число, например 300 или -100.")
            return
        result = await give_money(waiting.partition(":")[2], int(amount))
        await update.message.reply_text(f"Готово.\n{result}", reply_markup=ADMIN_KEYBOARD)
        return
    if waiting != "give":
        await update.message.reply_text("Выберите действие на кнопках ниже.", reply_markup=ADMIN_KEYBOARD)
        return
    parts = update.message.text.replace("₽", " ").replace("+", " ").split()
    if len(parts) != 2 or not parts[0].isdigit() or not parts[1].lstrip("-").isdigit() or parts[1] in ("0", "-0"):
        ctx.user_data["await"] = "give"
        await update.message.reply_text("Нужно два числа: ID клиента и сумма. Например: 123456789 300")
        return
    result = await give_money(parts[0], int(parts[1]))
    await update.message.reply_text(f"Готово.\n{result}", reply_markup=ADMIN_KEYBOARD)


async def on_admin_button(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not is_admin(query.from_user.id):
        await query.answer()
        return
    action, _, arg = query.data.partition(":")

    if action == "bdask":
        await birthday_broadcast(query, ctx, arg)
        return
    if action in ("gift", "giftto", "giftretry"):
        if ctx.user_data.get("await") == "reviews":
            ctx.user_data.pop("await", None)
            ctx.user_data.pop("review_image", None)
        await gift_admin_button(query, ctx, action, arg)
        return
    gift_leave(ctx)
    if action == "close":
        await query.answer()
        try:
            await query.message.delete()
        except Exception:
            await query.edit_message_reply_markup(None)  # старше 48 часов — хотя бы убрать кнопки
        return

    if action == "reviews":
        await on_reviews_button(query, ctx, arg)
        return
    leave_reviews(ctx)

    if action == "fban":
        try:
            await full_ban_button(query, arg)
        except Exception:
            log.exception("Ошибка управления полным баном")
            await query.answer("Ошибка. Проверьте статус в карточке клиента и на сервере.", show_alert=True)
        return

    if action == "revfeed":
        await set_review_feed(query, arg)
        return

    if action == "origin":
        await review_source(query, arg)
        return

    if action == "prq":
        verdict, _, rid = arg.partition(":")
        async with lock:
            state = load_state()
            r = state["pay_req"].get(rid)
            if not r or r["status"] != "pending":
                await query.answer("Этот запрос уже разобран.")
                return
            r["status"] = "ok" if verdict == "ok" else "no"
            r["at"] = time.time()
            details = pay_text() if verdict == "ok" else ""
            if details and receipt_ocr:
                r["requisites_sha"] = receipt_ocr.digest(details.encode())
            save_state(state)
        await query.answer()
        uid = int(r["user"])
        try:
            if verdict == "ok":
                await USER_BOT.send_message(
                    uid, f"💳 Реквизиты для пополнения на {r['amount']} ₽:\n\n{details}\n\n"
                         f"Переведите ровно {r['amount']} ₽ и пришлите сюда скриншот перевода одним фото. "
                         "Реквизиты действуют 24 часа." + (" На скриншоте должна быть хорошо видна сумма перевода в рублях." if ocr_installed() else ""))
            else:
                await USER_BOT.send_message(uid, "Запрос реквизитов отклонён. Если это ошибка — напишите в поддержку.")
        except Exception:
            pass
        await query.edit_message_text(f"{query.message.text}\n\n"
                                      + ("✅ Реквизиты отправлены" if verdict == "ok" else "❌ Отказано"))
        return

    if action == "acc":
        verdict, _, uid = arg.partition(":")
        async with lock:
            state = load_state()
            state["users"].setdefault(uid, {"name": uid})["approved"] = verdict == "yes"
            save_state(state)
        await query.answer()
        try:
            await USER_BOT.send_message(
                int(uid), f"Доступ открыт! Нажмите «{BTN_BUY}»." + birthday_hint(state, uid) if verdict == "yes"
                else "Администратор отклонил запрос доступа.", reply_markup=KEYBOARD if verdict == "yes" else None)
            if verdict == "yes":
                await USER_BOT.send_message(
                    int(uid), f"💰 Конфиги покупаются с баланса. Пополните его — от {TOPUP_MIN} ₽ "
                              f"\n{price_summary(state, uid)}\n"
                              f"Можно переводом или звёздами Telegram.\n\n"
                              f"🎁 Или сначала попробуйте бесплатно {TRIAL_DAYS} дня: «{BTN_BUY}» → «Попробовать бесплатно».",
                    reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("➕ Пополнить баланс",
                                                                             callback_data="top:")]]))
                await invite_source(uid)
        except Exception:
            pass
        await query.edit_message_text(f"{query.message.text}\n\n{'✅ Пущен' if verdict == 'yes' else '❌ Отказано'}")
        return

    if action == "tk":
        kind, _, tid = arg.partition(":")
        await on_ticket_button(query, ctx, kind, tid)
        return

    if action == "gwa":
        await query.answer()
        what, _, rest = arg.partition(":")
        draft = ctx.user_data.setdefault("gw_draft", {})
        back = [InlineKeyboardButton("⬅️ Назад", callback_data="gwa:show")]
        if what == "new":
            if gw_current(load_state())[1]:
                text, buttons = gw_admin_screen(load_state())
                await query.edit_message_text("Сначала завершите текущий розыгрыш.\n\n" + text, reply_markup=buttons)
                return
            ctx.user_data["gw_draft"] = {}
            await query.edit_message_text("🎉 Что запускаем?", reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("🎉 Розыгрыш — участвовать", callback_data="gwa:kind:draw")],
                [InlineKeyboardButton("🎰 Рулетка — прокрутить", callback_data="gwa:kind:roulette")], back]))
        elif what == "kind":
            ctx.user_data["gw_draft"] = {"kind": rest}
            if rest == "roulette":
                draft = ctx.user_data["gw_draft"]
                draft["winners"] = 0
                await query.edit_message_text(
                    "🎰 Рулетка: каждый клиент крутит один раз, результат определяет Telegram.\n"
                    f"Три одинаковых (шанс 3 из 64) — +{ROULETTE_SMALL_DAYS} дня.\n\n"
                    "Сколько дней за джекпот 777 (шанс 1 из 64)?", reply_markup=InlineKeyboardMarkup(
                        [[InlineKeyboardButton(f"+{d} дн.", callback_data=f"gwa:d:{d}") for d in GW_DAYS],
                         [InlineKeyboardButton("✏️ Своё число", callback_data="gwa:dc")], back]))
                return
            await query.edit_message_text("🎉 Новый розыгрыш. Сколько будет победителей?", reply_markup=InlineKeyboardMarkup(
                [[InlineKeyboardButton(str(n), callback_data=f"gwa:w:{n}") for n in GW_WINNERS],
                 [InlineKeyboardButton("✏️ Своё число", callback_data="gwa:wc")], back]))
        elif what in ("wc", "dc"):
            ctx.user_data["await"] = "gw_winners" if what == "wc" else "gw_days"
            ctx.user_data["gw_msg"] = (query.message.chat_id, query.message.message_id)
            await query.edit_message_text("✏️ Напишите число победителей (1–100)." if what == "wc" else
                                          "✏️ Напишите, сколько дней получит каждый победитель (1–365).",
                                          reply_markup=InlineKeyboardMarkup([back]))
        elif what == "w":
            draft["winners"] = int(rest)
            text, buttons = gw_days_step(rest)
            await query.edit_message_text(text, reply_markup=buttons)
        elif what == "d":
            draft["days"] = int(rest)
            text, buttons = gw_start_step(rest)
            await query.edit_message_text(text, reply_markup=buttons)
        elif what == "s":
            draft["start_in"] = int(rest)
            await query.edit_message_text(f"Начало: {GW_START[rest]}. Сколько будет идти?", reply_markup=InlineKeyboardMarkup(
                [[InlineKeyboardButton(v, callback_data=f"gwa:l:{k}") for k, v in GW_LENGTH.items()], back]))
        elif what == "l":
            draft["length"] = int(rest)
            if not all(k in draft for k in ("winners", "days", "start_in")):
                await query.edit_message_text("Черновик потерялся — начните заново.", reply_markup=InlineKeyboardMarkup(
                    [[InlineKeyboardButton("➕ Новый розыгрыш", callback_data="gwa:new")]]))
                return
            n = len(gw_clients(load_state()))
            head = (f"Проверьте:\n🎰 рулетка, джекпот 777: +{draft['days']} дней, три одинаковых: "
                    f"+{ROULETTE_SMALL_DAYS} дня\n" if draft.get("kind") == "roulette" else
                    f"Проверьте:\n🏆 победителей: {draft['winners']}\n🎁 приз: +{draft['days']} дней\n")
            await query.edit_message_text(
                head +
                f"▶️ начало: {GW_START[str(draft['start_in'])]}\n⏱ идёт: {GW_LENGTH[rest]}\n\n"
                f"Объявление получат {n} клиентов." + ("\nДо начала у них будет кнопка «🔔 Напомнить»."
                                                       if draft["start_in"] else ""),
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("✅ Запустить", callback_data="gwa:go"),
                                                    InlineKeyboardButton("❌ Отмена", callback_data="gwa:show")]]))
        elif what == "go":
            if not all(k in draft for k in ("winners", "days", "start_in", "length")) or gw_current(load_state())[1]:
                text, buttons = gw_admin_screen(load_state())
                await query.edit_message_text(text, reply_markup=buttons)
                return
            now = int(time.time())
            start = now + draft["start_in"] * 3600
            async with lock:
                state = load_state()
                gid = str(state["next_giveaway"])
                state["next_giveaway"] += 1
                state["giveaways"][gid] = {
                    "winners": draft["winners"], "days": draft["days"], "length": draft["length"],
                    "start": start, "end": start + draft["length"] * 3600,
                    "status": "running" if not draft["start_in"] else "soon",
                    "users": [], "remind": [], "msgs": {}, "won": [], "created": now,
                    "kind": draft.get("kind", "draw")}
                save_state(state)
            ctx.user_data.pop("gw_draft", None)
            await query.edit_message_text("📤 Рассылаю объявление…")
            sent = await gw_broadcast(gid)
            text, buttons = gw_admin_screen(load_state())
            await query.edit_message_text(f"✅ Объявление получили {sent} клиентов.\n\n{text}", reply_markup=buttons)
        elif what in ("start", "end", "cancel"):
            if what == "start":
                await gw_start(rest)
                result = "▶️ Розыгрыш начался."
            else:
                await query.edit_message_text("⏳ Подвожу итоги…" if what == "end" else "⏳ Отменяю…")
                result = await gw_finish(rest, cancel=what == "cancel") or "Розыгрыш уже завершён."
            text, buttons = gw_admin_screen(load_state())
            await query.edit_message_text(f"{result}\n\n{text}", reply_markup=buttons)
        else:
            text, buttons = gw_admin_screen(load_state())
            try:
                await query.edit_message_text(text, reply_markup=buttons)
            except Exception:
                pass
        return

    if action in ("fc", "fce", "fcx"):
        await query.answer()
        if action == "fcx":
            page, _, uid = arg.partition(":")
            async with lock:
                state = load_state()
                skip = state["settings"].setdefault("forecast_skip", [])
                if uid in skip:
                    skip.remove(uid)
                else:
                    skip.append(uid)
                save_state(state)
            text, buttons = exclusions_screen(state, int(page or 0))
        elif action == "fce":
            text, buttons = exclusions_screen(load_state(), int(arg or 0))
        else:
            text, buttons = forecast_screen(load_state())
        try:
            await query.edit_message_text(text, reply_markup=buttons)
        except Exception:
            pass  # ничего не изменилось
        return

    if action == "rst":
        await query.answer()
        data = ctx.user_data.pop("restore_data", None)
        if arg != "yes" or not data:
            await query.edit_message_text("Восстановление отменено." if arg != "yes" else "Файл потерялся — /restore заново.")
            return
        try:
            state = await restore_backup(data)
            await query.edit_message_text(f"✅ База восстановлена: клиентов {len(state['users'])}, "
                                          f"конфигов {len(state['peers'])}. Сервер VPN обновлён.")
        except Exception as e:
            await query.edit_message_text(f"Не получилось: {e}")
        return

    if action == "tun":
        await query.answer()
        if arg == "keep":
            TUN_STATE["snooze"] = time.time() + 6 * 3600
            await query.edit_message_text(f"{query.message.text}\n\n✅ Оставил как есть. Напомню не раньше чем через 6 часов.")
            return
        if arg == "swap" and TUN_PORT_RANGE:
            head = query.message.text

            async def progress(text):
                try:
                    await query.edit_message_text(f"{head}\n\n🔄 Подбираю порт…\n{text}")
                except Exception:
                    pass
            try:
                result = await pick_tunnel_port(progress)
            except Exception as e:
                result = f"Не получилось: {e}"
            await query.edit_message_text(f"{head}\n\n{result}")
            return
        await query.edit_message_text("Подбор порта не настроен: нужен ru-ports.sh на российском сервере.")
        return

    if action == "srv":
        await query.answer()
        text, _ = await server_status()
        try:
            await query.edit_message_text(text, reply_markup=SERVERS_BUTTON)
        except Exception:
            pass  # ничего не изменилось
        return

    if action == "poll":
        await on_admin_poll(query, ctx, arg)
        return

    if action == "wrn":
        await query.answer()
        kind, _, key = arg.partition(":")
        if kind == "t" and key in WARN_TEMPLATES:
            await warn_preview(query.message, ctx, WARN_TEMPLATES[key][1], edit=True)
            return
        if kind == "own":
            ctx.user_data["await"] = "warn"
            await query.edit_message_text("✏️ Напишите текст предупреждения одним сообщением.")
            return
        text = ctx.user_data.pop("warn_text", None)
        if kind != "yes":
            await query.edit_message_text("Предупреждение отменено.")
            return
        if not text:
            await query.edit_message_text(f"Текст потерялся — нажмите «{ABTN_WARN}» ещё раз.")
            return
        users = warn_recipients(load_state())
        await query.edit_message_text(f"⚠️ Рассылаю {len(users)} клиентам…")
        sent = 0
        for uid in users:
            try:
                await USER_BOT.send_message(int(uid), text, reply_markup=InlineKeyboardMarkup([[CLOSE_BUTTON]]))
                sent += 1
            except Exception:
                pass
            await asyncio.sleep(0.05)
        await query.edit_message_text(f"⚠️ Предупреждение отправлено: {sent} из {len(users)}.\n\n{text}")
        return

    if action == "news":
        await query.answer()
        text = ctx.user_data.pop("news_text", None)
        if arg != "yes":
            await query.edit_message_text("Оповещение отменено.")
            return
        if not text:
            await query.edit_message_text(f"Текст потерялся — нажмите «{ABTN_NEWS}» ещё раз.")
            return
        await query.edit_message_text("📢 Рассылаю…")
        ts = await add_news(text)
        sent = 0
        users = list(load_state()["users"])
        for uid in users:
            try:
                await USER_BOT.send_message(int(uid), news_message(ts, text), reply_markup=REFRESH_BUTTON)
                sent += 1
            except Exception:
                pass
            await asyncio.sleep(0.05)
        await query.message.reply_text(f"📢 Оповещено клиентов: {sent} из {len(users)}.", reply_markup=ADMIN_KEYBOARD)
        return

    if action == "resend":
        await query.answer()
        text = ctx.user_data.pop("resend_text", None)
        if arg == "yes" and text:
            await query.edit_message_text("📤 Рассылаю…")
            await add_news(f"Обновление конфига — {text}")
            await resend_all(query, text)
        elif arg.startswith("m:") and arg[2:] in MODES and text:
            await query.edit_message_text(f"📤 Рассылаю: режим «{MODES[arg[2:]]}»…")
            await add_news(f"Обновление режима «{MODES[arg[2:]]}» — {text}")
            await resend_mode(query, text, arg[2:])
        elif arg == "yes" or arg.startswith("m:"):
            await query.edit_message_text(f"Текст рассылки потерялся — нажмите «{ABTN_RESEND}» ещё раз.")
        else:
            await query.edit_message_text("Рассылка отменена.")
        return

    if action == "cln":
        await query.answer()
        if arg == "ask":
            n = len(stale_peers(load_state()))
            await query.edit_message_text(
                f"Удалить {n} неоплаченных и закончившихся конфигов? Клиенты получат сообщение, "
                "что конфиг удалён; купить новый они смогут как обычно.",
                reply_markup=InlineKeyboardMarkup([[
                    InlineKeyboardButton("🗑 Да, удалить", callback_data="cln:yes"),
                    InlineKeyboardButton("⬅️ Нет", callback_data="usr:off")]]))
            return
        if arg == "yes":
            await delete_stale(0)
        elif arg == "auto":
            async with lock:
                state = load_state()
                state["settings"]["autodel"] = not state["settings"].get("autodel")
                save_state(state)
            if state["settings"]["autodel"]:
                await delete_stale(AUTODEL_DAYS)
        await show_user_group(query, ctx, "off")
        return

    if action in ("usr", "usrp", "usrg", "usrb", "usra", "uc", "usrw"):
        await query.answer()
        if action == "usr":
            await show_user_group(query, ctx, arg)
        elif action == "usrp":
            group, _, page = arg.partition(":")
            await show_user_group(query, ctx, group, int(page))
        elif action == "usrg":
            text, buttons = users_menu(load_state())
            await query.edit_message_text(text, reply_markup=buttons)
        elif action == "usrb":
            group, page = ctx.user_data.get("usr_group", ("all", 0))
            await show_user_group(query, ctx, group, page)
        elif action == "usra":
            await send_all_cards(query.message, arg)
        elif action == "usrw":
            await query.edit_message_text("🙋 Ждут решения — ниже 👇",
                                          reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton(
                                              "⬅️ Группы", callback_data="usrg:")]]))
            await send_waiting(query.message)
        else:
            state = load_state()
            if arg not in state["users"] and not user_peers(state, arg):
                await query.edit_message_text("Клиент не найден.")
                return
            await query.edit_message_text(user_card(state, arg), reply_markup=user_buttons(arg))
        return

    if action in ("blk", "blks", "unblk", "unspam"):
        await query.answer()
        uid, _, minutes = arg.partition(":")
        if full_banned(load_state(), uid):
            await query.edit_message_text(user_card(load_state(), uid), reply_markup=user_buttons(uid))
            return
        if action == "blk":
            await query.edit_message_text(
                f"🚫 Заблокировать {user_name(load_state(), uid)}? Пока блокировка действует, VPN у клиента не работает.",
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton("1 день", callback_data=f"blks:{uid}:1440"),
                     InlineKeyboardButton("7 дней", callback_data=f"blks:{uid}:10080"),
                     InlineKeyboardButton("30 дней", callback_data=f"blks:{uid}:43200")],
                    [InlineKeyboardButton("♾ Навсегда", callback_data=f"blks:{uid}:0")],
                    [InlineKeyboardButton("⬅️ Назад", callback_data=f"uc:{uid}")]]))
            return
        if action == "blks":
            await set_block(uid, FOREVER if minutes == "0" else time.time() + int(minutes) * 60)
        elif action == "unblk":
            await set_block(uid, 0)
        else:
            async with lock:
                state = load_state()
                state["users"].get(uid, {}).pop("support_ban_until", None)
                save_state(state)
            try:
                await USER_BOT.send_message(int(uid), f"✅ Бан снят. Снова можно отправлять обращения через «{BTN_SUPPORT}».")
            except Exception:
                pass
        await query.edit_message_text(user_card(load_state(), uid), reply_markup=user_buttons(uid))
        return

    if action == "money":
        await query.answer()
        ctx.user_data["await"] = f"money:{arg}"
        await query.message.reply_text(f"💰 {user_name(load_state(), arg)}: сколько начислить? Пришлите число, "
                                       "например 300. Списать — с минусом: -100.")
        return

    if action == "uact":
        # Кнопка карточки клиента: один конфиг — сразу действие, несколько — выбор конфига.
        what, _, uid = arg.partition(":")
        state = load_state()
        peers = user_peers(state, uid)
        if what != "ext":
            peers = {k: p for k, p in peers.items() if peer_active(p)}
        if what == "back" or not peers:
            await query.answer("Нет подходящих конфигов." if what != "back" else "")
            await query.edit_message_text(user_card(state, uid), reply_markup=user_buttons(uid))
            return
        if len(peers) > 1:
            await query.answer()
            verb = {"ext": "продлить", "take": "отключить", "png": "проверить"}[what]
            rows = [[InlineKeyboardButton(f"{title(p)} — {peer_status(p)}", callback_data=f"{what}:{k}")]
                    for k, p in sorted(peers.items(), key=lambda kv: kv[1]["name"])]
            rows.append([InlineKeyboardButton("⬅️ Назад", callback_data=f"uact:back:{uid}")])
            await query.edit_message_text(f"{user_card(state, uid)}\n\nКакой конфиг {verb}?",
                                          reply_markup=InlineKeyboardMarkup(rows))
            return
        action, arg = what, next(iter(peers))

    if action == "png":
        peer = load_state()["peers"].get(arg)
        await query.answer()
        if peer:
            await query.edit_message_text(
                f"{user_name(load_state(), peer['user'])}\n" + await check_peer(arg, peer),
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🔄 Ещё раз", callback_data=f"png:{arg}"),
                                                    InlineKeyboardButton("⬅️ Назад", callback_data=f"uc:{peer['user']}")]]))
        return

    if action in ("ext", "exd", "exc", "exb"):
        days, _, pub = arg.partition(":") if action == "exd" else ("", "", arg)
        state = load_state()
        peer = state["peers"].get(pub)
        if not peer:
            await query.answer("Конфиг удалён.")
            return
        if action == "ext":
            await query.answer()
            await query.edit_message_text(f"{user_card(state, peer['user'])}\n\nНа сколько продлить {title(peer)}?",
                                          reply_markup=extend_buttons(pub))
        elif action == "exc":
            await query.answer()
            ctx.user_data["await"] = f"extend:{pub}"
            ctx.user_data["extend_msg"] = (query.message.chat_id, query.message.message_id)
            await query.edit_message_text(f"На сколько дней продлить {title(peer)}? Пришлите число, например 45.",
                                          reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton(
                                              "⬅️ Назад", callback_data=f"uc:{peer['user']}")]]))
        elif action == "exb":
            await query.answer()
            await query.edit_message_text(user_card(state, peer["user"]), reply_markup=user_buttons(peer["user"]))
        else:
            result = await extend_peer(pub, int(days))
            await query.answer(result.split("\n")[0][:190])
            await query.edit_message_text(user_card(load_state(), peer["user"]), reply_markup=user_buttons(peer["user"]))
        return

    if action in ("give", "take"):
        state = load_state()
        peer = state["peers"].get(arg)
        if not peer:
            await query.answer("Конфиг удалён.")
            return
        if action == "give":
            result = await grant(int(peer["user"]), arg, DAYS, paid=False)
            await query.answer(result.split("\n")[0][:190])
        else:
            await take(arg)
            await query.answer(f"{title(peer)} отключён")
            try:
                await USER_BOT.send_message(int(peer["user"]), f"Конфиг {title(peer)} отключён администратором.")
            except Exception:
                pass
        state = load_state()
        peer = state["peers"].get(arg)
        await query.edit_message_text(user_card(state, peer["user"]), reply_markup=user_buttons(peer["user"]))
        return

    if action not in ("ok", "no"):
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
    elif action == "ok":
        result = "✅ Одобрено. " + await grant(uid, payment.get("target", NEW), payment.get("days") or DAYS)
    else:
        result = "❌ Отклонено"
        try:
            await USER_BOT.send_message(
                uid, "Оплата не подтверждена. Если это ошибка — пришлите скриншот ещё раз или напишите администратору.")
        except Exception:
            pass
    if query.message.photo or query.message.document:
        await query.edit_message_caption(f"{query.message.caption[:740]}\n\n{result[:160]}")
    else:
        await query.edit_message_text(f"{query.message.text}\n\n{result}")


# ---------- розыгрыши ----------

GW_WINNERS = (1, 2, 3, 5, 10)
# Рулетка: каждый клиент крутит 🎰 один раз. Результат определяет сам Telegram (значения 1–64):
# 64 — «777» (джекпот, шанс 1/64), 1, 22, 43 — три одинаковых (BAR, виноград, лимоны: 3/64).
ROULETTE_JACKPOT = 64
ROULETTE_TRIPLES = (1, 22, 43)
ROULETTE_SMALL_DAYS = int(os.environ.get("ROULETTE_SMALL_DAYS", "3"))
GW_DAYS = (3, 7, 14, 30)
GW_START = {"0": "сейчас", "1": "через 1 час", "3": "через 3 часа", "24": "через сутки"}
GW_LENGTH = {"1": "1 час", "6": "6 часов", "24": "1 сутки", "72": "3 дня"}


def gw_days_step(winners):
    back = [InlineKeyboardButton("⬅️ Назад", callback_data="gwa:show")]
    return (f"Победителей: {winners}. Сколько дней VPN получит каждый?", InlineKeyboardMarkup(
        [[InlineKeyboardButton(f"+{d} дн.", callback_data=f"gwa:d:{d}") for d in GW_DAYS],
         [InlineKeyboardButton("✏️ Своё число", callback_data="gwa:dc")], back]))


def gw_start_step(days):
    back = [InlineKeyboardButton("⬅️ Назад", callback_data="gwa:show")]
    return (f"Приз: +{days} дней. Когда начать?", InlineKeyboardMarkup(
        [[InlineKeyboardButton(v, callback_data=f"gwa:s:{k}")] for k, v in GW_START.items()] + [back]))


def gw_current(state):
    """Идущий или объявленный розыгрыш (один за раз)."""
    for gid, g in sorted(state["giveaways"].items(), key=lambda kv: int(kv[0]), reverse=True):
        if g["status"] in ("soon", "running"):
            return gid, g
    return None, None


def gw_clients(state):
    """Кому рассылать: все клиенты бота, кроме админов и тех, кому отказали в доступе."""
    return [uid for uid, u in state["users"].items() if not is_admin(uid) and u.get("approved") is not False and not full_banned(state, uid)]


def roulette_text(g):
    prize = (f"🏆 777 — +{g['days']} дней VPN\n🍋 три одинаковых — +{ROULETTE_SMALL_DAYS} дня\n"
             "Крутит сам Telegram — результат честный.")
    if g["status"] == "soon":
        return (f"🎰 Скоро рулетка!\n{prize}\n\nНачало: {fmt_date(g['start'])}. "
                "Нажмите «🔔 Напомнить» — бот напишет, когда можно будет крутить.")
    if g["status"] == "running":
        return f"🎰 Рулетка! Одна прокрутка каждому.\n{prize}\n\nДо {fmt_date(g['end'])}. Крутили: {len(g['users'])}."
    if g["status"] == "done":
        return f"🎰 Рулетка завершена. Крутили: {len(g['users'])}."
    return "Рулетка отменена."


def gw_text(g):
    if g.get("kind") == "roulette":
        return roulette_text(g)
    prize = f"🎁 Приз: +{g['days']} дней VPN · победителей: {g['winners']}"
    if g["status"] == "soon":
        return (f"🎉 Скоро розыгрыш!\n{prize}\n\nНачало: {fmt_date(g['start'])}. "
                "Нажмите «🔔 Напомнить» — бот напишет, когда можно будет участвовать.")
    if g["status"] == "running":
        return (f"🎉 Розыгрыш!\n{prize}\n\nИтоги: {fmt_date(g['end'])}. Участвуют: {len(g['users'])}.\n"
                "Нажмите «🎉 Участвовать». Победителям дни добавятся к конфигу сами.")
    if g["status"] == "done":
        return f"🎉 Розыгрыш завершён.\n{prize}\nУчаствовали: {len(g['users'])}."
    return "Розыгрыш отменён."


def gw_client_buttons(gid, g):
    if g["status"] == "soon":
        return InlineKeyboardMarkup([[InlineKeyboardButton("🔔 Напомнить", callback_data=f"gwr:{gid}")]])
    if g["status"] == "running":
        if g.get("kind") == "roulette":
            return InlineKeyboardMarkup([[InlineKeyboardButton("🎰 Крутить", callback_data=f"gws:{gid}")]])
        return InlineKeyboardMarkup([[InlineKeyboardButton("🎉 Участвовать", callback_data=f"gwj:{gid}")]])
    return None


def gw_admin_screen(state):
    gid, g = gw_current(state)
    if not g:
        return "🎉 Розыгрышей сейчас нет.", InlineKeyboardMarkup([[InlineKeyboardButton("➕ Новый розыгрыш",
                                                                                     callback_data="gwa:new")]])
    when = f"начнётся {fmt_date(g['start'])}" if g["status"] == "soon" else f"итоги {fmt_date(g['end'])}"
    if g.get("kind") == "roulette":
        prizes = g.get("prizes", {})
        text = (f"🎰 Рулетка №{gid}: 777 — +{g['days']} дн., три одинаковых — +{ROULETTE_SMALL_DAYS} дн.\n"
                f"{'⏳ объявлена' if g['status'] == 'soon' else '🟢 идёт'} · "
                f"{'начнётся ' + fmt_date(g['start']) if g['status'] == 'soon' else 'до ' + fmt_date(g['end'])}\n"
                f"Крутили: {len(g['users'])} · выиграли: {len(prizes)}")
        rows = [[InlineKeyboardButton("🔄 Обновить", callback_data="gwa:show")]]
        if g["status"] == "soon":
            rows.append([InlineKeyboardButton("▶️ Начать сейчас", callback_data=f"gwa:start:{gid}")])
        else:
            rows.append([InlineKeyboardButton("⏹ Завершить рулетку", callback_data=f"gwa:end:{gid}")])
        rows.append([InlineKeyboardButton("❌ Отменить", callback_data=f"gwa:cancel:{gid}")])
        return text, InlineKeyboardMarkup(rows)
    text = (f"🎉 Розыгрыш №{gid}: +{g['days']} дней, победителей {g['winners']}\n"
            f"{'⏳ объявлен' if g['status'] == 'soon' else '🟢 идёт'} · {when}\n"
            f"Участвуют: {len(g['users'])} · ждут напоминания: {len(g['remind'])}")
    rows = [[InlineKeyboardButton("🔄 Обновить", callback_data="gwa:show")]]
    if g["status"] == "soon":
        rows.append([InlineKeyboardButton("▶️ Начать сейчас", callback_data=f"gwa:start:{gid}")])
    else:
        rows.append([InlineKeyboardButton("⏹ Завершить сейчас и выбрать победителей", callback_data=f"gwa:end:{gid}")])
    rows.append([InlineKeyboardButton("❌ Отменить розыгрыш", callback_data=f"gwa:cancel:{gid}")])
    return text, InlineKeyboardMarkup(rows)


@admin_only
async def admin_giveaway(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    text, buttons = gw_admin_screen(load_state())
    await update.message.reply_text(text, reply_markup=buttons)


async def gw_broadcast(gid):
    """Объявление (или начало) розыгрыша всем клиентам; запоминаем сообщения, чтобы потом их обновить."""
    state = load_state()
    g = state["giveaways"][gid]
    msgs = {}
    for uid in gw_clients(state):
        try:
            m = await USER_BOT.send_message(int(uid), gw_text(g), reply_markup=gw_client_buttons(gid, g))
            msgs[uid] = m.message_id
        except Exception:
            pass
        await asyncio.sleep(0.05)
    async with lock:
        state = load_state()
        state["giveaways"][gid]["msgs"] = msgs
        save_state(state)
    return len(msgs)


async def cabinet_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """«👤 Личный кабинет»: свои кнопки-меню и коротко о главном."""
    state = load_state()
    if not await gate(update, ctx, state):
        return
    uid = update.effective_user.id
    mine = user_peers(state, uid)
    active = sum(1 for p in mine.values() if peer_active(p))
    soon = min((p["until"] for p in mine.values() if peer_active(p) and not is_admin(uid)), default=0)
    lines = [f"👤 Личный кабинет", "", f"📄 Конфигов: {len(mine)}, активных: {active}"]
    if soon:
        lines.append(f"⏳ Ближайший срок: {fmt_date(soon)}")
    lines.append(f"💰 Баланс: {balance(state, uid)} ₽")
    lines.append(f"Подписка: {tier(state, uid)}")
    if update.effective_chat.id == uid and state["users"].get(str(uid), {}).get("birthday"):
        lines.append(f"🎂 День рождения · {state['users'][str(uid)]['birthday']}")
    await update.message.reply_text("\n".join(lines), reply_markup=CABINET_KEYBOARD)


async def home_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("Главное меню 👇", reply_markup=KEYBOARD)


async def giveaway_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Кнопка «🎉 Розыгрыш»: текущий розыгрыш (участвовать / напомнить) — и для тех, кто пришёл позже."""
    state = load_state()
    if not await gate(update, ctx, state):
        return
    uid = str(update.effective_user.id)
    gid, g = gw_current(state)
    if not g:
        await update.message.reply_text("🎉 Сейчас розыгрышей нет. Когда появится новый — бот пришлёт объявление.")
        return
    status = ""
    if uid in g["users"]:
        status = "\n\n✅ Вы уже крутили." if g.get("kind") == "roulette" else "\n\n✅ Вы уже участвуете."
    elif uid in g["remind"] and g["status"] == "soon":
        status = "\n\n🔔 Напомню, когда начнётся."
    spun = g.get("kind") == "roulette" and uid in g["users"]
    m = await update.message.reply_text(gw_text(g) + status, reply_markup=None if spun else gw_client_buttons(gid, g))
    async with lock:  # чтобы в начале и в конце розыгрыша это сообщение тоже обновилось
        state = load_state()
        if gid in state["giveaways"]:
            state["giveaways"][gid].setdefault("msgs", {})[uid] = m.message_id
            save_state(state)


async def gw_start(gid):
    """Розыгрыш начался: объявления превращаются в «Участвовать», ждавшим напоминания — отдельное сообщение."""
    async with lock:
        state = load_state()
        g = state["giveaways"].get(gid)
        if not g or g["status"] != "soon":
            return
        g["status"] = "running"
        g["start"] = int(time.time())
        g["end"] = g["start"] + g["length"] * 3600
        save_state(state)
    for uid, mid in g.get("msgs", {}).items():
        try:
            await USER_BOT.edit_message_text(gw_text(g), chat_id=int(uid), message_id=mid,
                                             reply_markup=gw_client_buttons(gid, g))
        except Exception:
            pass
        await asyncio.sleep(0.03)
    for uid in g["remind"]:
        try:
            await USER_BOT.send_message(int(uid), "🔔 Розыгрыш начался!\n\n" + gw_text(g),
                                        reply_markup=gw_client_buttons(gid, g))
        except Exception:
            pass
    if not g.get("msgs"):
        await gw_broadcast(gid)


def gw_extend(state, pub, days):
    peer = state["peers"][pub]
    peer["until"] = max(peer["until"], time.time()) + days * DAY
    peer["warned"] = 0
    return f"{title(peer)} продлён на {days} дней, до {fmt_date(peer['until'])}"


async def gw_prize(gid, uid, days):
    """Приз победителю. Один конфиг — дни сразу к нему; нет конфигов — новый конфиг;
    несколько — победитель сам выбирает кнопкой (приз ждёт в «pending»). Возвращает (итог, кнопки)."""
    async with lock:
        state = load_state()
        mine = user_peers(state, uid)
        if len(mine) == 1:
            old_state = json.loads(json.dumps(state))
            got = gw_extend(state, next(iter(mine)), days)
            apply_or_rollback(state, old_state)
            save_state(state)
            return got, None
        if mine:
            state["giveaways"][gid].setdefault("pending", {})[uid] = days
            save_state(state)
            rows = [[InlineKeyboardButton(f"{'📡' if p.get('kind') in ROUTER_KINDS else '📱'} {title(p)} — {peer_status(p)}"[:60],
                                          callback_data=f"gwp:{gid}:{k}")] for k, p in mine.items()]
            return "выберите конфиг, к которому добавить дни 👇", InlineKeyboardMarkup(rows)
    await grant(int(uid), NEW, days, paid=False)
    return f"новый конфиг на {days} дней (уже в чате)", None


async def gw_finish(gid, cancel=False):
    """Итоги: случайные победители получают дни; всем участникам — результат."""
    async with lock:
        state = load_state()
        g = state["giveaways"].get(gid)
        if not g or g["status"] not in ("soon", "running"):
            return None
        g["status"] = "cancelled" if cancel else "done"
        g["end"] = int(time.time())
        if not cancel and g.get("kind") != "roulette":
            # Криптографический генератор ОС (secrets): результат нельзя ни предсказать, ни повторить.
            entrants = [uid for uid in g["users"] if not full_banned(state, uid)]
            g["won"] = secrets.SystemRandom().sample(entrants, min(g["winners"], len(entrants)))
        save_state(state)
    for uid, mid in g.get("msgs", {}).items():  # кнопки в объявлениях больше не нужны
        try:
            await USER_BOT.edit_message_reply_markup(chat_id=int(uid), message_id=mid, reply_markup=None)
        except Exception:
            pass
        await asyncio.sleep(0.03)
    if g.get("kind") == "roulette":
        prizes = g.get("prizes", {})
        lines = [f"• {user_name(state, u)} (ID {u}): +{d} дн." for u, d in prizes.items()]
        if cancel:
            return "❌ Рулетка отменена. Уже выданные призы остаются."
        return (f"🏁 Рулетка №{gid} завершена. Крутили: {len(g['users'])}.\nВыиграли:\n" +
                ("\n".join(lines) if lines else "никто"))
    if cancel:
        for uid in set(g["users"]) | set(g["remind"]):
            try:
                await USER_BOT.send_message(int(uid), f"Розыгрыш +{g['days']} дней VPN отменён администратором.")
            except Exception:
                pass
        return "❌ Розыгрыш отменён, участникам сообщено."
    names = []
    for uid in g["won"]:
        try:
            got, buttons = await gw_prize(gid, uid, g["days"])
            await USER_BOT.send_message(int(uid), f"🎉 Вы выиграли в розыгрыше +{g['days']} дней VPN! "
                                                  f"{'Подарок: ' + got + '.' if not buttons else got[0].upper() + got[1:]}",
                                        reply_markup=buttons or KEYBOARD)
            if buttons:
                got = "ждёт, пока победитель выберет конфиг"
        except Exception:
            got = "не удалось выдать — проверьте вручную"
        names.append(f"• {user_name(state, uid)} (ID {uid}): {got}")
    # Другим участникам — только имена победителей, без @ника и ID.
    won_text = "\n".join("• " + user_name(state, uid).split(" (@")[0] for uid in g["won"]) or "—"
    for uid in g["users"]:
        if uid in g["won"]:
            continue
        try:
            await USER_BOT.send_message(int(uid), f"🎉 Итоги розыгрыша +{g['days']} дней VPN.\nПобедители:\n{won_text}\n\n"
                                                  "В этот раз не повезло — следите за новыми розыгрышами!")
        except Exception:
            pass
        await asyncio.sleep(0.05)
    return (f"🏁 Розыгрыш №{gid} завершён. Участвовали: {len(g['users'])}.\nПобедители:\n" +
            ("\n".join(names) if names else "никто не участвовал"))


async def giveaway_loop():
    """Раз в 30 секунд: пора начать объявленный розыгрыш или подвести итоги идущего."""
    while True:
        await asyncio.sleep(30)
        try:
            gid, g = gw_current(load_state())
            if not g:
                continue
            if g["status"] == "soon" and time.time() >= g["start"]:
                await gw_start(gid)
            elif g["status"] == "running" and time.time() >= g["end"]:
                await notify_admins(await gw_finish(gid) or "")
        except Exception as e:
            await report_error("Ошибка розыгрыша", e)


# ---------- прогноз оплат ----------

FORECAST_LIST = 15


def expected_price(state, pub, p):
    """Сколько клиент, скорее всего, заплатит за продление: как в прошлый раз (месяц или 3 месяца)."""
    paid = [x for x in state["payments"].values() if x.get("target") == pub and x["status"] == "approved"]
    if paid:
        last = max(paid, key=lambda x: x.get("created", 0))
        if last.get("price"):
            return last["price"]
    return price_for(state, pub)


def forecast(state):
    """Конфиги, за которые ждём оплату (по сроку), без исключённых клиентов: [(до, pub, peer, цена)]."""
    skip = set(state["settings"].get("forecast_skip", []))
    rows = []
    for pub, p in state["peers"].items():
        if is_admin(p["user"]) or p["user"] in skip or not p.get("until"):
            continue
        if p["until"] < time.time() - 3 * DAY:  # давно кончился — уже не ждём
            continue
        rows.append((p["until"], pub, p, expected_price(state, pub, p)))
    return sorted(rows, key=lambda r: r[0])


def forecast_screen(state):
    rows = forecast(state)
    now = time.time()
    skip = state["settings"].get("forecast_skip", [])
    in_days = lambda d: sum(r[3] for r in rows if r[0] <= now + d * DAY)
    lines = ["💸 Прогноз оплат", ""]
    if rows:
        until, pub, p, price = rows[0]
        when = "просрочен с " + fmt_date(until) if until < now else fmt_date(until)
        lines += [f"Ближайшая: {when} — {user_name(state, p['user'])}, {title(p)}, {price} ₽", ""]
    lines += [f"За 7 дней: {in_days(7)} ₽ · за 30 дней: {in_days(30)} ₽",
              f"Если продлят все ({len(rows)} конфигов): {sum(r[3] for r in rows)} ₽"]
    if skip:
        lines.append(f"Не считаются: {len(skip)} клиентов (исключения)")
    lines.append("")
    for until, pub, p, price in rows[:FORECAST_LIST]:
        mark = "🔴" if until < now else "🎁" if p.get("trial") and not p.get("paid") else "🟢"
        lines.append(f"{mark} {fmt_day(until)} · {user_name(state, p['user'])[:25]} · {title(p)} · {price} ₽")
    if len(rows) > FORECAST_LIST:
        lines.append(f"…и ещё {len(rows) - FORECAST_LIST}")
    if not rows:
        lines.append("Ждать оплат пока не от кого.")
    lines.append("\n🔴 срок уже кончился · 🎁 пробный период (первая оплата) · 🟢 действует")
    return "\n".join(lines), InlineKeyboardMarkup([
        [InlineKeyboardButton(f"🚫 Исключения ({len(skip)})", callback_data="fce:0")],
        [InlineKeyboardButton("🔄 Обновить", callback_data="fc:")]])


FORECAST_PAGE = 20


def exclusions_screen(state, page=0):
    """Клиенты с конфигами: нажатие — не считать в прогнозе / снова считать."""
    skip = set(state["settings"].get("forecast_skip", []))
    uids = sorted({p["user"] for p in state["peers"].values() if not is_admin(p["user"])},
                  key=lambda u: (u not in skip, user_name(state, u).lower()))
    pages = max(1, (len(uids) + FORECAST_PAGE - 1) // FORECAST_PAGE)
    page = min(page, pages - 1)
    part = uids[page * FORECAST_PAGE:(page + 1) * FORECAST_PAGE]
    rows = [[InlineKeyboardButton(("🚫 " if u in skip else "✅ ") + user_name(state, u)[:28],
                                  callback_data=f"fcx:{page}:{u}")] for u in part]
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton("◀️", callback_data=f"fce:{page - 1}"))
    if page < pages - 1:
        nav.append(InlineKeyboardButton("▶️", callback_data=f"fce:{page + 1}"))
    if nav:
        rows.append(nav)
    rows.append([InlineKeyboardButton("⬅️ Прогноз", callback_data="fc:")])
    text = ("🚫 Исключения из прогноза\n\n✅ — клиент считается, 🚫 — не считается (друзья, бесплатные, "
            "«точно не продлит»). Нажмите на клиента, чтобы переключить."
            + (f"\nСтр. {page + 1}/{pages}" if pages > 1 else ""))
    return text, InlineKeyboardMarkup(rows)


@admin_only
async def admin_forecast(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    text, buttons = forecast_screen(load_state())
    await update.message.reply_text(text, reply_markup=buttons)


# ---------- состояние серверов ----------

SERVERS_BUTTON = InlineKeyboardMarkup([[InlineKeyboardButton("🔄 Обновить", callback_data="srv:")]])


async def sh(*cmd, timeout=15):
    """Команда без оболочки: код возврата и вывод (не блокирует бота)."""
    try:
        proc = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.PIPE,
                                                    stderr=asyncio.subprocess.DEVNULL)
        out = (await asyncio.wait_for(proc.communicate(), timeout))[0].decode(errors="replace")
        return proc.returncode, out
    except Exception:
        return 1, ""


async def unit_active(unit):
    return (await sh("systemctl", "is-active", "--quiet", unit))[0] == 0


async def ping_host(host, count=3):
    """Средний пинг в мс или None, если не отвечает."""
    rc, out = await sh("ping", "-c", str(count), "-i", "0.3", "-W", "2", "-q", host)
    for line in out.splitlines():
        if "min/avg" in line:
            return round(float(line.split("=")[1].split("/")[1]))
    return None


# ---------- туннель для российских сайтов: потери и подбор порта ----------
# На российском сервере ru-ports.sh направляет UDP-порты TUN_PORT_RANGE от основного сервера в туннель,
# поэтому порт можно менять только здесь — у основного сервера, без доступа к российскому.
TUN_CONF = os.path.join(os.path.dirname(CONF), "awg1.conf")
TUN_ALERTS = os.environ.get("TUN_ALERTS", "0") == "1"
TUN_PORT_RANGE = os.environ.get("TUN_PORT_RANGE", "")      # например 1024-9999 (после ru-ports.sh)
TUN_ALERT_LOSS = float(os.environ.get("TUN_ALERT_LOSS", "25"))  # % потерь, при которых писать админу
TUN_OK_LOSS = float(os.environ.get("TUN_OK_LOSS", "5"))  # «снова без потерь» — только когда потери ниже этого
TUN_STATE = {"bad": 0, "alerted": False, "snooze": 0}


async def tunnel_loss(count=30):
    """(потери в %, средний пинг) по туннелю до российского сервера."""
    rc, out = await sh("ping", "-c", str(count), "-i", "0.2", "-W", "2", "-q", "10.66.0.1",
                       timeout=count * 0.2 + 10)
    loss, avg = 100.0, None
    for line in out.splitlines():
        m = re.search(r"([\d.]+)% packet loss", line)
        if m:
            loss = float(m.group(1))
        if "min/avg" in line:
            avg = round(float(line.split("=")[1].split("/")[1]))
    return loss, avg


def tunnel_endpoint():
    try:
        with open(TUN_CONF) as f:
            for line in f:
                m = re.match(r"\s*Endpoint\s*=\s*([\d.]+):(\d+)", line)
                if m:
                    return m.group(1), int(m.group(2))
    except FileNotFoundError:
        pass
    return None, None


async def set_tunnel_port(port, persist):
    """Переключает туннель на другой порт российского сервера сразу, без перезапуска."""
    ip, _ = tunnel_endpoint()
    rc, out = await sh("awg", "show", "awg1", "peers")
    peer = out.split()[0] if out.split() else ""
    if not ip or not peer:
        raise RuntimeError("туннель awg1 не найден")
    await sh("awg", "set", "awg1", "peer", peer, "endpoint", f"{ip}:{port}")
    if persist:
        with open(TUN_CONF) as f:
            text = f.read()
        text = re.sub(r"(?m)^(\s*Endpoint\s*=\s*[\d.]+:)\d+", rf"\g<1>{port}", text)
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(TUN_CONF))
        with os.fdopen(fd, "w") as f:
            f.write(text)
        os.chmod(tmp, 0o600)
        os.replace(tmp, TUN_CONF)


def tunnel_buttons():
    rows = [[InlineKeyboardButton("✅ Оставить", callback_data="tun:keep")]]
    if TUN_PORT_RANGE:
        rows.insert(0, [InlineKeyboardButton("🔄 Подобрать другой порт", callback_data="tun:swap")])
    return InlineKeyboardMarkup(rows)


async def pick_tunnel_port(progress):
    """Пробует несколько портов и оставляет тот, где меньше всего потерь. progress(text) — ход проверки."""
    lo, hi = (int(x) for x in TUN_PORT_RANGE.split("-"))
    _, cur = tunnel_endpoint()
    cur_loss, cur_avg = await tunnel_loss(20)
    lines = [f"Сейчас порт {cur}: потери {cur_loss:.0f}%, пинг {cur_avg or '—'} мс"]
    await progress("\n".join(lines))
    best = (cur_loss, cur_avg or 9999, cur)
    for port in random.sample([p for p in range(lo, hi + 1) if p != cur], 8):
        await set_tunnel_port(port, persist=False)
        await asyncio.sleep(4)  # новое рукопожатие
        loss, avg = await tunnel_loss(20)
        lines.append(f"порт {port}: потери {loss:.0f}%, пинг {avg or '—'} мс")
        await progress("\n".join(lines))
        if (loss, avg or 9999) < best[:2]:
            best = (loss, avg or 9999, port)
        if loss == 0 and avg:
            break
    await set_tunnel_port(best[2], persist=True)
    TUN_STATE.update(bad=0, alerted=False)
    head = (f"✅ Туннель переведён на порт {best[2]}: потери {best[0]:.0f}%." if best[2] != cur
            else f"Лучше порта {cur} не нашлось — оставил его.")
    return head + "\n\n" + "\n".join(lines)


async def tunnel_loop():
    """Раз в 10 минут: потери в туннеле для российских сайтов; 2 плохие проверки подряд — сообщение админу."""
    if not TUN_ALERTS:
        return
    while True:
        await asyncio.sleep(600)
        if not os.path.exists(TUN_CONF) or not await unit_active("awg-quick@awg1"):
            continue
        try:
            loss, avg = await tunnel_loss(30)
        except Exception:
            continue
        if loss >= TUN_ALERT_LOSS:
            TUN_STATE["bad"] += 1
            if TUN_STATE["bad"] >= 2 and not TUN_STATE["alerted"] and time.time() > TUN_STATE["snooze"]:
                TUN_STATE["alerted"] = True
                _, port = tunnel_endpoint()
                hint = "" if TUN_PORT_RANGE else ("\n\nЧтобы бот сам подбирал порт: на российском сервере "
                                                  "sudo bash ru-ports.sh 104.249.40.115, затем TUN_PORT_RANGE=1024-9999 "
                                                  "в bot.env.")
                await notify_admins(f"🟠 Туннель для российских сайтов теряет пакеты: {loss:.0f}% "
                                    f"(пинг {avg or '—'} мс, порт {port}). Российские сайты могут грузиться плохо — "
                                    f"скорее всего, порт начали резать.{hint}", tunnel_buttons())
        elif loss < TUN_OK_LOSS:
            if TUN_STATE["alerted"]:
                await notify_admins(f"🟢 Туннель для российских сайтов снова без потерь ({loss:.0f}%).")
            TUN_STATE.update(bad=0, alerted=False)
        else:
            TUN_STATE["bad"] = 0  # потери есть, но небольшие: не тревога и не «восстановился»


def _cpu_times():
    with open("/proc/stat") as f:
        v = [int(x) for x in f.readline().split()[1:]]
    return sum(v), v[3] + v[4]  # всего, простой (idle + iowait)


def _net_bytes(iface):
    with open("/proc/net/dev") as f:
        for line in f:
            if line.strip().startswith(iface + ":"):
                v = line.split(":", 1)[1].split()
                return int(v[0]), int(v[8])
    return 0, 0


async def server_status(*, include_tunnel=True):
    """Текст экрана «🖥 Серверы» и список проблем (для уведомлений)."""
    problems = []
    rc, out = await sh("ip", "-4", "route", "show", "default")
    iface = out.split(" dev ")[1].split()[0] if " dev " in out else ""
    t1, i1 = _cpu_times()
    n1 = _net_bytes(iface)
    await asyncio.sleep(1)
    t2, i2 = _cpu_times()
    n2 = _net_bytes(iface)
    cpu = round(100 * (1 - (i2 - i1) / max(1, t2 - t1)))
    mem = {}
    with open("/proc/meminfo") as f:
        for line in f:
            k, v = line.split(":")
            mem[k] = int(v.split()[0])
    mem_pct = round(100 * (1 - mem["MemAvailable"] / mem["MemTotal"]))
    du = shutil.disk_usage("/")
    disk_pct = round(100 * du.used / du.total)
    down, up = (n2[0] - n1[0]) * 8 / 1e6, (n2[1] - n1[1]) * 8 / 1e6
    total_gb = (n2[0] + n2[1]) / 1e9

    hs = last_handshakes()
    online = sum(1 for h in hs.values() if is_online(h))
    vpn_ok = await unit_active(f"awg-quick@{IFACE}")
    if not vpn_ok:
        problems.append("VPN (AmneziaWG) на основном сервере не работает")
    if cpu >= 90:
        problems.append(f"процессор основного сервера загружен на {cpu}%")
    if disk_pct >= 90:
        problems.append(f"диск основного сервера заполнен на {disk_pct}%")

    lines = [f"🖥 Серверы · {datetime.now(TZ).strftime('%H:%M')}", "",
             f"🇳🇱 Основной ({ENDPOINT_HOST})",
             f"{'🟢 VPN работает' if vpn_ok else '🔴 VPN не работает'} · подключены сейчас: {online}",
             f"Процессор {cpu}% · память {mem_pct}% · диск {disk_pct}%",
             f"Канал сейчас: ↓{down:.0f} ↑{up:.0f} Мбит/с · с запуска сервера {total_gb:.0f} ГБ"]

    if include_tunnel and os.path.exists(TUN_CONF):
        tping = await ping_host("10.66.0.1") if await unit_active("awg-quick@awg1") else None
        lines.append(f"🟢 туннель для российских сайтов работает · {tping} мс" if tping is not None else
                     "🔴 туннель для российских сайтов не работает (сторож пробует поднять)")
        if tping is None:
            problems.append("туннель для российских сайтов не работает — российские сайты идут из Нидерландов")
        else:
            loss, _ = await tunnel_loss(15)
            lines.append(f"    потери в туннеле: {loss:.0f}% · порт {tunnel_endpoint()[1]}")
    return "\n".join(lines), problems


@admin_only
async def admin_servers(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    text, _ = await server_status()
    await update.message.reply_text(text, reply_markup=SERVERS_BUTTON)


async def monitor_loop():
    """Раз в 2 минуты проверяет серверы; о проблеме, которая держится 2 проверки подряд, и о её
    исправлении пишет администратору."""
    seen, alerted = set(), set()
    while True:
        await asyncio.sleep(120)
        try:
            _, problems = await server_status(include_tunnel=TUN_ALERTS)
        except Exception:
            log.exception("проверка серверов не удалась")
            continue
        now = set(problems)
        for p in sorted((now & seen) - alerted):
            await notify_admins(f"🔴 {p}\n\nПодробнее: «{ABTN_SERVERS}».")
            alerted.add(p)
        for p in sorted(alerted - now):
            await notify_admins(f"🟢 Снова в порядке: {p}")
            alerted.discard(p)
        seen = now


@admin_only
async def admin_poll(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """«🗳 Опрос»: результаты последнего опроса или сразу создание нового."""
    polls = load_state()["polls"]
    if not polls:
        await poll_new_ask(update.message, ctx)
        return
    pid = max(polls, key=int)
    await update.message.reply_text(admin_poll_text(pid, polls[pid]), reply_markup=admin_poll_buttons(pid, polls[pid]))


def admin_poll_text(pid, poll):
    voted = len(poll["votes"])
    return (f"🗳 Опрос №{pid} от {fmt_day(poll['created'])}: {poll['q']}\n"
            f"Разослан: {poll.get('sent', 0)}, проголосовали: {voted}\n\n" + poll_results(poll))


def admin_poll_buttons(pid, poll):
    row = [InlineKeyboardButton("🔄 Обновить", callback_data=f"poll:show:{pid}")]
    if not poll.get("closed"):
        row.append(InlineKeyboardButton("🔒 Закрыть", callback_data=f"poll:close:{pid}"))
    return InlineKeyboardMarkup([row, [InlineKeyboardButton("🆕 Новый опрос", callback_data="poll:new")]])


async def poll_new_ask(message, ctx):
    ctx.user_data["await"] = "poll"
    await message.reply_text("Пришлите опрос одним сообщением: первая строка — вопрос, дальше варианты ответа, "
                             "каждый с новой строки (от 2 до 10). Например:\n\n"
                             "Чем пользуетесь чаще?\nТелефон\nКомпьютер\nОбоими")


async def on_admin_poll(query, ctx, arg):
    what, _, pid = arg.partition(":")
    await query.answer()
    if what == "new":
        await poll_new_ask(query.message, ctx)
        return
    if what == "no":
        ctx.user_data.pop("poll_draft", None)
        await query.edit_message_text("Опрос отменён.")
        return
    if what == "yes":
        draft = ctx.user_data.pop("poll_draft", None)
        if not draft:
            await query.edit_message_text(f"Опрос потерялся — нажмите «{ABTN_POLL}» ещё раз.")
            return
        async with lock:
            state = load_state()
            pid = str(state["next_poll"])
            state["next_poll"] += 1
            state["polls"][pid] = {**draft, "votes": {}, "created": int(time.time()), "closed": False}
            save_state(state)
        await query.edit_message_text("🗳 Рассылаю опрос…")
        poll = state["polls"][pid]
        sent = 0
        for uid in list(state["users"]):
            try:
                await USER_BOT.send_message(int(uid), f"🗳 Опрос\n\n{poll['q']}", reply_markup=poll_buttons(pid, poll))
                sent += 1
            except Exception:
                pass
        async with lock:
            state = load_state()
            state["polls"][pid]["sent"] = sent
            save_state(state)
        poll = state["polls"][pid]
        await query.edit_message_text(admin_poll_text(pid, poll), reply_markup=admin_poll_buttons(pid, poll))
        return
    async with lock:
        state = load_state()
        poll = state["polls"].get(pid)
        if not poll:
            await query.edit_message_text("Опрос не найден.")
            return
        if what == "close":
            poll["closed"] = True
            save_state(state)
    try:
        await query.edit_message_text(admin_poll_text(pid, poll), reply_markup=admin_poll_buttons(pid, poll))
    except Exception:
        pass  # ничего не изменилось


@admin_only
async def admin_news_ask(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    ctx.user_data["await"] = "news"
    await update.message.reply_text(
        f"Напишите, что нового — это получат все клиенты, с сегодняшней датой ({fmt_day(time.time())}).\n"
        "Например: «Добавили подключение роутеров Keenetic».")


# Предупреждение всем клиентам с действующими конфигами: о работах, сбое, что всё починили.
WARN_TEMPLATES = {
    "work": ("🔧 Работы", "🔧 Ведём технические работы на сервере. VPN может ненадолго отключаться — "
                         "это скоро закончится, ничего делать не нужно."),
    "fail": ("🔴 Сбой", "🔴 Сейчас сбой: VPN может не подключаться. Мы уже чиним — напишем, когда всё заработает."),
    "slow": ("🐢 Медленно", "🐢 Сейчас VPN может работать медленнее обычного — разбираемся."),
    "ok": ("✅ Починили", "✅ Всё починили, VPN снова работает. Если не подключается — выключите и снова "
                         "включите туннель в AmneziaWG."),
}


def warn_recipients(state):
    """Кому слать предупреждение: клиенты, у которых есть действующий конфиг."""
    return sorted({p["user"] for p in state["peers"].values() if peer_active(p)})


async def warn_preview(message, ctx, text, edit=False):
    ctx.user_data["warn_text"] = text
    n = len(warn_recipients(load_state()))
    body = f"Клиенты получат:\n\n{text}\n\nРазослать {n} клиентам с действующими конфигами?"
    markup = InlineKeyboardMarkup([[InlineKeyboardButton(f"⚠️ Разослать ({n})", callback_data="wrn:yes"),
                                    InlineKeyboardButton("Отмена", callback_data="wrn:no")]])
    if edit:
        await message.edit_text(body, reply_markup=markup)
    else:
        await message.reply_text(body, reply_markup=markup)


@admin_only
async def admin_warn(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    ctx.user_data.pop("await", None)
    rows = [[InlineKeyboardButton(label, callback_data=f"wrn:t:{k}")] for k, (label, _) in WARN_TEMPLATES.items()]
    rows.append([InlineKeyboardButton("✏️ Свой текст", callback_data="wrn:own")])
    await update.message.reply_text("⚠️ Предупреждение всем клиентам. Выберите готовый текст или напишите свой:",
                                    reply_markup=InlineKeyboardMarkup(rows))


@admin_only
async def admin_resend_ask(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    ctx.user_data["await"] = "resend"
    await update.message.reply_text(
        "Напишите, что поменялось в конфиге — это увидят клиенты.\n"
        "Например: «теперь работают российские сайты с включённым VPN».")


async def resend_confirm(update, ctx):
    text = update.message.text.strip()
    ctx.user_data["resend_text"] = text
    state = load_state()
    peers = [p for p in state["peers"].values() if peer_active(p)]
    users = {p["user"] for p in peers}
    await update.message.reply_text(
        f"Клиенты получат:\n\n{resend_message(text)}\n\n"
        f"Активных конфигов: {len(peers)}, клиентов: {len(users)}. Сроки не меняются.\n\n"
        "Что разослать?\n"
        "• Режим — клиент ответит «Пользуюсь» / «Не пользуюсь» и получит конфиг этого режима.\n"
        "• Все сразу — кнопка на каждый конфиг клиента, файл по нажатию.",
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton(MODES["smart"], callback_data="resend:m:smart")],
            [InlineKeyboardButton(MODES["split"], callback_data="resend:m:split")],
            [InlineKeyboardButton(MODES["game"], callback_data="resend:m:game"),
             InlineKeyboardButton(MODES["pcgame"], callback_data="resend:m:pcgame")],
            [InlineKeyboardButton("📦 Все сразу", callback_data="resend:yes")],
            [InlineKeyboardButton("Отмена", callback_data="resend:no")],
        ]))


def resend_message(text):
    return f"🔄 Обновление конфига — {text}"


def device_peers(state, uid):
    """Действующие конфиги клиента для устройств (у роутеров режимов нет)."""
    return {k: p for k, p in user_peers(state, uid).items() if peer_active(p) and p.get("kind") not in ROUTER_KINDS}


async def resend_mode(query, text, mode):
    """Рассылка одного режима: клиент отвечает, пользуется ли им, и получает конфиг этого режима."""
    state = load_state()
    users = {p["user"] for p in state["peers"].values()
             if peer_active(p) and p.get("kind") not in ROUTER_KINDS}
    buttons = InlineKeyboardMarkup([[
        InlineKeyboardButton("✅ Пользуюсь", callback_data=f"rsy:{mode}"),
        InlineKeyboardButton("❌ Не пользуюсь", callback_data="rsn:"),
    ]])
    sent, failed = 0, []
    for uid in users:
        try:
            await USER_BOT.send_message(
                int(uid), f"{resend_message(text)}\n\nОбновился режим «{MODES[mode]}». Вы им пользуетесь?",
                reply_markup=buttons)
            await asyncio.sleep(0.05)
            sent += 1
        except Exception:
            failed.append(user_name(state, uid))
    result = f"📤 Режим «{MODES[mode]}»: спросил {sent} из {len(users)} клиентов."
    if failed:
        result += "\nНе удалось (не нажимали /start или заблокировали бота): " + ", ".join(failed)[:3000]
    await query.message.reply_text(result, reply_markup=ADMIN_KEYBOARD)


async def resend_all(query, text):
    state = load_state()
    by_user = {}
    for pub, p in state["peers"].items():
        if peer_active(p):
            by_user.setdefault(p["user"], []).append((pub, p))
    sent, failed = 0, []
    for uid, peers in by_user.items():
        # Не заваливаем чат файлами: кнопка на каждый конфиг, файлы — по нажатию.
        buttons = InlineKeyboardMarkup([[InlineKeyboardButton(f"📥 Получить {title(p)}", callback_data=f"get:{pub}")]
                                        for pub, p in peers])
        try:
            await USER_BOT.send_message(
                int(uid), f"{resend_message(text)}\n\nНажмите на конфиг, чтобы получить обновлённый файл. "
                          "Старый в приложении можно удалить.", reply_markup=buttons)
            await asyncio.sleep(0.05)
            sent += 1
        except Exception:
            log.exception("не удалось разослать конфиги %s", uid)
            failed.append(user_name(state, uid))
    text = f"📤 Разослано клиентам: {sent} из {len(by_user)}."
    if failed:
        text += "\nНе удалось (не нажимали /start или заблокировали бота): " + ", ".join(failed)[:3000]
    await query.message.reply_text(text, reply_markup=ADMIN_KEYBOARD)


@admin_only
async def admin_stats(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    state = load_state()
    names = {pub: f"{user_name(state, p['user'])} / {title(p)}" for pub, p in state["peers"].items()}
    now = time.time()
    rows = []
    dumps = [run(["awg", "show", IFACE, "dump"])]
    if plain_routers():
        dumps.append(run(["awg", "show", ROUTER_IFACE, "dump"]))
    for line in [line for dump in dumps for line in dump.splitlines()[1:]]:
        f = line.split("\t")
        pub, handshake, rx, tx = f[0], int(f[4]), int(f[5]), int(f[6])
        ago = "никогда" if not handshake else f"{int(now - handshake) // 60} мин назад"
        rows.append(f"{names.get(pub, pub[:8])}: вход {ago}, ↓{rx / 2**20:.0f} МБ ↑{tx / 2**20:.0f} МБ")
    active = sum(1 for p in state["peers"].values() if peer_active(p) and not is_admin(p["user"]))
    # Деньги — переводы (оплаты и пополнения); оплата с баланса — те же деньги второй раз, её не считаем.
    money = [p for p in state["payments"].values() if p["status"] == "approved" and p.get("via") != "balance"]
    approved = len(money)
    revenue = sum(p.get("price", PRICE) for p in money)
    balances = sum(u.get("balance", 0) for u in state["users"].values())
    await update.message.reply_text(
        f"Оплаченных конфигов сейчас: {active}\nОдобренных оплат всего: {approved} "
        f"(≈ {revenue} ₽)\nНа балансах клиентов: {balances} ₽\n\n" + ("\n".join(rows) or "Подключений нет."),
        reply_markup=ADMIN_KEYBOARD)


@admin_only
async def admin_send(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if len(ctx.args) < 2 or not ctx.args[0].isdigit():
        await update.message.reply_text("Использование: /send ID текст")
        return
    if full_banned(load_state(), int(ctx.args[0])):
        await update.message.reply_text("У клиента полный бан. Сообщение не отправлено.")
        return
    await USER_BOT.send_message(int(ctx.args[0]), " ".join(ctx.args[1:]))
    await update.message.reply_text("Отправлено.")


@admin_only
async def admin_broadcast(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not ctx.args:
        await update.message.reply_text("Использование: /broadcast текст")
        return
    text = update.message.text.split(maxsplit=1)[1]
    sent = 0
    for uid in load_state()["users"]:
        try:
            await USER_BOT.send_message(int(uid), text)
            sent += 1
        except Exception:
            pass
        await asyncio.sleep(0.05)
    await update.message.reply_text(f"Отправлено: {sent}.")


# ---------- обращения в поддержку ----------
# Статусы: open — ждёт решения; refund_wait — ждём реквизиты клиента;
# refund_ready — реквизиты есть, ждём перевода; closed — закрыто.

TICKET_STATUS = {
    "open": "🟡 открыто — ждёт вашего ответа",
    "answered": "💬 вы ответили, ждём клиента",
    "refund_wait": "💸 возврат: ждём реквизиты клиента",
    "refund_ready": "💸 возврат: реквизиты получены, нужно перевести",
    "closed": "✅ закрыто",
}


def ticket_buttons(tid, status):
    if status in ("open", "answered"):
        return InlineKeyboardMarkup([
            [InlineKeyboardButton("💬 Ответить", callback_data=f"tk:reply:{tid}"),
             InlineKeyboardButton("🎁 Дать конфиг", callback_data=f"tk:give:{tid}")],
            [InlineKeyboardButton("💸 Вернуть деньги", callback_data=f"tk:refund:{tid}"),
             InlineKeyboardButton("❌ Отклонить", callback_data=f"tk:reject:{tid}")],
            [InlineKeyboardButton("🚫 Спам", callback_data=f"tk:spam:{tid}")],
        ])
    if status == "refund_ready":
        return InlineKeyboardMarkup([
            [InlineKeyboardButton("✅ Деньги отправлены", callback_data=f"tk:paid:{tid}")],
            [InlineKeyboardButton("❌ Отклонить", callback_data=f"tk:reject:{tid}")],
        ])
    if status == "refund_wait":
        return InlineKeyboardMarkup([[InlineKeyboardButton("❌ Отклонить", callback_data=f"tk:reject:{tid}")]])
    return None


def ticket_dialog(t):
    """Переписка по обращению: первое сообщение клиента, ответы и дополнительные вопросы."""
    msgs = t.get("messages") or [{"from": "client", "text": t["text"]}]
    who = {"client": "👤 Клиент", "admin": "💬 Вы"}
    return "\n\n".join(f"{who[m['from']]}: {m['text']}" for m in msgs[-8:])


def leave_ticket(ctx):
    """Клиент вышел из переписки по обращению: следующие сообщения в него не попадут."""
    if (ctx.user_data.get("await") or "").startswith(("ticket", "rename")):
        ctx.user_data.pop("await")
    ctx.user_data.pop("album", None)
    ctx.user_data.pop("ticket_topic", None)


def open_ticket_buttons(tid):
    """Кнопки под сообщением «обращение принято»: клиент ещё пишет, ответа пока нет."""
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("✅ Вопрос решён", callback_data=f"tku:ok:{tid}"),
         InlineKeyboardButton("🏠 В меню", callback_data=f"tku:menu:{tid}")],
    ])


def client_ticket_buttons(tid):
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("✅ Вопрос решён", callback_data=f"tku:ok:{tid}")],
        [InlineKeyboardButton("❓ Задать ещё вопрос", callback_data=f"tku:more:{tid}"),
         InlineKeyboardButton("🏠 В меню", callback_data=f"tku:menu:{tid}")],
    ])


def ticket_text(state, tid):
    t = state["tickets"][tid]
    peers = user_peers(state, t["user"])
    configs = "\n".join(f"  {title(p)} — {peer_status(p)}" for p in peers.values()) or "  нет"
    text = (f"📨 Обращение №{tid} от {fmt_date(t['created'])}\n"
            f"{user_name(state, t['user'])} · ID {t['user']}\n"
            f"Статус: {TICKET_STATUS[t['status']]}\n\n"
            f"{ticket_dialog(t)}\n\nКонфиги клиента:\n{configs}")
    if t.get("requisites"):
        text += f"\n\n💳 Реквизиты для возврата:\n{t['requisites']}"
    if t.get("result"):
        text += f"\n\nИтог: {t['result']}"
    return text[:4000]


async def notify_admins(text, buttons=None):
    for admin in ADMINS:
        try:
            await ADMIN_BOT.send_message(admin, text, reply_markup=buttons)
        except Exception:
            log.exception("не удалось написать админу %s", admin)


def fmt_left(seconds):
    """Сколько осталось, по-человечески: «7 мин», «2 ч 5 мин», «1 д 3 ч»."""
    minutes = max(1, int((seconds + 59) // 60))
    days, rest = divmod(minutes, 1440)
    hours, mins = divmod(rest, 60)
    parts = [f"{days} д" if days else "", f"{hours} ч" if hours else "", f"{mins} мин" if mins and not days else ""]
    return " ".join(p for p in parts if p) or "1 мин"


def support_ban_text(state, uid):
    """Текст запрета на обращения за спам или None, если запрета нет."""
    until = state["users"].get(str(uid), {}).get("support_ban_until", 0)
    if until <= time.time():
        return None
    return (f"🚫 Вы не можете отправить обращение, пока не пройдёт ещё {fmt_left(until - time.time())} "
            f"(до {fmt_date(until)}): вы заблокированы за спам.")


async def support_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    banned = support_ban_text(load_state(), update.effective_user.id)
    if banned:
        await update.message.reply_text(banned, reply_markup=KEYBOARD)
        return
    ctx.user_data.pop("pay_for", None)
    ctx.user_data.pop("album", None)
    ctx.user_data["await"] = "ticket"
    ctx.user_data.pop("ticket_topic", None)
    await update.message.reply_text(SUPPORT_TEXT, reply_markup=SUPPORT_BUTTONS)


async def create_ticket(update: Update, ctx: ContextTypes.DEFAULT_TYPE, text=None, photo=None):
    banned = support_ban_text(load_state(), update.effective_user.id)
    if banned:
        await update.message.reply_text(banned, reply_markup=KEYBOARD)
        return
    text = (text if text is not None else update.message.text).strip()
    topic = ctx.user_data.pop("ticket_topic", None)
    if topic:
        text = f"{topic}\n{text}"
    async with lock:
        state = load_state()
        get_user(state, update.effective_user)
        tid = str(state["next_ticket"])
        state["next_ticket"] += 1
        state["tickets"][tid] = {"user": str(update.effective_user.id), "text": text[:2000],
                                 "status": "open", "created": int(time.time()),
                                 "messages": [{"from": "client", "text": text[:2000]}]}
        save_state(state)
    ctx.user_data["await"] = f"ticket_more:{tid}"
    await update.message.reply_text(
        f"Обращение №{tid} принято. Если нужно, допишите сообщения или пришлите ещё скриншоты — "
        "всё попадёт в это обращение. Администратор ответит здесь, в боте.",
        reply_markup=open_ticket_buttons(tid))
    if photo:
        # file_id одного бота не годится для другого — пересылаем картинку и запоминаем file_id админ-бота.
        photo_id = None
        for admin in ADMINS:
            try:
                sent = await ADMIN_BOT.send_photo(admin, photo=io.BytesIO(photo), caption=f"📎 Скриншот к обращению №{tid}")
                photo_id = photo_id or sent.photo[-1].file_id
            except Exception:
                log.exception("не удалось отправить скриншот админу %s", admin)
        if photo_id:
            async with lock:
                state = load_state()
                state["tickets"][tid]["photo"] = photo_id
                save_state(state)
    await notify_admins(f"🆘 Новое обращение\n\n{ticket_text(state, tid)}", ticket_buttons(tid, "open"))


async def save_requisites(update: Update, ctx: ContextTypes.DEFAULT_TYPE, tid):
    async with lock:
        state = load_state()
        state["users"][str(update.effective_user.id)].pop("await_requisites", None)
        t = state["tickets"].get(tid)
        if not t or t["status"] != "refund_wait":
            save_state(state)
            await update.message.reply_text("Это обращение уже закрыто.", reply_markup=KEYBOARD)
            return
        t["requisites"] = update.message.text.strip()[:500]
        t["status"] = "refund_ready"
        save_state(state)
    await update.message.reply_text(f"Реквизиты по обращению №{tid} получены. Администратор переведёт деньги "
                                    "и пришлёт подтверждение.", reply_markup=KEYBOARD)
    await notify_admins(f"💳 Реквизиты для возврата\n\n{ticket_text(state, tid)}", ticket_buttons(tid, "refund_ready"))


async def ticket_followup(update, ctx, tid, text, photo=None):
    """Дополнительное сообщение клиента: обращение снова ждёт ответа администратора."""
    banned = support_ban_text(load_state(), update.effective_user.id)
    if banned:
        leave_ticket(ctx)
        await update.message.reply_text(banned, reply_markup=KEYBOARD)
        return
    group = update.message.media_group_id
    if group and group == ctx.user_data.get("album"):
        # Следующее фото того же альбома: просто пересылаем админу, без лишних сообщений.
        for admin in ADMINS:
            try:
                await ADMIN_BOT.send_photo(admin, photo=io.BytesIO(photo), caption=f"📎 Скриншот к обращению №{tid}")
            except Exception:
                log.exception("не удалось отправить скриншот админу %s", admin)
        return
    ctx.user_data["album"] = group
    async with lock:
        state = load_state()
        t = state["tickets"].get(tid)
        if not t or t["status"] == "closed":
            save_state(state)
            leave_ticket(ctx)
            await update.message.reply_text("Это обращение уже закрыто. Чтобы задать новый вопрос — "
                                            f"«{BTN_SUPPORT}».", reply_markup=KEYBOARD)
            return
        t.setdefault("messages", [{"from": "client", "text": t["text"]}]).append({"from": "client", "text": text[:2000]})
        if t["status"] == "answered":
            t["status"] = "open"
        save_state(state)
    await update.message.reply_text(f"Добавлено к обращению №{tid}. Администратор ответит здесь.",
                                    reply_markup=open_ticket_buttons(tid))
    if photo:
        for admin in ADMINS:
            try:
                await ADMIN_BOT.send_photo(admin, photo=io.BytesIO(photo), caption=f"📎 Скриншот к обращению №{tid}")
            except Exception:
                log.exception("не удалось отправить скриншот админу %s", admin)
    await notify_admins(f"❓ Клиент задал ещё вопрос\n\n{ticket_text(state, tid)}",
                        ticket_buttons(tid, state["tickets"][tid]["status"]))


async def on_client_ticket_button(query, ctx, action, tid):
    state = load_state()
    t = state["tickets"].get(tid)
    if not t or t["user"] != str(query.from_user.id):
        await query.edit_message_reply_markup(reply_markup=None)
        return
    await query.edit_message_reply_markup(reply_markup=None)
    if action in ("ok", "menu"):
        leave_ticket(ctx)
    if action == "ok":
        if t["status"] != "closed":
            await close_ticket(tid, "решено (подтвердил клиент)", f"✅ Обращение №{tid} закрыто. Спасибо!")
            await notify_admins(f"✅ Клиент отметил обращение №{tid} решённым.")
    elif action == "more":
        if t["status"] == "closed":
            await query.message.reply_text(f"Обращение закрыто. Чтобы задать новый вопрос — «{BTN_SUPPORT}».",
                                           reply_markup=KEYBOARD)
            return
        ctx.user_data["await"] = f"ticket_more:{tid}"
        ctx.user_data.pop("album", None)
        await query.message.reply_text("Напишите ваш вопрос (можно несколько сообщений и скриншотов). "
                                       "Передумали — напишите «отмена».")
    else:
        await query.message.reply_text("Главное меню 👇", reply_markup=KEYBOARD)


async def rename_peer(update, ctx, pub, label):
    """Новое название конфига. Ответ клиента удаляется, исходное сообщение снова становится экраном конфига."""
    chat_id, msg_id = ctx.user_data.pop("rename_msg", (update.effective_chat.id, None))
    try:
        await update.message.delete()
    except Exception:
        pass

    async def show(note, again=False):
        if again:  # ждём название ещё раз
            ctx.user_data["await"] = f"rename:{pub}"
            ctx.user_data["rename_msg"] = (chat_id, msg_id)
        state = load_state()
        peer = state["peers"].get(pub)
        if not peer:
            return
        if again:
            text, buttons = f"{note}\n\n✏️ Напишите другое название.", InlineKeyboardMarkup([[back_button(pub)]])
        else:
            text, buttons = config_card(state, pub, peer, back=len(user_peers(state, peer["user"])) > 1)
            text = f"{note}\n\n{text}"
        try:
            if msg_id:
                await ctx.bot.edit_message_text(text, chat_id=chat_id, message_id=msg_id, reply_markup=buttons)
            else:
                await ctx.bot.send_message(chat_id, text, reply_markup=buttons)
        except Exception:
            pass

    label = " ".join(label.split())
    if label.lower() in ("отмена", "отменить", "cancel"):
        await show("Название не изменено.")
        return
    if not 1 <= len(label) <= 30:
        await show("Название — от 1 до 30 символов.", again=True)
        return
    async with lock:
        state = load_state()
        peer = state["peers"].get(pub)
        if not peer or peer["user"] != str(update.effective_user.id):
            return
        others = [p for k, p in user_peers(state, update.effective_user.id).items() if k != pub]
        if any(p.get("label", "").lower() == label.lower() or p["name"].lower() == label.lower() for p in others):
            await show("Такое название уже есть у другого конфига.", again=True)
            return
        peer["label"] = label
        save_state(state)
    await show("✅ Название изменено." + (" Чтобы оно появилось и в приложении — скачайте файл заново."
                                          if TUNNEL_NAME.fullmatch(label) else ""))


async def user_text(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Свободный текст клиента: обращение, реквизиты для возврата или просто возврат в меню."""
    waiting = ctx.user_data.get("await") or ""
    if waiting == "birthday":
        await birthday_answer(update, ctx)
        return
    if waiting.startswith("source:"):
        await source_answer(update, ctx)
        return
    if waiting in ("ref", "ref_set"):
        text = update.message.text.strip()
        async with lock:
            state = load_state()
            u = get_user(state, update.effective_user)
            rid = parse_ref(state, update.effective_user.id, text)
            if rid:
                u["ref"] = rid
                save_state(state)
        if not rid:
            await update.message.reply_text("Такого клиента нет. Проверьте ID (одно число) и пришлите ещё раз.")
            return
        ctx.user_data.pop("await")
        if waiting == "ref_set":
            await update.message.reply_text(f"✅ Записал: вас пригласил {user_name(state, rid)}. Когда оплатите VPN, "
                                            "друг получит зачёт.", reply_markup=KEYBOARD)
            return
        await request_access(update.effective_user)
        await update.message.reply_text(closed_text(state, update.effective_user.id))
        return
    if waiting == "topup":
        text = update.message.text.strip().replace("₽", "").replace(" ", "")
        if text.isdigit():
            if int(text) < TOPUP_MIN:
                await update.message.reply_text(f"Минимум — {TOPUP_MIN} ₽. Напишите сумму ещё раз.")
                return
            await topup_screen(update.message, ctx, int(text))
            return
        ctx.user_data.pop("await")
    if waiting.startswith("rename:"):
        ctx.user_data.pop("await")
        await rename_peer(update, ctx, waiting.partition(":")[2], update.message.text.strip())
        return
    if waiting.startswith("ticket_more:"):
        if update.message.text.strip().lower() in ("отмена", "отменить", "cancel"):
            leave_ticket(ctx)
            await update.message.reply_text("Хорошо, вы вышли из обращения. Главное меню 👇", reply_markup=KEYBOARD)
            return
        await ticket_followup(update, ctx, waiting.partition(":")[2], update.message.text.strip())
        return
    if ctx.user_data.pop("await", None) == "ticket":
        if update.message.text.strip().lower() in ("отмена", "отменить", "cancel"):
            ctx.user_data.pop("ticket_topic", None)
            await update.message.reply_text("Хорошо, обращение не отправлено.", reply_markup=KEYBOARD)
            return
        await create_ticket(update, ctx)
        return
    state = load_state()
    tid = state["users"].get(str(update.effective_user.id), {}).get("await_requisites")
    if tid:
        await save_requisites(update, ctx, tid)
        return
    await start(update, ctx)


@admin_only
async def admin_tickets(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    state = load_state()
    # Только то, что ждёт действия администратора: отвеченные и ожидающие реквизитов — не здесь.
    active = [tid for tid, t in state["tickets"].items() if t["status"] in ("open", "refund_ready")]
    if not active:
        await update.message.reply_text("Открытых обращений нет.", reply_markup=ADMIN_KEYBOARD)
        return
    await update.message.reply_text(f"Открытых обращений: {len(active)}.", reply_markup=ADMIN_KEYBOARD)
    for tid in active[-20:]:
        if state["tickets"][tid].get("photo"):
            await update.message.reply_photo(state["tickets"][tid]["photo"], caption=f"📎 Скриншот к обращению №{tid}")
        await update.message.reply_text(ticket_text(state, tid),
                                        reply_markup=ticket_buttons(tid, state["tickets"][tid]["status"]))


async def close_ticket(tid, result, client_text):
    async with lock:
        state = load_state()
        t = state["tickets"][tid]
        t["status"] = "closed"
        t["result"] = result
        t["closed"] = int(time.time())
        state["users"].get(t["user"], {}).pop("await_requisites", None)
        save_state(state)
    try:
        await USER_BOT.send_message(int(t["user"]), client_text, reply_markup=KEYBOARD)
    except Exception:
        pass
    return state


async def ban_for_spam(tid, minutes):
    """Закрывает обращение как спам и запрещает клиенту новые обращения на minutes минут."""
    until = time.time() + minutes * 60
    async with lock:
        state = load_state()
        uid = state["tickets"][tid]["user"]
        state["users"].setdefault(uid, {"name": uid})["support_ban_until"] = int(until)
        save_state(state)
    return await close_ticket(
        tid, f"спам, обращения запрещены на {fmt_left(minutes * 60)}",
        f"🚫 Вы заблокированы за спам: отправлять обращения нельзя {fmt_left(minutes * 60)} "
        f"(до {fmt_date(until)}).")


async def on_ticket_button(query, ctx, action, tid):
    minutes = None
    if action == "spamset":
        tid, _, minutes = tid.partition(":")
    state = load_state()
    t = state["tickets"].get(tid)
    if not t or t["status"] == "closed":
        await query.answer("Обращение уже закрыто.")
        return
    await query.answer()
    uid = int(t["user"])

    if action == "reply":
        ctx.user_data["await"] = f"tk_reply:{tid}"
        await query.message.reply_text(f"Напишите ответ клиенту по обращению №{tid}.")
    elif action == "give":
        ctx.user_data["await"] = f"tk_give:{tid}"
        await query.message.reply_text(f"На сколько дней выдать новый конфиг по обращению №{tid}? Пришлите число, "
                                       f"например {DAYS}.")
    elif action == "refund":
        async with lock:
            state = load_state()
            state["tickets"][tid]["status"] = "refund_wait"
            state["users"].setdefault(str(uid), {"name": str(uid)})["await_requisites"] = tid
            save_state(state)
        try:
            await USER_BOT.send_message(
                uid, f"💸 По обращению №{tid} администратор оформляет возврат денег.\n\n"
                     "Пришлите сюда одним сообщением реквизиты: номер телефона или карты, банк и имя получателя.",
                reply_markup=KEYBOARD)
        except Exception:
            pass
        await query.edit_message_text(ticket_text(state, tid), reply_markup=ticket_buttons(tid, "refund_wait"))
    elif action == "paid":
        state = await close_ticket(tid, "деньги возвращены",
                                   f"✅ По обращению №{tid} деньги отправлены на ваши реквизиты.")
        await query.edit_message_text(ticket_text(state, tid))
    elif action == "reject":
        state = await close_ticket(tid, "отклонено", f"Обращение №{tid} закрыто администратором.")
        await query.edit_message_text(ticket_text(state, tid))
    elif action == "spam":
        await query.message.reply_text(
            f"🚫 На сколько запретить клиенту обращения? (обращение №{tid} закроется)",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("10 минут", callback_data=f"tk:spamset:{tid}:10"),
                 InlineKeyboardButton("1 час", callback_data=f"tk:spamset:{tid}:60"),
                 InlineKeyboardButton("1 день", callback_data=f"tk:spamset:{tid}:1440")],
                [InlineKeyboardButton("✏️ Своё число минут", callback_data=f"tk:spamask:{tid}")],
            ]))
    elif action == "spamask":
        ctx.user_data["await"] = f"tk_spam:{tid}"
        await query.message.reply_text(f"Пришлите, на сколько минут запретить обращения (обращение №{tid}).")
    elif action == "spamset":
        state = await ban_for_spam(tid, int(minutes))
        await query.edit_message_text(ticket_text(state, tid))


async def admin_ticket_text(update, ctx, waiting):
    kind, _, tid = waiting.partition(":")
    state = load_state()
    t = state["tickets"].get(tid)
    if not t or t["status"] == "closed":
        await update.message.reply_text("Обращение уже закрыто.", reply_markup=ADMIN_KEYBOARD)
        return
    text = update.message.text.strip()
    if kind == "tk_reply":
        try:
            await USER_BOT.send_message(int(t["user"]), f"💬 Ответ по обращению №{tid}:\n\n{text}",
                                        reply_markup=client_ticket_buttons(tid))
        except Exception:
            await update.message.reply_text("Клиенту написать не удалось.", reply_markup=ADMIN_KEYBOARD)
            return
        async with lock:
            state = load_state()
            t = state["tickets"][tid]
            t.setdefault("messages", [{"from": "client", "text": t["text"]}]).append({"from": "admin", "text": text[:2000]})
            if t["status"] == "open":
                t["status"] = "answered"
            save_state(state)
        await update.message.reply_text(
            "Ответ отправлен. Обращение убрано из «Жалоб»: если клиент задаст ещё вопрос, оно вернётся, "
            "а вам придёт уведомление.", reply_markup=ADMIN_KEYBOARD)
        return
    if not text.isdigit() or int(text) <= 0:
        ctx.user_data["await"] = waiting
        await update.message.reply_text("Нужно число минут, например 30." if kind == "tk_spam"
                                        else f"Нужно число дней, например {DAYS}.")
        return
    if kind == "tk_spam":
        state = await ban_for_spam(tid, int(text))
        await update.message.reply_text(ticket_text(state, tid), reply_markup=ADMIN_KEYBOARD)
        return
    result = await grant(int(t["user"]), NEW, int(text), paid=False)
    state = await close_ticket(tid, f"выдан конфиг на {text} дн.",
                               f"✅ Обращение №{tid} решено: вам выдан новый конфиг на {text} дн. (файл выше).")
    await update.message.reply_text(f"{ticket_text(state, tid)}\n\n{result}", reply_markup=ADMIN_KEYBOARD)


# ---------- окончание подписок ----------

async def check_expiry():
    now = time.time()
    notify = []
    async with lock:
        state = load_state()
        old_state = json.loads(json.dumps(state))
        expired = False
        for uid, u in state["users"].items():
            until = u.get("pro_until", 0)
            if until and until <= now and not u.get("pro_notified"):
                u["pro_notified"] = True
                notify.append((uid, "Срок Pro закончился. Теперь у вас Free. Оплаченные сроки конфигов "
                                    "и подарочные дни сохранились. Снова подключить Pro — /pro.", None))
        unblocked = [uid for uid, u in state["users"].items() if 0 < u.get("blocked_until", 0) <= now]
        for uid in unblocked:
            state["users"][uid].pop("blocked_until")
            expired = True  # конфиги снова попадут на сервер
            notify.append((uid, "✅ Блокировка снята — VPN снова работает.", None))
        for pub, p in state["peers"].items():
            p.setdefault("made", int(now))  # конфигам из старых версий — отсчёт для автоудаления с сегодня
            if is_admin(p["user"]) or not p["until"]:
                continue
            left = p["until"] - now
            renew = "Продлить — кнопкой ниже 👇"
            if left <= 0 and p["warned"] < 3:
                p["warned"] = 3
                expired = True
                notify.append((p["user"], f"Срок конфига {title(p)} закончился, он отключён. {renew}", pub))
            elif 0 < left <= DAY and p["warned"] < 2:
                p["warned"] = 2
                notify.append((p["user"], f"Конфиг {title(p)} отключится {fmt_date(p['until'])} — "
                                          f"меньше чем через сутки. {renew}", pub))
            elif DAY < left <= 3 * DAY and p["warned"] < 1:
                p["warned"] = 1
                notify.append((p["user"], f"Конфиг {title(p)} работает до {fmt_date(p['until'])}. {renew}", pub))
        if expired:
            apply_or_rollback(state, old_state)
        save_state(state)
    state = load_state()
    for uid, text, pub in notify:
        markup = renew_buttons(state, pub) if pub and pub in state["peers"] else KEYBOARD
        if pub and balance(state, uid) >= plan(state, pub, 1)[2]:
            text += f"\n💰 На балансе {balance(state, uid)} ₽ — хватит на продление."
        try:
            await USER_BOT.send_message(int(uid), text, reply_markup=markup)
        except Exception:
            log.warning("не удалось уведомить %s", uid)


def renew_buttons(state, pub):
    """Кнопки в напоминании о сроке: хватает баланса — продлить сразу; иначе — выбор срока и пополнение."""
    uid = state["peers"][pub]["user"]
    rows = []
    for months, days, price in plans(state, pub):
        if balance(state, uid) >= price:
            rows.append([InlineKeyboardButton(f"✅ Продлить на {months_text(months)} — {price} ₽ с баланса",
                                              callback_data=f"bal:{months}-{price}:{pub}")])
    rows.append([InlineKeyboardButton("🔄 Продлить / пополнить баланс", callback_data=f"pln:{pub}")])
    return InlineKeyboardMarkup(rows)


async def delete_stale(days):
    """Удалить неоплаченные и закончившиеся больше days дней назад конфиги и сообщить клиентам."""
    async with lock:
        state = load_state()
        old_state = json.loads(json.dumps(state))
        pubs = stale_peers(state, days)
        if not pubs:
            return 0
        gone = [state["peers"][k] for k in pubs]
        remove_peers(state, pubs)
        apply_or_rollback(state, old_state)
        save_state(state)
    for p in gone:
        try:
            await USER_BOT.send_message(int(p["user"]), f"🗑 Конфиг {title(p)} удалён: он не был оплачен или продлён. "
                                                        f"Новый — «{BTN_BUY}».", reply_markup=KEYBOARD)
        except Exception:
            pass
    log.info("удалено неоплаченных конфигов: %d", len(gone))
    return len(gone)


# ---------- бэкап ----------

BACKUP_HOUR = int(os.environ.get("BACKUP_HOUR", "4"))  # во сколько по местному времени присылать бэкап


def make_backup():
    """Архив: база бота (клиенты, сроки, балансы, оплаты), реквизиты и конфиги VPN-сервера (его ключи —
    без них при переезде на новый сервер у всех клиентов пришлось бы менять конфиги). Токенов ботов нет."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("state.json", json.dumps(load_state(), indent=2, ensure_ascii=False))
        for path in (PAY_FILE, CONF, ROUTER_CONF, os.path.join(os.path.dirname(CONF), "awg1.conf")):
            if path and os.path.exists(path):
                z.write(path, os.path.basename(path))
    buf.seek(0)
    return buf


async def send_backup(chat_ids=None):
    state = load_state()
    name = f"aspentiv-backup-{datetime.now(TZ).strftime('%Y-%m-%d_%H-%M')}.zip"
    caption = (f"💾 Бэкап: клиентов {len(state['users'])}, конфигов {len(state['peers'])}, "
               f"оплат {len(state['payments'])}.\n🔐 Внутри ключи сервера — никому не пересылайте.\n"
               "Восстановить: /restore и пришлите этот файл.")
    for admin in chat_ids or ADMINS:
        try:
            await ADMIN_BOT.send_document(admin, document=make_backup(), filename=name, caption=caption)
        except Exception:
            log.exception("бэкап не отправился админу %s", admin)
    async with lock:
        state = load_state()
        state["settings"]["backup_at"] = int(time.time())
        save_state(state)


async def backup_loop():
    """Раз в сутки (в BACKUP_HOUR по местному времени) — бэкап админам; пропустили час — при первой возможности."""
    while True:
        await asyncio.sleep(600)
        try:
            last = load_state()["settings"].get("backup_at", 0)
            hour = datetime.now(TZ).hour
            if time.time() - last > 26 * 3600 or (hour == BACKUP_HOUR and time.time() - last > 20 * 3600):
                await send_backup()
        except Exception as e:
            await report_error("Бэкап не удался", e)


@admin_only
async def admin_icons(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """/icons — создать набор своих значков (из icons/*.png) и включить их на кнопках. /icons off — выключить."""
    if ctx.args and ctx.args[0] == "off":
        ICON_IDS.clear()
        async with lock:
            state = load_state()
            state["settings"].pop("icons", None)
            save_state(state)
        await update.message.reply_text("Значки на кнопках выключены.")
        return
    await update.message.reply_text("⏳ Создаю набор значков…")
    bot = ctx.bot
    name = f"aspentiv_icons_by_{bot.username}"
    keys = [k for k in ICON_FILES if os.path.exists(os.path.join(ICON_DIR, f"{k}.png"))]
    if not keys:
        await update.message.reply_text(f"Нет картинок в {ICON_DIR}.")
        return
    try:
        await bot.delete_sticker_set(name)  # пересоздаём, если уже был
    except Exception:
        pass
    stickers = []
    for k in keys:
        with open(os.path.join(ICON_DIR, f"{k}.png"), "rb") as f:
            stickers.append(InputSticker(f.read(), emoji_list=[ICON_FILES[k]], format="static"))
    try:
        await bot.create_new_sticker_set(update.effective_user.id, name, "aspentiv", stickers[:50],
                                         sticker_type="custom_emoji")
        ids = [st.custom_emoji_id for st in (await bot.get_sticker_set(name)).stickers]
    except Exception as e:
        await update.message.reply_text(f"Не получилось создать набор: {e}")
        return
    icons = dict(zip(keys, ids))
    ICON_IDS.clear()
    ICON_IDS.update(icons)
    for b in (USER_BOT, ADMIN_BOT):
        b._icons_ok = True  # попробовать снова
    async with lock:
        state = load_state()
        state["settings"]["icons"] = icons
        save_state(state)
    await update.message.reply_text(
        f"✅ Набор значков создан: {len(icons)} шт. — t.me/addemoji/{name}\n"
        "Значки появятся на кнопках у новых сообщений. Если у владельца бота нет Telegram Premium, "
        "Telegram их не покажет — бот тогда сам вернёт обычные кнопки.", reply_markup=ADMIN_KEYBOARD)


@admin_only
async def admin_backup(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await send_backup([update.effective_user.id])


@admin_only
async def admin_restore_ask(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    ctx.user_data["await"] = "restore"
    await update.message.reply_text("♻️ Пришлите файл бэкапа (aspentiv-backup-….zip) одним сообщением.\n"
                                    "Перед заменой бот покажет, что внутри, и спросит подтверждение.")


@admin_only
async def admin_document(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Файл бэкапа после /restore: проверяем и спрашиваем подтверждение."""
    if ctx.user_data.get("await") == "reviews":
        await review_image(update, ctx)
        return
    if ctx.user_data.get("await") != "restore":
        await update.message.reply_text("Чтобы восстановить бэкап, сначала отправьте /restore.")
        return
    doc = update.message.document
    if not doc.file_name.endswith(".zip") or doc.file_size > 20 * 2**20:
        await update.message.reply_text("Нужен .zip-файл бэкапа из этого бота.")
        return
    data = bytes(await (await doc.get_file()).download_as_bytearray())
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            new = json.loads(z.read("state.json"))
        assert isinstance(new.get("peers"), dict) and isinstance(new.get("users"), dict)
    except Exception:
        await update.message.reply_text("Это не похоже на бэкап бота: внутри нет правильного state.json.")
        return
    ctx.user_data.pop("await", None)
    ctx.user_data["restore_data"] = data
    cur = load_state()
    await update.message.reply_text(
        f"♻️ В бэкапе: клиентов {len(new['users'])}, конфигов {len(new['peers'])}, оплат {len(new.get('payments', {}))}.\n"
        f"Сейчас в боте: клиентов {len(cur['users'])}, конфигов {len(cur['peers'])}.\n\n"
        "Заменить базу бота этим бэкапом? Текущая база сохранится рядом копией.",
        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("✅ Восстановить", callback_data="rst:yes"),
                                            InlineKeyboardButton("❌ Отмена", callback_data="rst:no")]]))


async def restore_backup(data):
    """Заменяет базу бота базой из бэкапа (прежняя — копией state.json.before-restore-…) и применяет к серверу."""
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        state = normalize_state(json.loads(z.read("state.json")))
    async with lock:
        old_state = load_state()
        backup_dir = os.path.dirname(os.path.abspath(STATE_DB))
        fd, _ = tempfile.mkstemp(prefix="state.json.before-restore-", dir=backup_dir)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(old_state, f, indent=2, ensure_ascii=False)
        apply_or_rollback(state, old_state)
        try:
            save_state(state)
        except Exception:
            apply_or_rollback(old_state, state)
            raise
    return state


async def expiry_loop():
    while True:
        try:
            await check_expiry()
            if load_state()["settings"].get("autodel"):
                await delete_stale(AUTODEL_DAYS)
        except Exception as e:
            await report_error("Ошибка проверки сроков", e)
        try:
            await birthday_reminders()
        except Exception:
            log.exception("Ошибка проверки дней рождения")
        await asyncio.sleep(600)


# ---------- запуск ----------

async def report_error(title, exc):
    """Пишет ошибку в лог и присылает её администраторам в админ-бот."""
    detail = exc.stderr.strip() if isinstance(exc, subprocess.CalledProcessError) and exc.stderr else repr(exc)
    # Последние строки трассировки — чтобы по сообщению было видно, где именно упало.
    frames = traceback.extract_tb(exc.__traceback__)[-3:]
    if frames:
        detail += "\n" + "\n".join(f"{os.path.basename(f.filename)}:{f.lineno} {f.name}: {f.line}" for f in frames)
    log.error("%s: %s", title, detail, exc_info=exc)
    for admin in ADMINS:
        try:
            await ADMIN_BOT.send_message(admin, f"⚠️ {title}\n{detail[:3000]}")
        except Exception:
            pass


async def on_error(update, ctx: ContextTypes.DEFAULT_TYPE):
    # Нажатие кнопки, на которое бот не успел ответить (был выключен или долго работал):
    # действие уже выполнено, а сама ошибка ничего не значит.
    if "query is too old" in str(ctx.error).lower() or "query id is invalid" in str(ctx.error).lower():
        return
    # Telegram не ответил вовремя (сбой связи на секунду) — библиотека сама переподключится; админу не пишем.
    if isinstance(ctx.error, (TimedOut, NetworkError)):
        log.warning("связь с Telegram: %r", ctx.error)
        return
    await report_error("Ошибка в боте", ctx.error)
    if isinstance(update, Update) and update.effective_chat:
        try:
            await ctx.bot.send_message(update.effective_chat.id, "Что-то пошло не так, попробуйте ещё раз.")
        except Exception:
            pass


async def clear_and_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """«Почистить чат»: удаляет переписку и присылает приветствие с меню заново."""
    await clear_chat(ctx.bot, update.effective_chat.id, update.message.message_id)
    await (admin_start if ctx.bot.id == ADMIN_BOT.id else start)(update, ctx)


# ---------- чистый чат ----------
# Нажатие кнопки меню удаляет само нажатие и прошлый экран бота (его текстовые ответы на прошлое
# нажатие). Файлы конфигов, QR-коды, оплаты, оповещения и переписка поддержки не удаляются:
# запоминаются только текстовые сообщения, отправленные, пока обрабатывается кнопка меню.

CLOSE_BUTTON = InlineKeyboardButton("✖️ Закрыть", callback_data="close:")
# Без «Закрыть»: заявки, оплаты и обращения (их нельзя терять) и подсказка к ключу (там своя кнопка).
NO_CLOSE = ("bday", "bdask", "gift", "giftretry", "claimgift", "reviews", "acc", "src", "origin", "ok", "no", "tk", "tku", "kdone", "close")


def with_close(markup):
    """Добавить в конец inline-клавиатуры кнопку «✖️ Закрыть», которая удаляет сообщение."""
    if not isinstance(markup, InlineKeyboardMarkup):
        return markup
    rows = markup.inline_keyboard
    for row in rows:
        for b in row:
            if (b.callback_data or "").partition(":")[0] in NO_CLOSE:
                return markup
    return InlineKeyboardMarkup([*rows, [CLOSE_BUTTON]])


# ---------- свои значки и цвета кнопок ----------
# Значок ставится по первому эмодзи в тексте кнопки (эмодзи из текста убирается). Значки — свой набор
# custom emoji (icons/*.png), его создаёт админ командой /icons. Telegram показывает их, только если у
# владельца бота Telegram Premium (или у бота есть имя с Fragment); если Telegram откажет — значки
# выключаются сами, кнопки остаются обычными.
ICON_DIR = os.environ.get("ICON_DIR", os.path.join(os.path.dirname(os.path.abspath(__file__)), "icons"))
# значок: (файл в icons/, эмодзи для набора)
ICON_FILES = {
    "buy": "🛒", "plus": "➕", "help": "❓", "cabinet": "👤", "configs": "📄", "balance": "💰", "news": "🆕",
    "gift": "🎁", "support": "🆘", "clear": "🧹", "back": "⬅️", "download": "⬇️", "renew": "🔄", "delete": "🗑",
    "close": "✖️", "video": "🎬", "friends": "👥", "mode": "🔀", "ping": "🏓", "key": "🔑", "qr": "🔳", "ok": "✅",
    "phone": "📱", "android": "🤖", "pc": "💻", "router": "📡", "shield": "🛡", "edit": "✏️", "box": "📦",
    "card": "💳", "bolt": "⚡️", "game": "🎮", "signal": "📶", "bell": "🔔", "chart": "📊", "ban": "🚫",
    "copy": "📋", "hand": "🙋", "lock": "🔓",
}
# первое эмодзи кнопки -> значок
ICON_BY_EMOJI = {
    "➕": "plus", "❓": "help", "👤": "cabinet", "📄": "configs", "💰": "balance", "🆕": "news", "🎉": "gift",
    "🎁": "gift", "🆘": "support", "🧹": "clear", "⬅️": "back", "◀️": "back", "⬇️": "download", "📥": "download",
    "🔄": "renew", "🗑": "delete", "🗑️": "delete", "✖️": "close", "❌": "close", "🎬": "video", "👥": "friends",
    "🔀": "mode", "🏓": "ping", "🔑": "key", "🔳": "qr", "✅": "ok", "🍏": "phone", "📱": "phone", "🤖": "android",
    "💻": "pc", "🖥": "pc", "📡": "router", "🛡": "shield", "🛡️": "shield", "✏️": "edit", "📦": "box", "📤": "box",
    "💳": "card", "⚡️": "bolt", "⚡": "bolt", "🎮": "game", "📶": "signal", "🔔": "bell", "📢": "bell",
    "📊": "chart", "💸": "chart", "🚫": "ban", "⛔️": "ban", "📋": "copy", "🙋": "hand", "🔓": "lock", "▶️": "video",
    "📨": "support", "⏳": "card", "🗳": "chart", "🎯": "gift",
}
ICON_EXACT = {BTN_BUY: "buy"}
STYLE_SUCCESS = ("✅", "💳")      # зелёные кнопки
STYLE_DANGER = ("🗑", "🗑️", "🚫", "❌", "⛔️")  # красные
ICON_IDS = {}       # значок -> custom_emoji_id (из набора, созданного /icons)


def plain(text):
    """Текст кнопки без первого эмодзи (так он выглядит, когда стоит значок)."""
    first, _, rest = text.partition(" ")
    return rest if rest and (first in ICON_BY_EMOJI or text in ICON_EXACT) else text


def variants(*texts):
    """Для фильтров: текст кнопки и с эмодзи, и без (со значком)."""
    return list(dict.fromkeys([t for x in texts for t in (x, plain(x))]))


def _dress(text, cls, keep, icons=True):
    first = text.partition(" ")[0]
    kw = {}
    if first in STYLE_SUCCESS or text == BTN_BUY:
        kw["style"] = "success"
    elif first in STYLE_DANGER:
        kw["style"] = "danger"
    key = ICON_EXACT.get(text) or ICON_BY_EMOJI.get(first)
    if icons and key in ICON_IDS:
        kw["icon_custom_emoji_id"] = ICON_IDS[key]
        text = plain(text)
    return cls(text, **keep, **kw) if kw else None


BUTTON_FIELDS = ("callback_data", "url", "copy_text", "switch_inline_query", "web_app", "login_url", "pay")


def decorate(markup, icons=True):
    """Значки и цвета для всех кнопок сообщения (icons=False — только цвета)."""
    if isinstance(markup, InlineKeyboardMarkup):
        rows, changed = [], False
        for row in markup.inline_keyboard:
            new = []
            for b in row:
                nb = None
                if not (b.icon_custom_emoji_id or b.style):
                    keep = {k: getattr(b, k) for k in BUTTON_FIELDS if getattr(b, k, None) is not None}
                    nb = _dress(b.text, InlineKeyboardButton, keep, icons)
                new.append(nb or b)
                changed |= nb is not None
            rows.append(new)
        return InlineKeyboardMarkup(rows) if changed else markup
    if isinstance(markup, ReplyKeyboardMarkup):
        rows = []
        for row in markup.keyboard:
            new = []
            for b in row:
                nb = _dress(b.text, KeyboardButton, {}, icons) if not (b.icon_custom_emoji_id or b.style) else None
                new.append(nb or b)
            rows.append(new)
        return ReplyKeyboardMarkup(rows, resize_keyboard=markup.resize_keyboard, one_time_keyboard=markup.one_time_keyboard,
                                   is_persistent=markup.is_persistent, input_field_placeholder=markup.input_field_placeholder)
    return markup


def strip_icons(markup):
    """Убрать значки (если Telegram их не принял) — тексты возвращаются с эмодзи как были."""
    if isinstance(markup, InlineKeyboardMarkup):
        return InlineKeyboardMarkup([[InlineKeyboardButton(
            (next((e for e, k in ICON_BY_EMOJI.items() if ICON_IDS.get(k) == b.icon_custom_emoji_id), "") + " " + b.text).strip()
            if b.icon_custom_emoji_id else b.text,
            **{k: getattr(b, k) for k in BUTTON_FIELDS if getattr(b, k, None) is not None},
            **({"style": b.style} if b.style else {})) for b in row] for row in markup.inline_keyboard])
    if isinstance(markup, ReplyKeyboardMarkup):
        def back(b):
            if not b.icon_custom_emoji_id:
                return b
            for t in (BTN_BUY, BTN_LIST, BTN_HELP, BTN_NEWS, BTN_SUPPORT, BTN_CLEAR, BTN_BALANCE, BTN_GIVEAWAY,
                      BTN_CABINET, BTN_PRO, BTN_HOME):
                if plain(t) == b.text:
                    return KeyboardButton(t, **({"style": b.style} if b.style else {}))
            return KeyboardButton(b.text)
        return ReplyKeyboardMarkup([[back(b) for b in row] for row in markup.keyboard], resize_keyboard=markup.resize_keyboard,
                                   is_persistent=markup.is_persistent)
    return markup


class ScreenBot(ExtBot):
    """Бот, который запоминает свои ответы на кнопку меню, чтобы удалить их при следующем нажатии."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._active = {}   # chat_id -> id сообщений, отправленных в ответ на текущее нажатие
        self._screens = {}  # chat_id -> id сообщений прошлого экрана
        # Нижнее меню держится на сообщении, которое его прислало: удалишь его — меню пропадёт.
        # Поэтому такое сообщение удаляем, только когда бот уже прислал меню новым сообщением.
        self._kb = {}       # chat_id -> (id последнего сообщения с меню, было ли оно частью экрана)

    async def _dressed(self, method, args, kwargs, close=True):
        markup = kwargs.get("reply_markup")
        if close:
            markup = with_close(markup)
        icons = getattr(self, "_icons_ok", True)
        kwargs["reply_markup"] = decorate(markup, icons)
        try:
            return await method(*args, **kwargs)
        except Exception as e:
            text = str(e).lower()
            if ICON_IDS and icons and ("emoji" in text or "icon" in text or "style" in text):
                # Telegram не принимает значки у этого бота (у его владельца нет Premium) — у него дальше без них.
                self._icons_ok = False
                try:
                    who = self.username
                except Exception:
                    who = "?"
                log.warning("значки на кнопках выключены у @%s: %s", who, e)
                kwargs["reply_markup"] = decorate(markup, icons=False)
                return await method(*args, **kwargs)
            raise

    async def edit_message_text(self, *args, **kwargs):
        return await self._dressed(super().edit_message_text, args, kwargs)

    async def edit_message_reply_markup(self, *args, **kwargs):
        return await self._dressed(super().edit_message_reply_markup, args, kwargs)

    async def send_photo(self, *args, **kwargs):
        return await self._dressed(super().send_photo, args, kwargs)

    async def send_document(self, *args, **kwargs):
        return await self._dressed(super().send_document, args, kwargs, close=False)

    async def send_video(self, *args, **kwargs):
        return await self._dressed(super().send_video, args, kwargs, close=False)

    async def send_message(self, *args, **kwargs):
        msg = await self._dressed(super().send_message, args, kwargs)
        chat = msg.chat_id
        if chat in self._active:
            self._active[chat].append(msg.message_id)
        if isinstance(kwargs.get("reply_markup"), ReplyKeyboardMarkup):
            old_id, old_screen = self._kb.get(chat, (None, False))
            self._kb[chat] = (msg.message_id, chat in self._active)
            if old_id and old_screen:
                try:
                    await self.delete_message(chat, old_id)
                except Exception:
                    pass
        return msg

    async def screen_begin(self, chat_id, user_msg_id):
        keep = self._kb.get(chat_id, (None, False))[0]
        old = [m for m in self._screens.pop(chat_id, []) if m != keep] + [user_msg_id]
        try:
            await self.delete_messages(chat_id, old)
        except Exception:
            pass  # старше 48 часов или уже удалены
        self._active[chat_id] = []

    def screen_end(self, chat_id):
        self._screens[chat_id] = self._active.pop(chat_id, [])


async def screen_begin(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if update.message and isinstance(ctx.bot, ScreenBot):
        await ctx.bot.screen_begin(update.effective_chat.id, update.message.message_id)


async def screen_end(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if update.message and isinstance(ctx.bot, ScreenBot):
        ctx.bot.screen_end(update.effective_chat.id)


def leave_reviews(ctx):
    if ctx.user_data.get("await") == "reviews":
        ctx.user_data.pop("await")
        ctx.user_data.pop("review_image", None)


async def admin_menu_begin(update, ctx):
    leave_reviews(ctx)
    await screen_begin(update, ctx)


async def user_menu_begin(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    birthday_leave(ctx)
    leave_source(ctx)
    leave_ticket(ctx)
    await screen_begin(update, ctx)


class ClientBot(ScreenBot):
    """Останавливаем также исходящие рассылки и отложенные отправки в заблокированный чат."""
    async def _post(self, endpoint, data=None, **kwargs):
        chat_id = (data or {}).get("chat_id")
        if (chat_id is not None and endpoint.startswith(("send", "editMessage", "copyMessage", "forwardMessage"))
                and full_banned(load_state(), chat_id)):
            raise Forbidden("Полный бан клиента")
        return await super()._post(endpoint, data, **kwargs)


def build_user_app():
    app = Application.builder().bot(ClientBot(token=TOKEN)).build()
    app.add_handler(TypeHandler(Update, full_ban_guard), group=-2)
    # Кнопки меню и команды: выход из переписки по обращению и чистый чат (прошлый экран удаляется).
    menu = filters.Text(variants(BTN_BUY, BTN_LIST, BTN_HELP, BTN_NEWS, BTN_SUPPORT, BTN_SUPPORT_OLD, BTN_CLEAR, BTN_BALANCE, BTN_GIVEAWAY,
                                 BTN_CABINET, BTN_PRO, BTN_BIRTHDAY, BTN_HOME)) \
        | filters.Command(["start", "help", "news", "birthday", "buy", "cabinet", "configs", "balance", "pro", "source", "giveaway", "support"])
    app.add_handler(MessageHandler(menu, user_menu_begin), group=-1)
    app.add_handler(MessageHandler(menu, screen_end), group=1)
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", help_cmd))
    app.add_handler(MessageHandler(filters.Text(variants(BTN_BUY)), buy))
    app.add_handler(MessageHandler(filters.Text(variants(BTN_LIST)), list_configs))
    app.add_handler(MessageHandler(filters.Text(variants(BTN_HELP)), help_cmd))
    app.add_handler(MessageHandler(filters.Text(variants(BTN_NEWS)), news_cmd))
    app.add_handler(MessageHandler(filters.Text(variants(BTN_BALANCE)), balance_cmd))
    app.add_handler(MessageHandler(filters.Text(variants(BTN_GIVEAWAY)), giveaway_cmd))
    app.add_handler(CommandHandler("balance", balance_cmd))
    app.add_handler(CommandHandler("pro", pro_cmd))
    app.add_handler(CommandHandler("source", source_cmd))
    app.add_handler(MessageHandler(filters.Text(variants(BTN_PRO)), pro_cmd))
    app.add_handler(MessageHandler(filters.Text(variants(BTN_CABINET)), cabinet_cmd))
    app.add_handler(MessageHandler(filters.Text(variants(BTN_HOME)), home_cmd))
    app.add_handler(CommandHandler("cabinet", cabinet_cmd))
    app.add_handler(CommandHandler("buy", buy))
    app.add_handler(CommandHandler("configs", list_configs))
    app.add_handler(CommandHandler("giveaway", giveaway_cmd))
    app.add_handler(CommandHandler("birthday", birthday_cmd))
    app.add_handler(MessageHandler(filters.Text(variants(BTN_BIRTHDAY)), birthday_cmd))
    app.add_handler(CommandHandler("support", support_start))
    app.add_handler(CommandHandler("news", news_cmd))
    app.add_handler(PreCheckoutQueryHandler(on_precheckout))
    app.add_handler(MessageHandler(filters.SUCCESSFUL_PAYMENT, on_stars_paid))
    app.add_handler(MessageHandler(filters.PHOTO | filters.Document.IMAGE, on_screenshot))
    # Старые кнопки из прошлой версии бота, оставшиеся у клиентов на экране.
    app.add_handler(MessageHandler(filters.Text(variants(BTN_SUPPORT, BTN_SUPPORT_OLD)), support_start))
    app.add_handler(MessageHandler(filters.Text(variants(BTN_CLEAR)), clear_and_start))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, user_text))
    app.add_handler(CallbackQueryHandler(on_user_button))
    app.add_error_handler(on_error)
    return app


def build_admin_app():
    app = Application.builder().bot(ScreenBot(token=ADMIN_TOKEN)).build()
    menu = filters.Text(variants(ABTN_PAY, ABTN_SOURCE, ABTN_REVIEWS, ABTN_USERS, ABTN_GIVE, ABTN_GIFTS, ABTN_BIRTHDAYS, ABTN_STATS, ABTN_RESEND, ABTN_NEWS, ABTN_TICKETS,
                                 ABTN_POLL, ABTN_SERVERS, ABTN_FORECAST, ABTN_GIVEAWAY, ABTN_WARN, BTN_CLEAR)) | filters.Command(["start", "help"])
    admin_menu = filters.User(user_id=ADMINS, allow_empty=True) & menu
    app.add_handler(MessageHandler(admin_menu | filters.COMMAND, gift_reset), group=-2)
    app.add_handler(CommandHandler("birthdays", admin_birthdays))
    app.add_handler(MessageHandler(filters.Text(variants(ABTN_BIRTHDAYS)), admin_birthdays))
    app.add_handler(CommandHandler("gifts", admin_gifts))
    app.add_handler(MessageHandler(filters.Text(variants(ABTN_GIFTS)), admin_gifts))
    app.add_handler(MessageHandler(admin_menu, admin_menu_begin), group=-1)
    app.add_handler(MessageHandler(admin_menu, screen_end), group=1)
    app.add_handler(CommandHandler(["start", "help"], admin_start))
    app.add_handler(CommandHandler("users", admin_users))
    app.add_handler(CommandHandler("stats", admin_stats))
    app.add_handler(CommandHandler("ocr", admin_ocr))
    app.add_handler(CommandHandler("pending", admin_pending))
    app.add_handler(CommandHandler("sources", admin_sources))
    app.add_handler(CommandHandler("reviews", admin_reviews))
    app.add_handler(MessageHandler(filters.Text(variants(ABTN_REVIEWS)), admin_reviews))
    app.add_handler(MessageHandler(filters.PHOTO, review_image))
    app.add_handler(MessageHandler(filters.Text(variants(ABTN_SOURCE)), admin_sources))
    app.add_handler(CommandHandler("backup", admin_backup))
    app.add_handler(CommandHandler("restore", admin_restore_ask))
    app.add_handler(MessageHandler(filters.Document.ALL, admin_document))
    app.add_handler(CommandHandler("send", admin_send))
    app.add_handler(CommandHandler("broadcast", admin_broadcast))
    app.add_handler(MessageHandler(filters.Text(variants(ABTN_PAY)), admin_pending))
    app.add_handler(MessageHandler(filters.Text(variants(ABTN_USERS)), admin_users))
    app.add_handler(MessageHandler(filters.Text(variants(ABTN_GIVE)), admin_give_start))
    app.add_handler(MessageHandler(filters.Text(variants(ABTN_STATS)), admin_stats))
    app.add_handler(MessageHandler(filters.Text(variants(ABTN_RESEND)), admin_resend_ask))
    app.add_handler(MessageHandler(filters.Text(variants(ABTN_NEWS)), admin_news_ask))
    app.add_handler(MessageHandler(filters.Text(variants(ABTN_WARN)), admin_warn))
    app.add_handler(MessageHandler(filters.Text(variants(ABTN_POLL)), admin_poll))
    app.add_handler(MessageHandler(filters.Text(variants(ABTN_SERVERS)), admin_servers))
    app.add_handler(MessageHandler(filters.Text(variants(ABTN_FORECAST)), admin_forecast))
    app.add_handler(MessageHandler(filters.Text(variants(ABTN_GIVEAWAY)), admin_giveaway))
    app.add_handler(MessageHandler(filters.Text(variants(ABTN_TICKETS)), admin_tickets))
    app.add_handler(MessageHandler(filters.Text(variants(BTN_CLEAR)), admin_only(clear_and_start)))
    app.add_handler(CommandHandler("icons", admin_icons))
    app.add_handler(CommandHandler("refund", admin_only(admin_refund)))
    app.add_handler(CommandHandler("resend", admin_resend_ask))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, admin_text))
    app.add_handler(CallbackQueryHandler(on_admin_button))
    app.add_error_handler(on_error)
    return app


async def amain():
    global USER_BOT, USER_APP, ADMIN_BOT
    user_app, admin_app = build_user_app(), build_admin_app()
    USER_APP = user_app
    async with user_app, admin_app:
        USER_BOT, ADMIN_BOT = user_app.bot, admin_app.bot
        ICON_IDS.update(load_state()["settings"].get("icons", {}))
        try:
            await USER_BOT.set_my_commands([
                BotCommand("start", "Главное меню"), BotCommand("buy", "Купить конфиг"),
                BotCommand("help", "Как подключить"), BotCommand("cabinet", "Личный кабинет"),
                BotCommand("configs", "Мои конфиги"), BotCommand("balance", "Баланс и друзья"),
                BotCommand("pro", "Подписка Free / Pro"), BotCommand("giveaway", "Розыгрыш"), BotCommand("news", "Что нового"),
                BotCommand("source", "Откуда узнали о нас"),
                BotCommand("birthday", "День рождения"), BotCommand("support", "Поддержка")])
        except Exception:
            log.exception("не удалось задать команды бота")
        # Сразу применяем сроки к серверу: после простоя бота истёкшие конфиги отключатся.
        async with lock:
            write_server_conf(load_state())
        for app in (user_app, admin_app):
            await app.start()
            await app.updater.start_polling()
        try:
            # Кнопка «Меню» — список команд (приложение убрано; сбрасываем кнопку, если оставалась от него).
            await USER_BOT.set_chat_menu_button(menu_button=MenuButtonCommands())
        except Exception:
            log.exception("не удалось задать кнопку меню")
        tasks = [asyncio.create_task(expiry_loop()), asyncio.create_task(split_loop()),
                 asyncio.create_task(selected_loop()),
                 asyncio.create_task(dynamic_loop()), asyncio.create_task(monitor_loop()),
                 asyncio.create_task(tunnel_loop()), asyncio.create_task(giveaway_loop()),
                 asyncio.create_task(waiting_loop()), asyncio.create_task(backup_loop()),
                 asyncio.create_task(ckassa_loop())]

        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, stop.set)
        await stop.wait()

        for task in tasks:
            task.cancel()
        for app in (user_app, admin_app):
            await app.updater.stop()
            await app.stop()


def main():
    logging.basicConfig(format="%(asctime)s %(levelname)s %(message)s", level=logging.INFO)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    asyncio.run(amain())


if __name__ == "__main__":
    main()
