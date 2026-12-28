"""Offline screenshot reward tests with SQLite and two simulated Telegram bots."""
import asyncio
import os
import tempfile
import unittest
from types import SimpleNamespace as Obj
from unittest.mock import AsyncMock, Mock, patch

with patch.dict(os.environ, BOT_TOKEN="1:test", ADMIN_BOT_TOKEN="2:test", ENDPOINT_HOST="192.0.2.1"):
    import bot


NOW = 1900000000


class Source(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.client, self.admin = AsyncMock(), AsyncMock()
        self.client.get_file.return_value.download_as_bytearray.return_value = b"image"
        self.sync = Mock()
        mocks = patch.multiple(
            bot, STATE_DB=tmp.name + "/db", STATE_FILE=tmp.name + "/state",
            USER_BOT=self.client, ADMIN_BOT=self.admin, ADMINS={7, 8}, ACCESS="open", MAX_PEERS=3,
            time=Obj(time=lambda: NOW), apply_or_rollback=self.sync, send_peer=AsyncMock(),
            server_params=lambda _: {"Address": "10.0.0.1/24"}, run=Mock(side_effect=["priv", "key"]),
            referral_credit=AsyncMock())
        mocks.start()
        self.addCleanup(mocks.stop)
        self.user = Obj(id=42, full_name="Тест", username="test")
        self.ctx = Obj(user_data={}, args=[], bot=self.client)
        self.msg = AsyncMock()
        self.msg.text = "Нашёл через DeepSeek"
        self.msg.media_group_id = None
        self.msg.photo = [Obj(file_id="file-1", file_size=20)]
        self.update = Obj(message=self.msg, effective_user=self.user)

    def entry(self):
        return bot.source_record(bot.load_state(), self.user.id)

    async def click(self, data, admin=None):
        q = AsyncMock()
        q.data = data
        q.from_user = Obj(id=admin) if admin else self.user
        q.message.photo = [1]
        q.message.caption = "Заявка"
        handler = bot.on_admin_button if admin else bot.on_user_button
        await handler(Obj(callback_query=q), self.ctx)
        return q

    async def submit(self):
        await bot.on_screenshot(self.update, self.ctx)
        confirm = self.msg.reply_text.await_args.kwargs["reply_markup"].inline_keyboard[0][0].callback_data
        self.assertTrue(confirm.startswith("src:send:"))
        await self.click(confirm)
        return self.entry()["token"]

    async def pending(self):
        await bot.start(self.update, self.ctx)
        await bot.user_text(self.update, self.ctx)
        return await self.submit()

    async def test_confirmation_and_concurrent_admins(self):
        await bot.start(self.update, self.ctx)
        self.assertEqual(self.ctx.user_data["await"], "source:text")
        await bot.user_text(self.update, self.ctx)
        self.assertEqual(self.entry()["text"], self.msg.text)
        await bot.on_screenshot(self.update, self.ctx)
        self.admin.send_photo.assert_not_awaited()
        self.assertNotIn("photo", self.entry())
        await self.click("src:skip")
        await bot.source_cmd(self.update, self.ctx)
        token = await self.submit()
        self.assertEqual(self.admin.send_photo.await_count, 2)
        card = self.admin.send_photo.await_args.kwargs
        self.assertIn(self.msg.text, card["caption"])
        button = card["reply_markup"].inline_keyboard[0][0].callback_data
        self.assertEqual(button, f"origin:yes:42:{token}")
        await self.click(button, 99)
        self.assertEqual(self.entry()["status"], "pending")
        await asyncio.gather(self.click(button, 7), self.click(button, 8))
        state = bot.load_state()
        self.assertEqual(self.entry()["status"], "approved")
        self.assertNotIn("photo", self.entry())
        self.assertEqual(state["peers"]["key"]["until"], NOW + 14 * bot.DAY)
        self.assertEqual(len(state["peers"]), 1)
        self.assertFalse(state["payments"])
        bot.send_peer.assert_awaited_once()
        bot.referral_credit.assert_not_awaited()
        self.sync.assert_called_once()
        await self.click("src:write")
        self.assertNotIn("await", self.ctx.user_data)

    async def test_trial_and_active_peer(self):
        token = await self.pending()
        state = bot.load_state()
        state["peers"]["p"] = dict(name="vpn1", user="42", kind="device", trial=True,
                                    warned=2, until=NOW + 3 * bot.DAY)
        bot.save_state(state)
        await self.click(f"origin:yes:42:{token}", 7)
        p = bot.load_state()["peers"]["p"]
        self.assertEqual(p["until"], NOW + 17 * bot.DAY)
        self.assertEqual(p["warned"], 0)
        self.assertFalse(p.get("paid"))
        bot.send_peer.assert_not_awaited()

    async def test_retry_rejection_and_old_button(self):
        old = await self.pending()
        await self.click(f"origin:retry:42:{old}", 7)
        self.assertEqual(self.entry()["status"], "retry")
        self.assertNotIn("photo", self.entry())
        await bot.source_cmd(self.update, self.ctx)
        token = await self.submit()
        await self.click(f"origin:yes:42:{old}", 8)
        self.assertEqual(self.entry()["status"], "pending")
        await self.click(f"origin:no:42:{token}", 7)
        await self.click(f"origin:yes:42:{token}", 8)
        self.assertEqual(self.entry()["status"], "rejected")
        self.assertNotIn("photo", self.entry())
        self.assertFalse(bot.load_state()["peers"])

    async def test_existing_users_skip_and_payment_isolation(self):
        bot.save_state(bot.normalize_state({"users": {"42": {"name": "Old"}}}))
        await bot.start(self.update, self.ctx)
        await bot.source_cmd(self.update, self.ctx)
        self.assertFalse(self.entry())
        self.assertNotIn("await", self.ctx.user_data)
        self.client.send_message.assert_not_awaited()
        self.user.id = 43
        await bot.start(self.update, self.ctx)
        await self.click("src:skip")
        await bot.start(self.update, self.ctx)
        self.client.send_message.assert_awaited_once()
        self.assertNotIn("await", self.ctx.user_data)
        await bot.source_cmd(self.update, self.ctx)
        await bot.user_text(self.update, self.ctx)
        self.ctx.user_data["pay_for"] = bot.TOPUP
        self.msg.document = Obj(file_id="file-2", file_size=10, mime_type="image/png")
        self.msg.photo = []
        await self.submit()
        self.assertEqual(self.ctx.user_data["pay_for"], bot.TOPUP)
        self.assertFalse(bot.load_state()["payments"])
        await bot.source_cmd(self.update, self.ctx)
        self.assertNotIn("await", self.ctx.user_data)

    async def test_access_approval_and_referral(self):
        with patch.object(bot, "ACCESS", "approve"):
            bot.save_state(bot.normalize_state({"users": {"50": {"name": "Друг", "approved": True}}}))
            self.ctx.args = ["ref_50"]
            await bot.start(self.update, self.ctx)
            self.assertEqual(self.entry()["status"], "new")
            self.assertEqual(bot.load_state()["users"]["42"]["ref"], "50")
            await self.click("acc:yes:42", 7)
            self.assertEqual(self.entry()["status"], "invited")
            await self.click("src:write")
            self.assertEqual(self.ctx.user_data["await"], "source:text")
            await bot.user_text(self.update, self.ctx)
            self.assertEqual(self.entry()["text"], self.msg.text)
            await bot.user_menu_begin(self.update, self.ctx)
            self.assertNotIn("await", self.ctx.user_data)

    async def test_block_and_vpn_failure_preserve_pending(self):
        token = await self.pending()
        state = bot.load_state()
        state["users"]["42"]["blocked_until"] = NOW + 3600
        bot.save_state(state)
        await self.click(f"origin:yes:42:{token}", 7)
        self.assertEqual(bot.load_state(), state)
        state["users"]["42"].pop("blocked_until")
        bot.save_state(state)
        self.sync.side_effect = RuntimeError("VPN unavailable")
        with self.assertRaises(RuntimeError):
            await bot.decide_source(7, "yes", "42", token)
        self.assertEqual(bot.load_state(), state)

    async def test_pending_recoverable_from_admin_menu(self):
        token = await self.pending()
        self.admin.reset_mock()
        admin_update = Obj(effective_user=Obj(id=7), message=AsyncMock())
        await bot.admin_sources(admin_update, Obj(user_data={}))
        self.admin.send_photo.assert_awaited_once()
        self.assertIn(token, self.admin.send_photo.await_args.kwargs["reply_markup"].inline_keyboard[0][0].callback_data)
        self.assertIn(self.msg.text, bot.user_card(bot.load_state(), "42", hs={}))

    async def test_expired_peer_gets_full_period(self):
        token = await self.pending()
        state = bot.load_state()
        state["peers"]["p"] = dict(name="vpn1", user="42", kind="device", warned=3, until=NOW - 3 * bot.DAY)
        bot.save_state(state)
        await self.click(f"origin:yes:42:{token}", 7)
        self.assertEqual(bot.load_state()["peers"]["p"]["until"], NOW + 14 * bot.DAY)

    async def test_receipt_after_leaving_source(self):
        await bot.start(self.update, self.ctx)
        await bot.user_text(self.update, self.ctx)
        await bot.user_menu_begin(self.update, self.ctx)
        self.ctx.user_data.update(pay_for=bot.TOPUP, pay_amount=150)
        file = AsyncMock()
        file.download_as_bytearray.return_value = b"receipt"
        self.msg.photo = [Obj(get_file=AsyncMock(return_value=file))]
        with patch.object(bot, "submit_payment", AsyncMock()) as payment:
            await bot.on_screenshot(self.update, self.ctx)
            payment.assert_awaited_once()
            self.assertEqual(payment.await_args.args[2], b"receipt")
        self.admin.send_photo.assert_not_awaited()

    async def test_reject_album_and_oversize(self):
        await bot.start(self.update, self.ctx)
        await bot.user_text(self.update, self.ctx)
        self.msg.media_group_id = "album"
        await bot.on_screenshot(self.update, self.ctx)
        self.msg.media_group_id = None
        self.msg.photo[0].file_size = 9000000
        await bot.on_screenshot(self.update, self.ctx)
        self.assertNotIn("source_photo", self.ctx.user_data)
        self.assertEqual(self.entry()["status"], "answered")
        self.admin.send_photo.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
