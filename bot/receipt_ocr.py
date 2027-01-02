"""Read only the transfer amount. A screenshot does not prove a bank transfer."""
import asyncio
import hashlib
import json
import re
import sys
from pathlib import Path

ROOT = Path("/opt/most-ocr")
LIMIT = 500
MAX_BYTES = 8 * 1024 * 1024
RUNNING = asyncio.Lock()


def digest(data):
    return hashlib.sha256(data).hexdigest()


# Full-line match. Tesseract often reads the ruble glyph as Latin P.
MONEY = re.compile(
    r"(?P<sign>-?[-−–—])? *(?P<number>[0-9]{1,9}|[0-9]{1,3}(?: [0-9]{3}){1,2})"
    r"(?P<decimal>[,.][0-9]{2})? *(?:₽|[РрPp]|руб\.?|RUB)", re.I)
LABEL = re.compile(r"^(?:сумма(?: перевода| операции| платежа)?|итого)\b\s*[:–—-]?\s*", re.I)


def amount_line(text):
    text = " ".join(text.split())
    m = MONEY.fullmatch(LABEL.sub("", text, count=1))
    if not m:
        return None
    fraction = (m["decimal"] or ".00")[1:]
    return m["number"].replace(" ", "") + ("" if fraction == "00" else "." + fraction)


def inspect(candidates, expected):
    if len(candidates) != 1:
        return {"match": False, "summary": "Несколько сумм" if candidates else "Сумма не распознана"}
    amount, confidence = candidates[0]
    if not re.fullmatch(r"[0-9]{1,9}(?:\.[0-9]{2})?", amount) or not .95 <= confidence <= 1:
        return {"match": False, "summary": "Сумма распознана неуверенно"}
    matched = amount == str(expected)
    return {"match": matched, "summary": f"На скриншоте {amount} ₽ · " + ("сумма совпала" if matched else "сумма не совпала")}


def duplicate(payments, pid, approved_only=False):
    p = payments[pid]
    for other_id, other in payments.items():
        if other_id == pid or (approved_only and other.get("status") != "approved"):
            continue
        if p.get("receipt_sha") and p["receipt_sha"] == other.get("receipt_sha"):
            return other_id
    return None


def decision(state, pid, report, requisites, now, delivered):
    p = state["payments"][pid]
    uid = p["user"]
    r = state["pay_req"].get(p.get("request"), {})
    repeated = duplicate(state["payments"], pid)
    if repeated:
        return f"Повтор файла из заявки №{repeated}"
    if not delivered:
        return "Не всем администраторам доставлен скриншот"
    if not state["settings"].get("ocr_auto", True):
        return "Автозачисление отключено"
    if (r.get("status") != "used" or r.get("payment") != pid or r.get("user") != uid or r.get("amount") != p["price"]
            or r.get("requisites_sha") != digest(requisites.encode()) or not r.get("at")
            or not r["at"] <= p["created"] < r["at"] + 86400):
        return "Нет подходящего одобренного запроса реквизитов"
    total = sum(v["price"] for v in state["payments"].values() if v.get("user") == uid and v.get("via") in ("easyocr", "amount_ocr")
                and v.get("status") == "approved" and v.get("credited_at", now) > now-86400)
    if not 0 < p["price"] <= LIMIT - total:
        return f"Лимит {LIMIT} ₽ за 24 часа"
    if not report.get("match") or not p.get("receipt_sha"):
        return "Нужна сверка с банком"
    return ""


def command():
    return ["systemd-run", "--quiet", "--collect", "--pipe", "--wait", "-p", "DynamicUser=yes",
            "-p", "PrivateTmp=yes", "-p", "PrivateNetwork=yes", "-p", "ProtectSystem=strict",
            "-p", "InaccessiblePaths=-/etc/most -/var/lib/most -/opt/most -/etc/amnezia -/etc/wireguard",
            "-p", "ProtectHome=yes", "-p", "NoNewPrivileges=yes", "-p", "MemoryMax=512M",
            "-p", "RuntimeMaxSec=45", "-p", "CPUQuota=75%", "-p", "Nice=15", "-p", "LimitCORE=0",
            "--working-directory=/", "--setenv=HOME=/tmp", "--setenv=OMP_THREAD_LIMIT=1",
            str(ROOT/"amount-venv/bin/python"), "-I", str(ROOT/"worker.py")]


async def read(data):
    if not data or len(data) > MAX_BYTES:
        raise ValueError("size")
    async with RUNNING:
        proc = await asyncio.create_subprocess_exec(*command(), stdin=asyncio.subprocess.PIPE,
                                                   stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
        try:
            out, _ = await asyncio.wait_for(proc.communicate(data), timeout=55)
        finally:
            if proc.returncode is None:
                proc.kill()
                await proc.wait()
        if proc.returncode:
            raise RuntimeError("worker failed")
        return json.loads(out)


def recognize(image):
    from tesserocr import PyTessBaseAPI, PSM, RIL
    # English reads the ₽ symbol better than Russian, which can add a spurious 2.
    path = str(ROOT/"amount-models")
    candidates = []
    with PyTessBaseAPI(path=path, lang="eng", psm=PSM.SPARSE_TEXT) as api, \
         PyTessBaseAPI(path=path, lang="rus", psm=PSM.SINGLE_LINE) as labels:
        api.SetImage(image)
        api.Recognize()
        it = api.GetIterator()
        if it is None or it.Empty(RIL.SYMBOL):
            return []
        while True:
            if it.IsAtBeginningOf(RIL.TEXTLINE):
                text = (it.GetUTF8Text(RIL.TEXTLINE) or "").strip()
                amount = amount_line(text)
                # For a detailed receipt, require a transfer label before an inline price.
                if amount is None and re.search(r"[0-9] *(?:₽|[Pp]|RUB)$", text):
                    x, y, right, bottom = it.BoundingBox(RIL.TEXTLINE)
                    labels.SetImage(image.crop((max(0, x-6), max(0, y-6), min(image.width, right+6), min(image.height, bottom+6))))
                    label = " ".join(labels.GetUTF8Text().split())
                    prefix = re.fullmatch(r"[^0-9]+([0-9].*)", text)
                    if prefix and LABEL.match(label):
                        amount = amount_line(prefix[1])
                scores = []
            if (it.GetUTF8Text(RIL.SYMBOL) or "").isdigit():
                scores.append(it.Confidence(RIL.SYMBOL)/100)
            if it.IsAtFinalElement(RIL.TEXTLINE, RIL.SYMBOL) and amount is not None:
                candidates.append([amount, min(scores, default=0)])
                if len(candidates) > 1:
                    break
            if not it.Next(RIL.SYMBOL):
                break
    return candidates


def worker():
    import io
    from PIL import Image, ImageOps, ImageStat

    data = sys.stdin.buffer.read(MAX_BYTES+1)
    if len(data) > MAX_BYTES:
        raise ValueError("size")
    with Image.open(io.BytesIO(data), formats=["JPEG", "PNG", "WEBP"]) as img:
        if img.width * img.height > 12000000 or max(img.size) > 8000 or getattr(img, "is_animated", False):
            raise ValueError("dimensions")
        img.thumbnail((1600, 2200))
        image = ImageOps.exif_transpose(img).convert("L")
    if ImageStat.Stat(image).median[0] < 128:
        image = ImageOps.invert(image)
    # No names, phone numbers or full OCR text leave the isolated worker.
    print(json.dumps(recognize(image)))


if __name__ == "__main__":
    worker()
