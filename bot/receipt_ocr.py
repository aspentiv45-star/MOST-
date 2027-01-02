"""Local EasyOCR worker and strict checks for Russian SBP transfer screenshots.

Only the isolated worker imports torch. OCR text is untrusted and is never executed,
logged, or used to set a price, destination, or user ID. No bank verification.
"""
import asyncio
import hashlib
import json
import re
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path("/opt/most-ocr")
LIMIT = 500
MAX_BYTES = 8 * 1024 * 1024
MSK = ZoneInfo("Europe/Moscow")
RUNNING = asyncio.Lock()


def digest(data):
    return hashlib.sha256(data).hexdigest()


PHONE = re.compile(r"(?<!\d)(?:\+7|7|8)(?:[ ()–-]*[0-9]){10}(?!\d)")


def phones(text):
    return {re.sub(r"\D", "", m.group())[-10:] for m in PHONE.finditer(text)}


def field(rows, label, pattern, normalize=None):
    """Return one unambiguous labelled field or None. Allow a value on the next line."""
    found = []
    for i, (line, confidence) in enumerate(rows):
        m = re.fullmatch(r"(?:" + label + r")(?:\s*[:№#-]\s*|\s+|$)(.*)", line)
        if not m:
            continue
        value = m[1].strip()
        if not value and i+1 < len(rows):
            value, score = rows[i+1]
            confidence = min(confidence, score)
        if confidence < .70 or not re.fullmatch(pattern, value):
            return None
        found.append(normalize(value) if normalize else value)
    return found[0] if len(set(found)) == 1 else None


