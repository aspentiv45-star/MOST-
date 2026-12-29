"""Offline checks for the full ban in both Telegram bots."""
import os
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace as Obj
from unittest.mock import AsyncMock, Mock, patch

with patch.dict(os.environ, BOT_TOKEN="1:test", ADMIN_BOT_TOKEN="2:test", ENDPOINT_HOST="192.0.2.1"):
    import bot


class FullBan(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.device = Path(tmp.name, "device.conf")
        self.router = Path(tmp.name, "router.conf")
        self.sync = Mock(return_value="")
        mocks = patch.multiple(
            bot, STATE_DB=tmp.name + "/db", STATE_FILE=tmp.name + "/state",
            USER_APP=Mock(), USER_BOT=AsyncMock(), ADMIN_BOT=AsyncMock(), ADMINS={7, 8}, ACCESS="open",
            last_handshakes=lambda: {}, CONF=str(self.device), ROUTER_CONF=str(self.router),
            IFACE="devices", ROUTER_IFACE="routers", plain_routers=lambda: True, run=self.sync,
            interface_section=lambda _: ["[Interface]"], server_params=lambda _: {"Address": "10.1.0.1/24"})
        mocks.start()
        self.addCleanup(mocks.stop)
        s = bot.normalize_state({})
        for uid in ("7", "8", "42", "43"):
            s["users"][uid] = dict(name="Client" + uid, balance=1000)
        for i, (uid, kind) in enumerate([("42","device"), ("42","router"), ("43","device")], 2):
            s["peers"]["key"+str(i)] = dict(user=uid, kind=kind, ip=f"10.1.0.{i}", name=f"vpn{i}",
                                             until=int(time.time()) + 10 * bot.DAY, warned=0)
        bot.save_state(s)
        self.original = bot.load_state()

    async def click(self, data, admin=7):
        q = AsyncMock()
        q.from_user.id = admin
        q.data = data
        await bot.on_admin_button(Obj(callback_query=q), Obj(user_data={}))
        return q

    async def test_confirmation_disconnect_and_restore(self):
        self.assertIn("fban:ask:42:0", str(bot.user_buttons("42")))
        ask = await self.click("fban:ask:42:0")
        self.sync.assert_not_called()
        keyboard = ask.edit_message_text.await_args.kwargs["reply_markup"].inline_keyboard
        self.assertEqual(keyboard[1][0].callback_data, "uc:42")
        await self.click(keyboard[0][0].callback_data)
        state = bot.load_state()
        self.assertTrue(bot.full_banned(state, 42))
        self.assertFalse(bot.is_approved(state, 42))
        self.assertNotIn("42", bot.gw_clients(state))
        self.assertIn("43", bot.gw_clients(state))
        self.assertEqual(state["peers"], self.original["peers"])
        self.assertNotIn("key2", self.device.read_text())
        self.assertNotIn("key3", self.router.read_text())
        self.assertIn("key4", self.device.read_text())
        self.assertEqual(self.sync.call_count, 4)
        bot.USER_APP.drop_user_data.assert_called_once_with(42)
        self.assertIn("fban:lift:42:1", str(bot.user_buttons("42")))
        self.assertFalse((await bot.buy_with_balance(42, "key2", 1))[0])
        await self.click("unblk:42")
        await self.click("fban:lift:42:1")
        self.assertTrue(bot.full_banned(bot.load_state(), 42))
        await self.click("fban:unban:42:1", admin=8)
        await self.click("fban:ban:42:0")  # old confirmation
        state = bot.load_state()
        self.assertFalse(bot.full_banned(state, 42))
        self.assertEqual(state["users"]["42"]["balance"], 1000)
        self.assertEqual(state["peers"], self.original["peers"])
        self.assertIn("key2", self.device.read_text())
        self.assertIn("key3", self.router.read_text())

    async def test_separate_restrictions(self):
        until = int(time.time()) + bot.DAY
        self.original["users"]["42"].update(blocked_until=until, support_ban_until=until)
        bot.save_state(self.original)
        await self.click("fban:ban:42:0")
        await self.click("fban:unban:42:1")
        state = bot.load_state()
        self.assertEqual(bot.blocked_until(state, 42), until)
        self.assertEqual(state["users"]["42"]["support_ban_until"], until)
        self.assertNotIn("key2", self.device.read_text())

    async def test_staff_unknown_and_unauthorized(self):
        await self.click("fban:ban:42:0", admin=43)
        for uid in ("7", "8", "no", "99", "042"):
            await self.click(f"fban:ban:{uid}:0")
        self.sync.assert_not_called()
        self.assertEqual(bot.load_state(), self.original)

    async def test_sync_failure_rolls_back(self):
        self.sync.side_effect = ["", "", "", RuntimeError("sync"), "", "", "", ""]
        with self.assertLogs(bot.log, level="ERROR"):
            q = await self.click("fban:ban:42:0")
        self.assertIn("Ошибка", q.answer.await_args.args[0])
        self.assertEqual(bot.load_state(), self.original)
        self.assertIn("key2", self.device.read_text())
        self.assertIn("key3", self.router.read_text())

    async def test_db_failure_restores_config(self):
        with patch.object(bot, "save_state_in_db", side_effect=OSError("disk")), self.assertLogs(bot.log, level="ERROR"):
            await self.click("fban:ban:42:0")
        self.assertEqual(bot.load_state(), self.original)
        self.assertIn("key2", self.device.read_text())
        self.assertIn("key3", self.router.read_text())

    async def test_dispatch_and_outgoing_messages(self):
        await self.click("fban:ban:42:0")
        app = bot.build_user_app()
        user = {"id": 42, "first_name": "Client", "is_bot": False}
        msg = {"message_id": 1, "date": 123, "from": user, "chat": {"id": 42, "type": "private"}}
        updates = [
            {"message": dict(msg, text="/start", entities=[{"type":"bot_command","offset":0,"length":6}])},
            {"message": dict(msg, text="support")},
            {"message": dict(msg, photo=[dict(file_id="1", file_unique_id="u", width=1, height=1)])},
            {"callback_query": {"from": user, "id": "q", "chat_instance":"c", "data":"dl:file:key2"}},
            {"pre_checkout_query": {"from": user, "id": "p", "currency":"XTR", "total_amount":90,
                                    "invoice_payload":"t:150:90:1:new"}}]
        spy = AsyncMock()
        app.add_handler(bot.TypeHandler(bot.Update, spy), group=-1)
        app.user_data[42]["pending"] = 1
        with patch.object(app, "_initialized", True), patch.object(bot.ExtBot, "_post", AsyncMock(return_value=True)) as post, \
                patch.object(app, "process_error", AsyncMock()) as errors:
            for i, data in enumerate(updates):
                await app.process_update(bot.Update.de_json(dict(data, update_id=i), app.bot))
            errors.assert_not_awaited()
            spy.assert_not_awaited()
            self.assertFalse(app.user_data[42])
            self.assertEqual([c.args[0] for c in post.await_args_list], ["answerCallbackQuery", "answerPreCheckoutQuery"])
            self.assertFalse(post.await_args.args[1]["ok"])
            with self.assertRaises(bot.Forbidden):
                await app.bot.send_message(42, "test")
            with self.assertRaises(bot.Forbidden):
                await app.bot._post("sendMediaGroup", {"chat_id":"42"})
            self.assertEqual(post.await_count, 2)
            await app.bot._post("sendMessage", {"chat_id":43})
            self.assertEqual(post.await_count, 3)

    async def test_payment_already_settled_is_credited_once_without_purchase(self):
        await self.click("fban:ban:42:0")
        pay = Obj(invoice_payload="t:150:90:1:new", telegram_payment_charge_id="xyz", total_amount=90)
        msg = Obj(successful_payment=pay, reply_text=AsyncMock())
        update = Obj(effective_user=Obj(id=42, full_name="Client"), message=msg)
        await bot.full_ban_guard(update, Obj(user_data={}))
        with patch.object(bot, "buy_with_balance", AsyncMock()) as buy:
            for _ in range(2):
                await bot.on_stars_paid(update, None)
            buy.assert_not_awaited()
        msg.reply_text.assert_not_awaited()
        self.assertEqual(bot.load_state()["users"]["42"]["balance"], 1150)


if __name__ == "__main__":
    unittest.main()
