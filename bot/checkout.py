"""Optional MOST web cabinet. Run from bot.py only when MOST_PAY_ORIGIN is set."""
import asyncio
import hashlib
import logging
import re
import secrets
import time
from decimal import Decimal
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from aiohttp import web

log = logging.getLogger("most.checkout")
API = "https://api.mulenpay.com/api/v2/payments"
DIR = Path(__file__).resolve().parent / "checkout"
COOKIE = "__Host-mostpay"
OPEN = {"creating", "pending", "review"}


class Invalid(Exception):
    pass


def https_url(url):
    u = urlsplit(url)
    return bool(u.scheme == "https" and u.hostname and not u.username and not u.password
                and not re.search(r"[\s\\]", url))


class Mulen:
    """One-off payments only. The provider handles card entry."""
    def __init__(self, env):
        self.origin = env["MOST_PAY_ORIGIN"]
        if not https_url(self.origin) or self.origin != "https://" + urlsplit(self.origin).netloc:
            raise ValueError("MOST_PAY_ORIGIN must be an HTTPS origin without a trailing slash")
        self.shop = int(env["MULEN_SHOP_ID"])
        self.secret = env["MULEN_SECRET"]
        self.token = env["MULEN_TOKEN"]
        if not self.token or not self.secret or self.shop < 1:
            raise ValueError("Incomplete MulenPay credentials")

    async def call(self, method, suffix="", **kwargs):
        async with httpx.AsyncClient(timeout=12, trust_env=False) as client:
            response = await client.request(method, API + suffix, **kwargs,
                                            headers={"Authorization": "Bearer " + self.token})
            response.raise_for_status()
            value = response.json()
            if value.get("success") is not True:
                raise ValueError("Payment API declined request")
            return value

    async def create(self, order, email):
        amount = f"{order['price']}.00"
        desc = f"MOST VPN · доступ на {order['days']} дн."
        # MulenPay v2 PaymentRequest requires this exact legacy signature.
        sign = hashlib.sha1(f"rub{amount}{self.shop}{self.secret}".encode()).hexdigest()
        body = dict(shopId=self.shop, uuid=order["id"], currency="rub", amount=amount,
                    description=desc, website_url=self.origin, client=email, sign=sign,
                    language="ru", subscribe=None,
                    items=[dict(description=desc, quantity=1, price=order["price"],
                                vat_code=0, payment_subject=4, payment_mode=1)])
        value = await self.call("POST", json=body)
        pid, url = value["id"], value["paymentUrl"]
        if type(pid) is not int or pid < 1 or not https_url(url):
            raise ValueError("Invalid payment link")
        return pid, url

    async def check(self, order):
        # Never use a browser redirect or user-provided payment status as proof.
        value = await self.call("GET", "/" + str(order["pid"]))
        p = value["payment"]
        if (p["id"] != order["pid"] or p["uuid"] != order["id"]
                or str(p["currency"]).lower() != "rub"
                or Decimal(str(p["amount"])) != order["price"]):
            return "review"
        status = p["status"]
        if type(status) is not int:
            return "review"
        return {3: "paid", 2: "failed", 4: "failed"}.get(status, "pending")


def permitted(b, state, uid):
    return b.is_approved(state, uid) and not b.blocked_until(state, uid)


def targets(b, state, uid):
    owned = b.user_peers(state, uid)
    if len(owned) < b.MAX_PEERS or b.is_admin(uid):
        yield b.NEW, "Новый конфиг", ""
    for key, peer in owned.items():
        if peer.get("until", 0) > 0:
            expiry = "Действует до " if peer["until"] > time.time() else "Истёк "
            yield key, "Продлить · " + b.title(peer), expiry + b.fmt_date(peer["until"])


def latest(state, uid):
    return next((o for o in reversed(list(state.get("web_orders", {}).values()))
                 if o["user"] == uid), None)