def inspect(rows, expected, requisites, issued, submitted):
    rows = [(" ".join(line.lower().replace("ё", "е").split()), float(score)) for line, score in rows if line.strip()]
    text = "\n".join(line for line, _ in rows)
    checks = []

    def check(ok, label):
        checks.append((bool(ok), label))

    def rubles(amount):
        number = re.split(r"₽|руб|rub", amount)[0].replace(" ", "").replace(",", ".")
        return number.removesuffix(".00")

    value = field(rows, r"сумма(?: перевода| операции| платежа)?|итого",
                   r"(?:[0-9]+|[0-9]{1,3}(?: [0-9]{3})+)(?:[.,][0-9]{2})? *(?:₽|руб\.?|rub)", rubles)
    check(value == str(expected), f"Сумма {value[:18]} ₽" if value else "Сумма неясна")
    phone = field(rows, r"(?:номер )?телефон(?:а)? получателя|получатель|номер получателя|по номеру телефона",
                  PHONE.pattern)
    known = phones(requisites)
    check(phone and len(known) == 1 and phones(phone) == known, "Телефон получателя")
    positive = field(rows, r"статус(?: перевода| операции| платежа)?", r"(?:успешен|успешно|(?:успешно )?(?:выполнен[ао]?|исполнен[ао]?|завершен[ао]?|проведен[ао]?))")
    header = any(score >= .70 and re.fullmatch(r"(?:операция|перевод|платеж) (?:успешно )?(?:выполнен[ао]?|исполнен[ао]?|завершен[ао]?)", line)
                 for line, score in rows)
    suspect = re.search(r"отклон|отмен|возврат|возвращ|ошиб|неуспеш|не (?:выполн|провед|исполн)|в обработке|ожида|запланир|черновик|отказ|демо|образец|тестов|вымышлен|тест распознавания|подделк|аннулир|не заверш|отложен|неудач|не достав|отклонен|не переведен", text)
    check((positive or (header and "статус" not in text)) and not suspect, "Успешный статус")

    months = "января февраля марта апреля мая июня июля августа сентября октября ноября декабря".split()
    stamps = []
    for i, (line, score) in enumerate(rows):
        for num, name in enumerate(months, 1):
            line = line.replace(" " + name + " ", f".{num:02d}.")
        date = re.search(r"(?<![0-9])([0-9]{1,2})[./-]([0-9]{2})[./-]([0-9]{4})(?![0-9])", line)
        if not date:
            continue
        rest = line[date.end():]
        if not rest.strip(" ,") and i+1 < len(rows):
            rest, other = rows[i+1]
            score = min(score, other)
        clock = re.fullmatch(r"[ ,]*(?:г\.? *)?(?:в )?([0-9]{1,2})[:.]([0-9]{2})(?::([0-9]{2}))?(?: ?\(?мск\)?)?", rest)
        if score < .70 or not clock:
            stamps.append(None)
            continue
        try:
            stamps.append(datetime(int(date[3]), int(date[2]), int(date[1]), int(clock[1]), int(clock[2]),
                                   int(clock[3] or 0), tzinfo=MSK).timestamp())
        except ValueError:
            stamps.append(None)
    stamp = stamps[0] if len(stamps) == 1 else None
    check(issued and stamp and issued <= submitted < issued+86400 and int(issued//60)*60 <= stamp <= submitted,
          "Время перевода (МСК)")
    operation = field(rows, r"(?:номер|идентификатор|id|№) (?:операции|перевода|транзакции|платежа)(?: в сбп| сбп)?|id сбп",
                      r"[a-z0-9-]{10,64}")
    operation = (operation or "").replace("-", "")
    if len(operation) < 10 or not re.search("[0-9]", operation):
        operation = ""
    check(operation, "Номер операции")
    return {"match": all(ok for ok, _ in checks),
            "summary": "\n".join(("✓ " if ok else "⚠️ ") + label for ok, label in checks),
            "operation": digest(operation.encode()) if operation else ""}


def duplicate(payments, pid, approved_only=False):
    p = payments[pid]
    for other_id, other in payments.items():
        if other_id == pid or (approved_only and other.get("status") != "approved"):
            continue
        if any(p.get(field) and p[field] == other.get(field) for field in ("receipt_sha", "operation")):
            return other_id
    return None


def decision(state, pid, report, requisites, now, delivered):
    p = state["payments"][pid]
    uid = p["user"]
    r = state["pay_req"].get(p.get("request"), {})
    if report.get("operation"):
        p["operation"] = report["operation"]
    repeated = duplicate(state["payments"], pid)
    if repeated:
        return f"Повтор чека или операции из заявки №{repeated}"
    if not delivered:
        return "Не всем администраторам доставлен скриншот"
    if not state["settings"].get("ocr_auto", True):
        return "Автозачисление отключено"
    if (r.get("status") != "used" or r.get("payment") != pid or r.get("user") != uid or r.get("amount") != p["price"]
            or r.get("requisites_sha") != digest(requisites.encode()) or not r.get("at")
            or not r["at"] <= p["created"] < r["at"] + 86400):
        return "Нет подходящего одобренного запроса реквизитов"
    if not report.get("match") or not report.get("operation") or not p.get("receipt_sha"):
        return "Нужна сверка с банком"
    total = sum(v["price"] for v in state["payments"].values() if v.get("user") == uid and v.get("via") == "easyocr"
                and v.get("status") == "approved" and v.get("credited_at", now) > now-86400)
    if not 0 < p["price"] <= LIMIT - total:
        return f"Лимит {LIMIT} ₽ за 24 часа"
    return ""


def command():
    return ["systemd-run", "--quiet", "--collect", "--pipe", "--wait", "-p", "DynamicUser=yes",
            "-p", "PrivateTmp=yes", "-p", "PrivateNetwork=yes", "-p", "ProtectSystem=strict",
            "-p", "InaccessiblePaths=-/etc/most -/var/lib/most -/opt/most -/etc/amnezia -/etc/wireguard",
            "-p", "ProtectHome=yes", "-p", "NoNewPrivileges=yes", "-p", "MemoryMax=1400M",
            "-p", "RuntimeMaxSec=100", "-p", "CPUQuota=75%", "-p", "Nice=15", "-p", "LimitCORE=0",
            "--setenv=HOME=/tmp", "--setenv=OMP_NUM_THREADS=1", "--setenv=OPENBLAS_NUM_THREADS=1",
            str(ROOT/"venv/bin/python"), "-I", str(ROOT/"worker.py")]


async def read(data):
    if not data or len(data) > MAX_BYTES:
        raise ValueError("size")
    async with RUNNING:
        proc = await asyncio.create_subprocess_exec(*command(), stdin=asyncio.subprocess.PIPE,
                                                   stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
        try:
            out, _ = await asyncio.wait_for(proc.communicate(data), timeout=115)
        finally:
            if proc.returncode is None:
                proc.kill()
                await proc.wait()
        if proc.returncode:
            raise RuntimeError("worker failed")
        return json.loads(out)


def worker():
    # CPU-only model files are verified at install time. No downloads during inference.
    import io
    import tempfile
    import torch
    import easyocr
    import numpy as np
    from PIL import Image, ImageOps

    torch.set_num_threads(1)
    data = sys.stdin.buffer.read(MAX_BYTES+1)
    if len(data) > MAX_BYTES:
        raise ValueError("size")
    with Image.open(io.BytesIO(data), formats=["JPEG", "PNG", "WEBP"]) as img:
        if img.width * img.height > 12000000 or max(img.size) > 8000 or getattr(img, "is_animated", False):
            raise ValueError("dimensions")
        img.thumbnail((1600, 2200))
        image = np.array(ImageOps.exif_transpose(img).convert("L"))
    with tempfile.TemporaryDirectory() as tmp:
        reader = easyocr.Reader(["ru", "en"], gpu=False, model_storage_directory=str(ROOT/"models"),
                                user_network_directory=tmp, download_enabled=False, verbose=False)
        results = reader.readtext(image, detail=1, canvas_size=896, workers=0, batch_size=1)
    boxes = []
    for box, text, score in results:
        xs, ys = zip(*box)
        boxes.append(((min(ys)+max(ys))/2, min(xs), max(ys)-min(ys), text, float(score)))
    rows = []
    for y, x, height, text, score in sorted(boxes):
        if not rows or abs(y-rows[-1][0]) > min(height, rows[-1][1])*.45:
            rows.append((y, height, []))
        rows[-1][2].append((x, text, score))
    print(json.dumps([[" ".join(t for _, t, _ in sorted(items)), min(s for _, _, s in items)] for _, _, items in rows]))


if __name__ == "__main__":
    worker()
