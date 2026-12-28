"""Offline Free / Pro regression tests. Run with python bot/test_pro.py."""
import asyncio
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

with patch.dict(os.environ, BOT_TOKEN="1:test", ADMIN_BOT_TOKEN="2:test", ENDPOINT_HOST="192.0.2.1"):
    import bot


NOW, DAY = 1900000000, bot.DAY


def peer(uid, days, kind="device"):
    return dict(name="vpn1", kind=kind, user=str(uid), until=NOW + days * DAY, warned=3, ip=f"10.0.0.{uid}")


class Pro(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.clock = Mock(return_value=NOW)
        self.sync = Mock()
        self.telegram = AsyncMock()
        overrides = patch.multiple(
            bot, STATE_DB=tmp.name + "/db", STATE_FILE=tmp.name + "/state", PAY_FILE=tmp.name + "/pay",
            USER_BOT=self.telegram, ADMINS=set(), ACCESS="approve", MAX_PEERS=3, TOPUP_MIN=150,
            PRICE=150, PRICE3=360, PRICE12=1170, DAYS=30, ROUTER_PRICE=500, STARS_ON=True,
            time=SimpleNamespace(time=self.clock), apply_or_rollback=self.sync, ck_on=lambda: False,
            server_params=lambda _: {"Address": "10.0.0.1/24"}, run=Mock(side_effect=["priv", "key", "priv2", "key2"]),
            send_peer=AsyncMock(), referral_credit=AsyncMock())
        overrides.start()
        self.addCleanup(overrides.stop)
        self.ctx = SimpleNamespace(user_data={})
        self.state = bot.normalize_state({"users": {"42": {"name": "Test", "balance": 2000, "approved": True}}})
        bot.save_state(self.state)

    async def click(self, data):
        q = AsyncMock()
        q.data = data
        q.from_user.id = q.message.chat_id = 42
        await bot.on_user_button(SimpleNamespace(callback_query=q), self.ctx)
        return q.edit_message_text.await_args

    async def test_pro_price_and_balance(self):
        self.assertEqual(bot.PRO_PRICE, 149)
        u = self.state["users"]["42"]
        u["balance"] = 0
        text = bot.pro_screen(self.state, 42)[0]
        self.assertIn("149 ₽ за 3 месяца", text)
        self.assertIn("−45%", text)
        self.assertIn("платы за Pro — 377 ₽", text)
        self.assertIn("останется 1 ₽", text)
        u["balance"] = 148
        bot.save_state(self.state)
        await self.click("pro:pay:0")
        self.assertEqual(bot.load_state(), self.state)
        u["balance"] = 150
        bot.save_state(self.state)
        await self.click("pro:pay:0")
        state = bot.load_state()
        self.assertEqual(bot.balance(state, 42), 1)
        self.assertEqual(state["payments"]["1"]["price"], 149)

    async def test_confirmation_double_click_and_expiry(self):
        self.state["peers"].update(phone=peer(42, 100), router=peer(42, -1, "router-awg"), other=peer(7, 120))
        bot.save_state(self.state)
        self.assertIn("Free", bot.price_summary(self.state, 42))
        screen = await self.click("pro:confirm")
        btn = screen.kwargs["reply_markup"].inline_keyboard[0][0]
        self.assertEqual(btn.callback_data, "pro:pay:0")
        self.assertEqual(bot.balance(bot.load_state(), 42), 2000)
        await asyncio.gather(self.click(btn.callback_data), self.click(btn.callback_data))
        state = bot.load_state()
        self.assertEqual(bot.balance(state, 42), 2000 - bot.PRO_PRICE)
        self.assertEqual(len(state["payments"]), 1)
        self.assertEqual(state["users"]["42"]["pro_until"], NOW + 90 * DAY)
        self.assertEqual(state["peers"]["phone"]["until"], NOW + 107 * DAY)
        self.assertEqual(state["peers"]["router"]["until"], NOW + 7 * DAY)
        self.assertEqual(state["peers"]["other"]["until"], NOW + 120 * DAY)
        self.assertEqual(bot.price_for(state, "other"), 150)
        self.assertEqual(bot.price_for(state, "router"), 275)
        self.assertEqual([p[2] for p in bot.plans(state, "phone")], [83, 198, 644])
        self.assertEqual(bot.renew_buttons(state, "phone").inline_keyboard[2][0].callback_data, "bal:12-644:phone")
        self.clock.return_value += 90 * DAY
        self.assertEqual(bot.tier(state, 42), "Free")
        self.assertEqual(bot.price_for(state, "router"), 500)
        await self.click("bal:12-644:phone")
        await self.click("pro:pay:0")
        self.assertEqual(bot.load_state(), state)
        await bot.check_expiry()
        await bot.check_expiry()
        self.assertEqual(sum("Срок Pro" in c.args[1] for c in self.telegram.send_message.await_args_list), 1)
        await self.click(f"pro:pay:{NOW + 90 * DAY}")
        self.assertEqual(bot.load_state()["peers"]["phone"]["until"], NOW + 114 * DAY)

    async def test_buy_year_and_renew(self):
        await self.click("pro:pay:0")
        screen = await self.click("per:12:new")
        self.assertIn("Pro −45%", screen.args[0])
        self.assertIn("526 ₽", screen.args[0])
        await self.click(screen.kwargs["reply_markup"].inline_keyboard[0][0].callback_data)
        state = bot.load_state()
        self.assertEqual(state["peers"]["key"]["until"], NOW + 372 * DAY)
        self.assertEqual(bot.balance(state, 42), 2000 - bot.PRO_PRICE - 644)
        self.assertIn(f"Чистая экономия: {526 - bot.PRO_PRICE} ₽", bot.pro_screen(state, 42)[0])
        await self.click("bal:3-198:key")
        state = bot.load_state()
        self.assertEqual(state["peers"]["key"]["until"], NOW + 462 * DAY)
        self.assertEqual(bot.balance(state, 42), 2000 - bot.PRO_PRICE - 644 - 198)
        self.assertEqual(state["users"]["42"]["pro_used"], 1)
        self.assertEqual(state["payments"]["3"]["pro_saved"], 162)

    async def test_old_pro_quote_uses_lower_current_price(self):
        await self.click("pro:pay:0")
        await self.click("bal:1-105:new")
        state = bot.load_state()
        self.assertEqual(state["payments"]["2"]["price"], 83)
        self.assertEqual(state["payments"]["2"]["pro_saved"], 67)
        self.assertEqual(bot.balance(state, 42), 2000 - bot.PRO_PRICE - 83)

    async def test_free_legacy_buttons_and_foreign_key(self):
        self.state["peers"].update(phone=peer(42, 31), other=peer(7, 32))
        bot.save_state(self.state)
        await self.click("bal:1:other")
        await self.click("bal:7:phone")
        self.assertEqual(bot.load_state(), self.state)
        await self.click("bal:1:phone")
        state = bot.load_state()
        self.assertEqual(state["peers"]["phone"]["until"], NOW + 61 * DAY)
        self.assertEqual(bot.balance(state, 42), 1850)
        self.assertIn("150 ₽", bot.buy_menu(state, 42)["what"][0])

    async def test_free_gift_replay_and_deletion(self):
        self.state["peers"].update(a=peer(42, 1), b=peer(42, 2))
        bot.save_state(self.state)
        await self.click("pro:pay:0")
        state = bot.load_state()
        menu = bot.buy_menu(state, 42)
        self.assertIn("83 ₽", menu["what"][0])
        button = menu["router-awg"][1].inline_keyboard[0][0].callback_data
        await self.click(button)
        await self.click(button)
        bot.send_peer.assert_awaited_once()
        state = bot.load_state()
        self.assertEqual(state["peers"]["key"]["until"], NOW + 7 * DAY)
        self.assertEqual(state["peers"]["key"]["kind"], "router-awg")
        del state["peers"]["key"]
        bot.save_state(state)
        self.assertFalse(bot.bonus_available(state, 42))
        await self.click(button)
        self.assertEqual(bot.load_state(), state)

    async def test_no_debit_when_vpn_update_fails(self):
        self.state["peers"]["a"] = peer(42, 1)
        bot.save_state(self.state)
        self.sync.side_effect = RuntimeError("offline")
        with self.assertRaises(RuntimeError):
            await bot.change_pro(42, "pay:0")
        with self.assertRaises(RuntimeError):
            await bot.buy_with_balance(42, "a", 1)
        self.assertEqual(bot.load_state(), self.state)

    async def test_fund_access_and_old_pending_purchase(self):
        u = self.state["users"]["42"]
        u["balance"] = 0
        bot.save_state(self.state)
        self.ctx.user_data["pay_then"] = ("new", 1, 150)
        await self.click("pro:pay:0")
        screen = await self.click("pro:fund")
        self.assertEqual(screen.kwargs["reply_markup"].inline_keyboard[0][0].callback_data, f"stp:{max(bot.TOPUP_MIN, bot.PRO_PRICE)}")
        self.assertNotIn("pay_then", self.ctx.user_data)
        self.assertEqual(bot.load_state(), self.state)
        u.update(balance=bot.PRO_PRICE, approved=False)
        bot.save_state(self.state)
        await self.click("pro:pay:0")
        self.assertEqual(bot.load_state(), self.state)
        u.update(approved=True, blocked_until=NOW + DAY)
        bot.save_state(self.state)
        await bot.change_pro(42, "pay:0")
        self.assertEqual(bot.load_state(), self.state)

    async def test_delayed_admin_confirmation(self):
        await self.click("pro:pay:0")
        state = bot.load_state()
        state["payments"]["2"] = dict(user="42", status="pending", target=bot.TOPUP, price=1200,
                                      then=[bot.NEW, 12, 644])
        state["next_payment"] = 3
        bot.save_state(state)
        self.clock.return_value += 91 * DAY
        query = AsyncMock()
        query.from_user.id = 7
        query.data = "ok:2"
        with patch.object(bot, "ADMINS", {7}):
            for _ in range(2):
                await bot.on_admin_button(SimpleNamespace(callback_query=query), self.ctx)
        state = bot.load_state()
        self.assertEqual(bot.balance(state, 42), 2000 - bot.PRO_PRICE + 1200)
        self.assertFalse(state["peers"])
        self.assertEqual(state["payments"]["2"]["status"], "approved")

    async def test_buy_router_with_discount(self):
        await self.click("pro:pay:0")
        await self.click("bal:1-275:new-router-awg")
        state = bot.load_state()
        self.assertEqual(state["peers"]["key"]["until"], NOW + 37 * DAY)
        self.assertEqual(bot.balance(state, 42), 2000 - bot.PRO_PRICE - 275)
        await self.click("bal:1-275:key")
        state = bot.load_state()
        self.assertEqual(state["peers"]["key"]["until"], NOW + 67 * DAY)
        self.assertEqual(bot.balance(state, 42), 2000 - bot.PRO_PRICE - 550)
        self.assertIn(f"Чистая экономия: {450 - bot.PRO_PRICE} ₽", bot.pro_screen(state, 42)[0])

    async def test_quoted_price_survives_topup(self):
        self.state["users"]["42"]["balance"] = bot.PRO_PRICE
        bot.save_state(self.state)
        await self.click("pro:pay:0")
        screen = await self.click("per:12:new")
        top = screen.kwargs["reply_markup"].inline_keyboard[0][0].callback_data
        await self.click(top)
        then = self.ctx.user_data["pay_then"]
        self.assertEqual(then, ("new", 12, 644))
        await bot.stars_invoice(self.telegram, 42, 1200, then)
        payload = self.telegram.send_invoice.await_args.kwargs["payload"]
        self.assertEqual(bot.parse_stars_payload(payload)[1], then)
        self.assertEqual(bot.parse_stars_payload("t:150:90:1:new")[1], ("new", 1))
        state = bot.load_state()
        state["ckassa"]["x"] = dict(user="42", amount=1200, status="wait", then=list(then))
        bot.save_state(state)
        self.clock.return_value += 91 * DAY
        await bot.ck_credit("x")
        await bot.ck_credit("x")
        state = bot.load_state()
        self.assertEqual(bot.balance(state, 42), 1200)
        self.assertFalse(state["peers"])
        await self.click(top)
        self.assertNotIn("pay_then", self.ctx.user_data)


if __name__ == "__main__":
    unittest.main()
