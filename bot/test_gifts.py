"""Gift workflow checks. All Telegram, VPN and storage operations are isolated."""
import asyncio
import os
import tempfile
import unittest
from types import SimpleNamespace as Obj
from unittest.mock import AsyncMock, Mock, patch

with patch.dict(os.environ, BOT_TOKEN="1:test", ADMIN_BOT_TOKEN="2:test", ENDPOINT_HOST="192.0.2.1"):
    import bot

DAY = bot.DAY
NOW = 1900000000


class Gifts(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.sync = Mock()
        self.client = AsyncMock()
        self.clock = Mock(return_value=NOW)
        mocks = patch.multiple(
            bot, STATE_DB=tmp.name + "/db", STATE_FILE=tmp.name + "/state",
            USER_BOT=self.client, ADMIN_BOT=AsyncMock(), ADMINS={7, 8}, ACCESS="approve",
            MAX_PEERS=5, time=Obj(time=self.clock), apply_or_rollback=self.sync, write_server_conf=Mock(),
            server_params=lambda _: {"Address": "10.1.0.1/24"}, run=Mock(side_effect=["private", "new-key"]))
        mocks.start()
        self.addCleanup(mocks.stop)
        s = bot.normalize_state({})
        for uid in ("7", "8", "11", "12", "13", "14", "15"):
            s["users"][uid] = dict(name=f"Client {uid}", balance=1000, approved=uid != "15")
        s["users"]["11"].update(pro_until=NOW + 5 * DAY, pro_used=2, pro_notified=True)
        s["users"]["14"]["blocked_until"] = NOW + DAY
        for n, (uid, kind, left) in enumerate([("11","device",2), ("11","router",10), ("11","device",-2),
                                                ("12","device",-5), ("12","router",-1)], 2):
            s["peers"][str(n)] = dict(user=uid, name=f"vpn{n}", kind=kind, ip=f"10.1.0.{n}",
                                      until=NOW + left * DAY, warned=2)
        bot.save_state(s)
        self.original = s
        self.ctx = Obj(user_data={})
        self.update = Obj(effective_user=Obj(id=7), message=AsyncMock())

    def draft(self):
        return self.ctx.user_data["gift"]

    async def click(self, value, admin=7, raw=False):
        q = AsyncMock()
        q.from_user.id = admin
        q.data = value if raw else f"gift:{self.draft()['token']}:{value}"
        await bot.on_admin_button(Obj(callback_query=q), self.ctx)
        return q

    async def enter(self, text):
        self.update.message.text = text
        await bot.admin_text(self.update, self.ctx)

    async def send(self, uid="11", pro=7, vpn=3):
        await self.click(f"giftto:{uid}", raw=True)
        await self.enter(str(pro))
        await self.enter(str(vpn))
        await self.enter("С праздником!")
        key = self.draft()["token"]
        await self.click("send")
        return key

    async def test_bulk_preview_and_independent_claims(self):
        await bot.admin_gifts(self.update, self.ctx)
        await self.click("all")
        await self.click("14")
        await self.enter("9")
        await self.enter("С праздником! 🌟")
        self.assertIn("С праздником!", self.update.message.reply_text.await_args.args[0])
        self.assertEqual(self.draft()["audience"], ["11", "12", "13"])
        self.client.send_message.assert_not_called()
        key = self.draft()["token"]
        s = bot.load_state()
        s["users"]["19"] = dict(approved=True)
        bot.save_state(s)
        await self.click("send")
        await self.click(f"gift:{key}:send", raw=True)
        self.assertEqual(self.client.send_message.await_count, 3)
        call = self.client.send_message.await_args_list[0]
        self.assertIn("С праздником!", call.args[1])
        button = call.kwargs["reply_markup"].inline_keyboard[0][0]
        self.assertEqual(button.callback_data, "claimgift:" + key)
        self.assertEqual(bot.load_state()["peers"], s["peers"])
        self.assertFalse((await bot.claim_gift(19, key))[0])
        q = AsyncMock()
        q.from_user.id = 11
        q.data = button.callback_data
        await bot.on_user_button(Obj(callback_query=q), Obj(user_data={}))
        self.assertIn("Подарок получен", q.edit_message_text.await_args.args[0])
        self.assertFalse((await bot.claim_gift(11, key))[0])
        s = bot.load_state()
        self.assertEqual(s["users"]["11"]["pro_until"], NOW + 19 * DAY)
        self.assertEqual(s["users"]["11"]["pro_used"], 2)
        self.assertEqual(s["users"]["11"]["balance"], 1000)
        self.assertFalse(s["users"]["11"]["pro_notified"])
        self.assertEqual(s["peers"]["2"]["until"], NOW + 11 * DAY)
        self.assertEqual(s["peers"]["3"]["until"], NOW + 19 * DAY)
        self.assertEqual(s["peers"]["4"], self.original["peers"]["4"])
        self.assertEqual(s["payments"], {})
        self.assertTrue((await bot.claim_gift(12, key))[0])
        self.assertEqual(bot.load_state()["peers"]["5"]["until"], NOW + 9 * DAY)
        self.assertEqual(bot.load_state()["peers"]["6"], self.original["peers"]["6"])

    async def test_custom_wish_edit_and_stale_preview(self):
        await bot.admin_gifts(self.update, self.ctx)
        for action in ("all", "7", "3"):
            q = await self.click(action)
        buttons = q.edit_message_text.await_args.kwargs["reply_markup"].inline_keyboard
        self.assertEqual([b.text for row in buttons for b in row], ["Без пожелания", "Отмена"])
        await self.enter("С праздником!")
        old = self.draft()["token"]
        self.assertIn("Изменить пожелание", str(self.update.message.reply_text.await_args.kwargs["reply_markup"]))
        await self.click("edit")
        state = bot.load_state()
        state["users"]["99"] = dict(approved=True)
        bot.save_state(state)
        await self.enter("  ")
        self.assertEqual(self.draft()["step"], "wish")
        wish = "С Масленицей! 🥞\n\nПусть за столом соберутся все близкие!"
        await self.enter(wish)
        self.assertIn(wish, self.update.message.reply_text.await_args.args[0])
        self.assertEqual(self.draft()["audience"], ["11", "12", "13"])
        await self.click("gift:" + old + ":send", raw=True)
        self.client.send_message.assert_not_called()
        key = self.draft()["token"]
        await self.click("send")
        self.assertEqual(self.client.send_message.await_count, 3)
        for call in self.client.send_message.await_args_list:
            self.assertIn(wish, call.args[1])
            self.assertNotIn("С праздником!", call.args[1])
        self.assertIn(wish, (await bot.claim_gift(11, key))[1])

    async def test_personal_wish_not_interpreted_as_button(self):
        await self.click("giftto:11", raw=True)
        await self.click("0")
        await self.click("7")
        await self.enter("С 9 Мая!\nМира и добра вашей семье.")
        await self.click("send")
        self.client.send_message.assert_awaited_once()
        self.assertEqual(self.client.send_message.await_args.args[0], 11)
        self.assertIn("С 9 Мая!\nМира и добра вашей семье.", self.client.send_message.await_args.args[1])

    async def test_one_config_for_new_recipient_at_claim_time(self):
        key = await self.send("13", 0, 12)
        self.assertFalse((await bot.claim_gift(11, key))[0])
        self.clock.return_value += 6 * DAY
        results = await asyncio.gather(bot.claim_gift(13, key), bot.claim_gift(13, key))
        self.assertEqual(sum(r[0] for r in results), 1)
        state = bot.load_state()
        self.assertEqual(len(bot.user_peers(state, 13)), 1)
        self.assertEqual(state["peers"]["new-key"]["until"], NOW + 18 * DAY)
        self.assertFalse(bot.pro_active(state, 13))
        self.sync.assert_called_once()

    async def test_pro_only_no_additional_config_bonus(self):
        key = await self.send("13", 10, 0)
        self.assertTrue((await bot.claim_gift(13, key))[0])
        s = bot.load_state()
        self.assertEqual(s["peers"], self.original["peers"])
        self.assertTrue(bot.pro_active(s, 13))
        self.assertFalse(bot.bonus_available(s, 13))
        self.assertIn("подарочный Pro", bot.pro_screen(s, 13)[0])
        self.sync.assert_not_called()
        self.clock.return_value += 11 * DAY
        await bot.change_pro(13, f"pay:{s['users']['13']['pro_until']}")
        self.assertTrue(bot.bonus_available(bot.load_state(), 13))

    async def test_input_cancel_stale_and_admin_checks(self):
        await self.click("giftto:11", admin=11, raw=True)
        self.assertNotIn("gift", self.ctx.user_data)
        self.assertIn("giftto:11", str(bot.user_buttons("11")))
        await bot.admin_gifts(self.update, self.ctx)
        await self.click("one")
        for value in ("0", "7", "14", "15", "99999"):
            await self.enter(value)
            self.assertEqual(self.draft()["step"], "uid")
        await self.enter("12")
        for value in ("-10", "3651", "12.5"):
            await self.enter(value)
            self.assertEqual(self.draft()["step"], "pro")
        await self.click("0")
        await self.enter("0")
        self.assertEqual(self.draft()["step"], "vpn")
        await self.click("7")
        await self.enter("a"*1001)
        self.assertEqual(self.draft()["step"], "wish")
        await self.enter("С Новым годом!")
        key = self.draft()["token"]
        await self.click("cancel")
        await self.click("gift:" + key + ":send", raw=True)
        self.client.send_message.assert_not_called()
        self.assertEqual(bot.load_state(), self.original)

    async def test_ban_after_send_and_vpn_failure(self):
        key = await self.send()
        s = bot.load_state()
        s["users"]["11"]["blocked_until"] = NOW + DAY
        bot.save_state(s)
        self.assertFalse((await bot.claim_gift(11, key))[0])
        s["users"]["11"].pop("blocked_until")
        bot.save_state(s)
        self.sync.side_effect = RuntimeError("sync")
        with self.assertRaises(RuntimeError):
            await bot.claim_gift(11, key)
        self.assertEqual(bot.load_state(), s)
        self.sync.side_effect = None
        self.assertTrue((await bot.claim_gift(11, key))[0])

    async def test_db_failure_undoes_sync(self):
        key = await self.send()
        with patch.object(bot, "save_state_in_db", side_effect=OSError("disk")):
            with self.assertRaises(OSError):
                await bot.claim_gift(11, key)
        bot.write_server_conf.assert_called_once()
        self.assertEqual(bot.load_state()["peers"], self.original["peers"])
        self.assertTrue((await bot.claim_gift(11, key))[0])

    async def test_retry_only_undelivered(self):
        await bot.admin_gifts(self.update, self.ctx)
        for action in ("all", "7", "0", "skip"):
            await self.click(action)
        key = self.draft()["token"]
        self.client.send_message.side_effect = [None, RuntimeError("network"), None, None]
        with self.assertLogs(bot.log, level="WARNING"):
            await self.click("send")
        await self.click("giftretry:" + key, admin=8, raw=True)
        self.assertEqual(self.client.send_message.await_count, 3)
        await self.click("giftretry:" + key, raw=True)
        self.assertEqual(self.client.send_message.await_count, 4)
        self.assertEqual(self.client.send_message.await_args.args[0], 12)

    async def test_real_menu_and_full_ban_if_installed(self):
        app = bot.build_admin_app()
        msg = {"message_id": 1, "date": 123, "text": "🎁 Подарки", "chat": {"id": 7, "type": "private"},
               "from": {"id": 7, "first_name": "A", "is_bot": False}}
        update = bot.Update.de_json({"update_id": 1, "message": msg}, app.bot)
        handler = next(h for h in app.handlers[0] if h.check_update(update))
        self.assertIs(handler.callback, bot.admin_gifts)
        if hasattr(bot, "full_banned"):
            state = bot.load_state()
            state["users"]["11"]["full_ban"] = {"admin":"7"}
            self.assertFalse(bot.gift_client(state, "11"))



class Birthdays(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.admin, self.client = AsyncMock(), AsyncMock()
        self.clock = Mock(return_value=bot.datetime(2027, 5, 9, 9, tzinfo=bot.BIRTHDAY_TZ).timestamp())
        mocks = patch.multiple(bot, STATE_DB=tmp.name + "/db", STATE_FILE=tmp.name + "/state",
                               USER_BOT=self.client, ADMIN_BOT=self.admin, ADMINS={7, 8}, ACCESS="approve",
                               time=Obj(time=self.clock))
        mocks.start()
        self.addCleanup(mocks.stop)
        delay = patch.object(bot.asyncio, "sleep", AsyncMock())
        delay.start()
        self.addCleanup(delay.stop)
        state = bot.normalize_state({})
        for uid in ("7", "11", "12", "13", "14"):
            state["users"][uid] = dict(name="Client" + uid, approved=uid != "14")
        state["users"]["13"]["blocked_until"] = self.clock() + DAY
        bot.save_state(state)
        self.ctx = Obj(user_data={})
        self.user = Obj(message=AsyncMock(), effective_user=Obj(id=11), effective_chat=Obj(id=11))
        self.staff = Obj(message=AsyncMock(), effective_user=Obj(id=7), effective_chat=Obj(id=7))

    async def press(self, data, uid=11, admin=False):
        q = AsyncMock()
        q.from_user.id = uid
        q.message.chat_id = uid
        q.data = data
        handler = bot.on_admin_button if admin else bot.on_user_button
        await handler(Obj(callback_query=q), self.ctx)
        return q

    async def enter(self, text):
        self.user.message.text = text
        await bot.user_text(self.user, self.ctx)

    def customer(self):
        return bot.load_state()["users"]["11"]

    async def test_date_edit_invalid_input_delete_and_privacy(self):
        self.assertIn("/birthday", bot.birthday_hint(bot.load_state(), 11))
        self.user.effective_chat.id = -100
        await bot.birthday_cmd(self.user, self.ctx)
        self.assertNotIn("await", self.ctx.user_data)
        self.user.effective_chat.id = 11
        await bot.birthday_cmd(self.user, self.ctx)
        for text in ("09.05.1990", "00.10", "31.04", "30/2", "xyz"):
            await self.enter(text)
            self.assertNotIn("birthday", self.customer())
        await self.enter("9/5")
        self.assertEqual(self.customer()["birthday"], "09.05")
        self.assertNotIn("await", self.ctx.user_data)
        self.assertFalse(bot.birthday_hint(bot.load_state(), 11))
        await self.press("bday:edit")
        await self.enter("29.02")
        await self.press("bday:delete:09.05")
        self.assertEqual(self.customer()["birthday"], "29.02")
        await self.press("bday:remove:29.02")
        self.assertIn("birthday", self.customer())
        await self.press("bday:delete:29.02")
        self.assertNotIn("birthday", self.customer())
        self.assertFalse(bot.birthday_invitable(bot.load_state(), "11"))
        self.admin.send_message.assert_not_called()

    async def test_invite_requires_confirmation_skips_and_repeats(self):
        await self.press("bday:skip", 12)
        await bot.admin_birthdays(self.staff, self.ctx)
        token, audience = self.ctx.user_data["birthday_request"]
        self.assertEqual(audience, ["11"])
        await self.press("bdask:send:" + token, 11, admin=True)
        self.client.send_message.assert_not_called()
        await self.press("bdask:cancel:" + token, 7, admin=True)
        await self.press("bdask:send:" + token, 7, admin=True)
        self.client.send_message.assert_not_called()
        await bot.admin_birthdays(self.staff, self.ctx)
        token = self.ctx.user_data["birthday_request"][0]
        await self.press("bdask:send:" + token, 7, admin=True)
        await self.press("bdask:send:" + token, 7, admin=True)
        self.client.send_message.assert_awaited_once()
        self.assertEqual(self.client.send_message.await_args.args[0], 11)
        await bot.admin_birthdays(self.staff, self.ctx)
        self.assertNotIn("birthday_request", self.ctx.user_data)
        await self.press("bday:open")
        self.assertEqual(self.ctx.user_data["await"], "birthday")
        await self.enter("отмена")
        self.assertNotIn("birthday", self.customer())

    async def test_annual_notice_and_gift_target(self):
        await self.press("bday:open")
        await self.enter("09.05")
        self.clock.return_value -= 1
        await bot.birthday_reminders()
        self.admin.send_message.assert_not_called()
        self.clock.return_value += 1
        await bot.birthday_reminders()
        await bot.birthday_reminders()
        self.assertEqual(self.admin.send_message.await_count, 2)
        call = self.admin.send_message.await_args
        self.assertIn("Client11", call.args[1])
        button = call.kwargs["reply_markup"].inline_keyboard[0][0]
        await self.press(button.callback_data, 7, admin=True)
        self.assertEqual(self.ctx.user_data["gift"]["uid"], "11")
        self.client.send_message.assert_not_called()
        self.clock.return_value = bot.datetime(2028, 5, 9, 12, tzinfo=bot.BIRTHDAY_TZ).timestamp()
        await bot.birthday_reminders()
        self.assertEqual(self.admin.send_message.await_count, 4)

    async def test_leap_day_and_retry_after_failed_notice(self):
        state = bot.load_state()
        state["users"]["11"]["birthday"] = "29.02"
        state["users"]["14"]["birthday"] = "29.02"
        bot.save_state(state)
        self.clock.return_value = bot.datetime(2027, 2, 28, 12, tzinfo=bot.BIRTHDAY_TZ).timestamp()
        self.admin.send_message.side_effect = [None, RuntimeError("offline"), None, None, None]
        with self.assertLogs(bot.log, level="WARNING"):
            await bot.birthday_reminders()
        await bot.birthday_reminders()
        self.assertEqual(self.admin.send_message.await_count, 3)
        self.clock.return_value = bot.datetime(2028, 2, 28, 12, tzinfo=bot.BIRTHDAY_TZ).timestamp()
        await bot.birthday_reminders()
        self.assertEqual(self.admin.send_message.await_count, 3)
        self.clock.return_value += DAY
        await bot.birthday_reminders()
        self.assertEqual(self.admin.send_message.await_count, 5)

    async def test_menu_buttons_and_cancel_on_navigation(self):
        for app, text, uid, callback in [(bot.build_user_app(), bot.BTN_BIRTHDAY, 11, bot.birthday_cmd),
                                         (bot.build_admin_app(), bot.ABTN_BIRTHDAYS, 7, bot.admin_birthdays)]:
            msg = {"message_id": 1, "date": 123, "text": text, "chat": {"id": uid, "type": "private"},
                   "from": {"id": uid, "first_name": "A", "is_bot": False}}
            update = bot.Update.de_json({"update_id": 1, "message": msg}, app.bot)
            handler = next(h for h in app.handlers[0] if h.check_update(update))
            self.assertIs(handler.callback, callback)
        await bot.birthday_cmd(self.user, self.ctx)
        with patch.object(bot, "screen_begin", AsyncMock()):
            await bot.user_menu_begin(self.user, self.ctx)
        self.assertNotIn("await", self.ctx.user_data)


if __name__ == "__main__":
    unittest.main()
