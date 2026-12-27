"""Run with python bot/test_checkout.py. No VPN, Telegram or gateway calls."""
import os
import time
import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch, AsyncMock
from types import SimpleNamespace

from aiohttp.test_utils import TestClient, TestServer

with patch.dict(os.environ, BOT_TOKEN="1:test", ADMIN_BOT_TOKEN="2:test",
                ENDPOINT_HOST="192.0.2.1", PRICE="150", DAYS="30", ADMIN_IDS=""):
    import bot
import checkout


class CheckoutTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.until = int(time.time()) + 86400
        def issue(state, uid, until, kind):
            peer = dict(user=str(uid), kind=kind, name="vpn2", until=until)
            state["peers"]["new-key"] = peer
            return "new-key", peer
        mocks = patch.multiple(bot, STATE_DB=str(Path(tmp.name)/"state.db"),
                               STATE_FILE=str(Path(tmp.name)/"none.json"),
                               USER_BOT=AsyncMock(), ADMIN_BOT=AsyncMock(), ADMINS=set(),
                               create_peer=issue, apply_or_rollback=lambda *args: None,
                               send_peer=AsyncMock(), referral_credit=AsyncMock(), lock=asyncio.Lock())
        mocks.start()
        self.addCleanup(mocks.stop)
        bot.save_state(bot.normalize_state(dict(users={"42":{"approved":True}},
            peers={"mine":dict(user="42", name="vpn1", until=self.until, priv="never-expose"),
                   "other":dict(user="77", name="foreign", until=self.until)})))
        self.provider = checkout.Mulen(dict(MOST_PAY_ORIGIN="https://test.example",
                                             MULEN_SHOP_ID="5", MULEN_SECRET="demo", MULEN_TOKEN="demo"))
        self.provider.call = AsyncMock(return_value=dict(success=True, id=22,
                                                    paymentUrl="https://pay.example/22"))
        self.site = checkout.Cabinet(bot, self.provider)
        self.session = dict(uid=42, targets={})
        self.catalog = self.site.catalog(self.session, bot.load_state())
        self.body = dict(id=self.catalog["products"][1]["id"], price=150, months=1,
                         days=30, email="buyer@example.org", consent=True)

    async def order(self):
        await self.site.create(self.session, self.body)
        return checkout.latest(bot.load_state(), 42)

    def answer(self, order, **edits):
        data = dict(id=22, uuid=order["id"], status=3, amount="150.00", currency="RUB")
        data.update(edits)
        self.provider.call.return_value = dict(success=True, payment=data)

    async def test_code_and_scope(self):
        self.assertNotIn("foreign", str(self.catalog))
        self.assertNotIn("never-expose", str(self.catalog))
        async with TestClient(TestServer(self.site.application())) as client:
            for path in ("", "style.css", "app.js"):
                r = await client.get("/pay/"+path)
                self.assertEqual(r.status, 200)
                await r.read()
            update = SimpleNamespace(effective_chat=SimpleNamespace(type="private"),
                                     effective_user=SimpleNamespace(id=42), message=AsyncMock())
            await self.site.code(update,None)
            token = next(iter(self.site.codes))
            request = dict(json={"code":token}, headers={"Origin":self.provider.origin})
            self.assertEqual((await client.post("/pay/login",json=request["json"])).status,403)
            r = await client.post("/pay/login", **request)
            self.assertEqual(r.status, 200)
            self.assertTrue(r.cookies[checkout.COOKIE]["secure"])
            self.assertEqual((await client.post("/pay/login", **request)).status,401)

    async def test_renew_exactly_once(self):
        order = await self.order()
        self.assertEqual((await self.site.create(self.session, self.body))["status"],"pending")
        self.provider.call.assert_awaited_once()
        data = self.provider.call.await_args.kwargs["json"]
        self.assertEqual(data["amount"],"150.00")
        self.assertIsNone(data["subscribe"])
        self.assertNotIn(self.body["email"],str(bot.load_state()))
        self.answer(order)
        await asyncio.gather(self.site.reconcile(order), self.site.reconcile(order))
        state = bot.load_state()
        self.assertEqual(state["peers"]["mine"]["until"], self.until+30*bot.DAY)
        self.assertEqual(state["peers"]["other"]["until"],self.until)
        self.assertEqual(len(state["payments"]),1)
        self.assertEqual(checkout.latest(state,42)["status"],"done")

    async def test_new(self):
        self.body.update(id=self.catalog["products"][0]["id"])
        order = await self.order()
        self.answer(order)
        await self.site.reconcile(order)
        self.assertEqual(bot.load_state()["peers"]["new-key"]["user"], "42")
        bot.send_peer.assert_awaited_once()

    async def test_hold_cancel_mismatch(self):
        order = await self.order()
        for code in (0,1,5,6):
            self.answer(order,status=code)
            await self.site.reconcile(order)
        for changes in (dict(id=11), dict(amount="1"), dict(currency="usd"), dict(uuid="wrong")):
            self.answer(order,**changes)
            self.assertEqual(await self.provider.check(order),"review")
        self.answer(order,status=2)
        await self.site.reconcile(order)
        self.assertEqual(checkout.latest(bot.load_state(),42)["status"],"failed")
        self.assertFalse(bot.load_state()["payments"])

    async def test_tampering(self):
        for changes in (dict(id="other"),dict(price=1),dict(months=6),dict(consent=False)):
            with self.assertRaises(checkout.Invalid):
                await self.site.create(self.session,dict(self.body,**changes))
        self.provider.call.assert_not_called()

    async def test_changed_owner(self):
        order = await self.order()
        state = bot.load_state()
        state["peers"]["mine"]["user"] = "77"
        bot.save_state(state)
        self.answer(order)
        await self.site.reconcile(order)
        self.assertEqual(checkout.latest(bot.load_state(),42)["status"],"review")
        self.assertFalse(bot.load_state()["payments"])


if __name__ == "__main__":
    unittest.main()