def public_order(o):
    text = {
        "creating": "Подождите, получаем ссылку.",
        "pending": "Если оплата уже прошла, дождитесь подтверждения. Не платите повторно.",
        "done": "Доступ до " + o.get("expiry", "") + ". Откройте «Мои конфиги» в Telegram.",
        "failed": "Счёт отменён или отклонён. Можно оформить новый заказ.",
        "review": "Нужна сверка с поддержкой. Не платите повторно.",
    }
    return dict(status=o["status"], url=o.get("url") if o["status"] == "pending" else None,
                summary=f"Заказ {o['id']} · {o['price']} ₽. " + text[o["status"]])


class Cabinet:
    def __init__(self, bot, provider):
        self.b = bot
        self.provider = provider
        self.codes = {}
        self.sessions = {}

    def prune(self):
        for mapping in (self.codes, self.sessions):
            for key, item in list(mapping.items()):
                if item["ends"] <= time.monotonic():
                    del mapping[key]

    async def code(self, update, ctx):
        if update.effective_chat.type != "private":
            return
        self.prune()
        uid = update.effective_user.id
        if not permitted(self.b, self.b.load_state(), uid):
            await update.message.reply_text("Сейчас покупка недоступна. Обратитесь в поддержку.")
            return
        self.codes = {k: v for k, v in self.codes.items() if v["uid"] != uid}
        token = secrets.token_hex(8)
        self.codes[token] = dict(uid=uid, ends=time.monotonic() + 300)
        await update.message.reply_text(
            f"Код входа в кабинет MOST на 5 минут:\n<code>{token}</code>\n"
            "Не передавайте код другим людям, даже поддержке.", parse_mode="HTML")

    def catalog(self, session, state):
        session["targets"] = {}
        products = []
        for target, name, expiry in targets(self.b, state, session["uid"]):
            key = secrets.token_hex(12)
            session["targets"][key] = target
            options = self.b.plans(state, target)
            plans = [dict(months=m, days=d, price=p, label=self.b.months_text(m),
                          saving=max(0, options[0][2] * m - p)) for m, d, p in options]
            products.append(dict(id=key, name=name, expiry=expiry, plans=plans))
        return {"products": products}

    async def create(self, session, payload):
        b, uid = self.b, session["uid"]
        target = session["targets"].get(str(payload.get("id")))
        email = str(payload.get("email", "")).strip()
        if (payload.get("consent") is not True or len(email) > 254
                or not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", email)):
            raise Invalid("Проверьте почту и согласие с условиями.")
        async with b.lock:
            state = b.load_state()
            current = latest(state, uid)
            if current and current["status"] in OPEN:
                return public_order(current)
            if not permitted(b, state, uid) or target not in {t for t, _, _ in targets(b, state, uid)}:
                raise Invalid("Конфиг недоступен. Обновите страницу.")
            quote = tuple(payload.get(k) for k in ("months", "days", "price"))
            if not all(type(v) is int and v > 0 for v in quote) or quote not in b.plans(state, target):
                raise Invalid("Тариф изменился. Обновите страницу.")
            oid = secrets.token_hex(12)
            order = dict(id=oid, user=uid, target=target, price=quote[2], days=quote[1],
                         months=quote[0], created=time.time(), status="creating")
            state.setdefault("web_orders", {})[oid] = order
            b.save_state(state)
            # Old forms cannot start a second purchase after the first one completes.
            session["targets"].clear()
        try:
            pid, url = await self.provider.create(order, email)
        except Exception:
            log.warning("Сверьте заказ MOST %s с кабинетом провайдера", oid)
            return await self.update(oid, "creating", status="review")
        return await self.update(oid, "creating", status="pending", pid=pid, url=url)

    async def update(self, oid, expected, **values):
        async with self.b.lock:
            state = self.b.load_state()
            order = state["web_orders"][oid]
            if order["status"] == expected:
                order.update(values)
                if values["status"] in {"review", "failed"}:
                    order.pop("url", None)
                self.b.save_state(state)
        if values["status"] == "review":
            log.warning("Заказ MOST %s требует сверки", oid)
            for admin in self.b.ADMINS:
                try:
                    await self.b.ADMIN_BOT.send_message(admin, f"Нужна сверка заказа MOST {oid} в MulenPay.")
                except Exception:
                    log.warning("Не удалось уведомить администратора")
        return public_order(order)

    async def reconcile(self, order):
        oid = order["id"]
        if order["status"] == "creating":
            if time.time() - order["created"] > 180:
                await self.update(oid, "creating", status="review")
            return
        if order["status"] != "pending":
            return
        result = await self.provider.check(order)
        if result == "paid":
            outcome = await self.b.grant(order["user"], order["target"], order["days"], web_order=oid)
            if outcome == "review":
                await self.update(oid, "pending", status="review")
        elif result in {"review", "failed"}:
            await self.update(oid, "pending", status=result)

    async def poll(self):
        while True:
            try:
                orders = self.b.load_state().get("web_orders", {})
                for order in orders.values():
                    if order["status"] not in {"creating", "pending"}:
                        continue
                    try:
                        await self.reconcile(order)
                    except Exception:
                        log.warning("Повторим проверку платежа %s", order["id"])
            except Exception:
                log.exception("Не удалось загрузить заказы")
            await asyncio.sleep(12)

    async def api(self, request):
        if request.headers.get("Origin") != self.provider.origin or request.content_type != "application/json":
            raise web.HTTPForbidden()
        self.prune()
        action = request.match_info["action"]
        try:
            data = await request.json()
        except ValueError:
            raise web.HTTPBadRequest()
        if not isinstance(data, dict):
            raise web.HTTPBadRequest()
        sid = request.cookies.get(COOKIE, "")
        if action == "logout":
            self.sessions.pop(sid, None)
            resp = web.json_response({})
            resp.set_cookie(COOKIE, "", max_age=0, secure=True, httponly=True, samesite="Lax")
            return resp
        if action == "login":
            code = self.codes.pop(str(data.get("code", "")).lower(), None)
            if not code:
                return web.json_response({"error": "Код неверный или устарел. Запросите /webcode."}, status=401)
            self.sessions.pop(sid, None)
            sid = secrets.token_urlsafe(32)
            self.sessions[sid] = dict(uid=code["uid"], ends=time.monotonic() + 1800, targets={})
        session = self.sessions.get(sid)
        if not session:
            if action == "status":
                return web.json_response({})
            return web.json_response({"error": "Войдите заново."}, status=401)
        state = self.b.load_state()
        if not permitted(self.b, state, session["uid"]):
            self.sessions.pop(sid, None)
            return web.json_response({"error": "Покупка недоступна."}, status=401)
        current = latest(state, session["uid"])
        if action == "create":
            try:
                result = await self.create(session, data)
            except Invalid as exc:
                return web.json_response({"error": str(exc)}, status=409)
        elif current and (current["status"] in OPEN or action == "status"):
            result = public_order(current)
        else:
            result = self.catalog(session, state)
        resp = web.json_response(result)
        if action == "login":
            resp.set_cookie(COOKIE, sid, max_age=1800, secure=True, httponly=True, samesite="Lax")
        return resp

    def application(self):
        @web.middleware
        async def security(request, handler):
            response = await handler(request)
            response.headers.update({
                "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
                "Referrer-Policy": "no-referrer",
                "Content-Security-Policy": "default-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'",
            })
            return response

        async def static(request):
            return web.FileResponse(DIR / request.match_info.get("file", "index.html"))

        app = web.Application(client_max_size=4096, middlewares=[security])
        app.router.add_get("/pay/", static)
        app.router.add_get(r"/pay/{file:app\.js|style\.css}", static)
        app.router.add_post("/pay/{action:login|logout|status|create|catalog}", self.api)
        return app

    async def run(self):
        runner = web.AppRunner(self.application(), access_log=None)
        await runner.setup()
        try:
            await web.TCPSite(runner, "127.0.0.1", 8793).start()
            await self.poll()
        finally:
            await runner.cleanup()
