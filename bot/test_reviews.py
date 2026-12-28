"""Offline tests for Review Day. Run with python bot/test_reviews.py."""
import asyncio
import os
import tempfile
import unittest
from types import SimpleNamespace as Obj
from unittest.mock import AsyncMock, Mock, patch

with patch.dict(os.environ, BOT_TOKEN="1:test", ADMIN_BOT_TOKEN="2:test", ENDPOINT_HOST="192.0.2.1"):
    import bot


NOW = 1900000000
DAY = bot.DAY


class Reviews(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.client, self.admin = AsyncMock(), AsyncMock()
        self.client.send_media_group.return_value = [Obj(photo=[Obj(file_id=f"client{i}")]) for i in range(3)]
        self.admin.get_file.return_value.download_as_bytearray.return_value = b"jpg"
        self.sync = Mock()
        self.clock = Mock(return_value=NOW)
        mocks = patch.multiple(
            bot, STATE_DB=tmp.name + "/db", STATE_FILE=tmp.name + "/state",
            USER_BOT=self.client, ADMIN_BOT=self.admin, ADMINS={7, 8}, ACCESS="approve", MAX_PEERS=3,
            time=Obj(time=self.clock), apply_or_rollback=self.sync, send_peer=AsyncMock(),
            server_params=lambda _: {"Address": "10.0.0.1/24"}, run=Mock(side_effect=["priv", "key"]),
            referral_credit=AsyncMock())
        mocks.start()
        self.addCleanup(mocks.stop)
        delay = patch.object(bot.asyncio, "sleep", AsyncMock())
        delay.start()
        self.addCleanup(delay.stop)
        self.msg = AsyncMock()
        self.msg.media_group_id = None
        self.ctx = Obj(user_data={})
        self.update = Obj(message=self.msg, effective_user=Obj(id=7))
        state = bot.normalize_state({})
        for uid in ("7", "11", "12", "13", "14", "15", "16"):
            state["users"][uid] = dict(name=f"Person{uid}", approved=uid != "16", balance=100)
        state["users"]["15"]["blocked_until"] = NOW + 100
        for uid, days in [("11", 30), ("12", -3)]:
            state["peers"][uid] = dict(name="vpn1", user=uid, until=NOW + days * DAY, kind="device",
                                       warned=2, ip="10.0.0." + uid)
        bot.save_state(state)

    def draft(self):
        return bot.load_state()["review_drafts"]["7"]

    async def photo(self, n, uid):
        self.msg.photo = [Obj(file_id=f"admin{n}", file_unique_id=f"id{n}", file_size=20)]
        self.msg.caption = uid
        await bot.review_image(self.update, self.ctx)

    async def full(self):
        await bot.admin_reviews(self.update, self.ctx)
        for i in range(3):
            await self.photo(i, str(i+11))
        return self.draft()["token"]

    async def click(self, action, token, admin=7):
        q = AsyncMock()
        q.data = f"reviews:{action}:{token}"
        q.from_user.id = admin
        await bot.on_admin_button(Obj(callback_query=q), self.ctx)
        return q

    async def feed(self, mode, uid="14", admin=7):
        q = AsyncMock()
        q.data = f"revfeed:{mode}:{uid}"
        q.from_user.id = admin
        with patch.object(bot, "last_handshakes", return_value={}):
            await bot.on_admin_button(Obj(callback_query=q), self.ctx)
        return q

    async def test_admin_card_and_persistent_preference(self):
        def buttons(markup):
            return [b.callback_data for row in markup.inline_keyboard for b in row]
        self.assertIn("revfeed:off:14", buttons(bot.user_buttons("14")))
        before = bot.load_state()
        await self.feed("off", admin=11)
        await self.feed("off", uid="7")
        await self.feed("off", uid="99")
        await self.feed("toggle")
        self.assertEqual(bot.load_state(), before)
        q = await self.feed("off")
        self.assertIn("отключены", q.edit_message_text.await_args.args[0])
        self.assertIn("revfeed:on:14", buttons(q.edit_message_text.await_args.kwargs["reply_markup"]))
        await self.feed("off")
        self.ctx.user_data.clear()
        state = bot.load_state()
        self.assertFalse(bot.review_recipient(state, "14"))
        self.assertTrue(bot.review_client(state, "14"))
        self.assertIn("14", bot.gw_clients(state))
        self.assertTrue(bot.review_recipient(state, "11"))
        await self.feed("on", admin=8)
        self.assertEqual(bot.load_state(), before)
        self.client.send_message.assert_not_awaited()
        self.sync.assert_not_called()

    async def test_muted_author_still_receives_days_but_no_album(self):
        await self.feed("off", "11")
        await self.feed("off", "14")
        token = await self.full()
        self.assertIn("проверки: 2", self.msg.reply_text.await_args.args[0])
        await self.click("go", token)
        state = bot.load_state()
        self.assertEqual(state["peers"]["11"]["until"], NOW + 37 * DAY)
        self.assertEqual(state["review_days"][bot.fmt_day(NOW)]["total"], 2)
        self.assertEqual([c.args[0] for c in self.client.send_media_group.await_args_list], [12, 13])
        self.assertEqual(self.client.send_message.await_count, 3)
        notices = {c.args[0]: c.args[1] for c in self.client.send_message.await_args_list}
        self.assertNotIn("отзыв", notices[11])
        self.assertIn("День отзывов", notices[12])

    async def test_mute_after_preview_and_before_retry(self):
        token = await self.full()
        await self.feed("off", "14")
        album = self.client.send_media_group.return_value
        self.client.send_media_group.side_effect = [album, RuntimeError("offline"), album]
        with self.assertLogs(bot.log, level="WARNING"):
            await self.click("go", token)
        await self.feed("off", "12")
        await self.feed("on", "12")
        event = bot.load_state()["review_days"][bot.fmt_day(NOW)]
        self.assertEqual(event["pending"], [])
        self.assertEqual(event["sent"], event["total"])
        self.assertNotIn("files", event)
        await self.click("retry", token)
        self.assertEqual([c.args[0] for c in self.client.send_media_group.await_args_list], [11, 12, 13])

    async def test_check_preference_on_existing_queue(self):
        token = await self.full()
        day, _ = await bot.commit_review_day("7", token)
        state = bot.load_state()
        state["users"]["14"]["reviews_muted"] = True
        bot.save_state(state)
        result = await bot.broadcast_reviews(day)
        self.assertEqual(result["pending"], [])
        self.assertEqual([c.args[0] for c in self.client.send_media_group.await_args_list], [11, 12, 13])

    async def test_preview_then_confirm(self):
        token = await self.full()
        self.admin.send_media_group.assert_awaited_once()
        self.client.send_media_group.assert_not_awaited()
        self.sync.assert_not_called()
        preview = self.msg.reply_text.await_args
        self.assertIn("Person11", preview.args[0])
        self.assertEqual(preview.kwargs["reply_markup"].inline_keyboard[0][0].callback_data, f"reviews:go:{token}")
        await self.click("go", token)
        await self.click("go", token)
        state = bot.load_state()
        event = state["review_days"][bot.fmt_day(NOW)]
        self.assertEqual(state["peers"]["11"]["until"], NOW + 37 * DAY)
        self.assertEqual(state["peers"]["12"]["until"], NOW + 7 * DAY)
        self.assertEqual(state["peers"]["key"]["until"], NOW + 7 * DAY)
        self.assertEqual(state["peers"]["key"]["user"], "13")
        self.assertEqual(state["peers"]["12"]["warned"], 0)
        self.assertEqual(event["sent"], 4)
        self.assertNotIn("files", event)
        self.assertEqual(event["pending"], [])
        self.assertFalse(state["payments"])
        self.assertTrue(all(u["balance"] == 100 for u in state["users"].values()))
        self.sync.assert_called_once()
        bot.referral_credit.assert_not_awaited()
        bot.send_peer.assert_awaited_once()
        self.assertEqual(self.client.send_message.await_count, 3)
        deliveries = self.client.send_media_group.await_args_list
        self.assertEqual([c.args[0] for c in deliveries], [11, 12, 13, 14])
        for call in deliveries:
            media = call.args[1]
            self.assertEqual(len(media), 3)
            self.assertIn("День отзывов", media[0].caption)
            self.assertFalse(any("Person" in (m.caption or "") or "ID" in (m.caption or "") for m in media))
            self.assertFalse(any(str(m.media).startswith("admin") for m in media))
        self.assertEqual([p.media for p in deliveries[1].args[1]], ["client0", "client1", "client2"])

    async def test_input_validation_resume_and_cancel(self):
        await bot.admin_reviews(self.update, self.ctx)
        await self.photo(1, None)
        self.msg.text = "11"
        await bot.admin_text(self.update, self.ctx)
        for n, uid in [(1, "12"), (2, "11"), (3, "7"), (4, "15"), (5, "16"), (6, "99")]:
            await self.photo(n, uid)
        self.assertEqual(len(self.draft()["items"]), 1)
        await self.click("go", self.draft()["token"])
        self.ctx.user_data.clear()
        await bot.admin_reviews(self.update, self.ctx)
        self.assertIn("Person11", self.msg.reply_text.await_args.args[0])
        await self.click("cancel", self.draft()["token"])
        self.assertFalse(bot.load_state()["review_drafts"])
        self.sync.assert_not_called()
        self.client.send_media_group.assert_not_awaited()

    async def test_replace_invalidates_stale_buttons(self):
        old = await self.full()
        await self.click("drop1", old)
        await self.photo(4, "14")
        await self.click("go", old)
        self.sync.assert_not_called()
        self.assertEqual([item["uid"] for item in self.draft()["items"]], ["11", "13", "14"])

    async def test_only_draft_owner_and_eligible_clients(self):
        token = await self.full()
        await self.click("go", token, admin=99)
        await self.click("go", token, admin=8)
        state = bot.load_state()
        state["users"]["12"]["approved"] = False
        bot.save_state(state)
        await self.click("go", token)
        self.assertEqual(bot.load_state(), state)
        self.sync.assert_not_called()
        self.client.send_media_group.assert_not_awaited()

    async def test_atomic_grants(self):
        token = await self.full()
        state = bot.load_state()
        self.sync.side_effect = RuntimeError("VPN offline")
        with self.assertRaises(RuntimeError):
            await bot.commit_review_day("7", token)
        self.assertEqual(bot.load_state(), state)
        self.client.send_media_group.assert_not_awaited()

    async def test_competing_admins(self):
        token = await self.full()
        self.update.effective_user.id = 8
        await bot.admin_reviews(self.update, self.ctx)
        for i in range(3):
            await self.photo(i, str(i+11))
        other = bot.load_state()["review_drafts"]["8"]["token"]
        results = await asyncio.gather(bot.commit_review_day("7", token), bot.commit_review_day("8", other))
        self.assertEqual(sum(isinstance(x, tuple) for x in results), 1)
        self.sync.assert_called_once()
        self.assertEqual(bot.load_state()["peers"]["11"]["until"], NOW + 37 * DAY)

    async def test_retry_only_failed_client(self):
        token = await self.full()
        album = self.client.send_media_group.return_value
        self.client.send_media_group.side_effect = [album, RuntimeError("offline"), album, album, album]
        with self.assertLogs(bot.log, level="WARNING"):
            await self.click("go", token)
        self.assertEqual(bot.load_state()["review_days"][bot.fmt_day(NOW)]["pending"], ["12"])
        self.ctx.user_data.clear()
        await bot.admin_reviews(self.update, self.ctx)
        await self.click("retry", token)
        await self.click("retry", token)
        self.assertEqual([c.args[0] for c in self.client.send_media_group.await_args_list], [11,12,13,14,12])
        self.sync.assert_called_once()
        self.assertEqual(self.client.send_message.await_count, 3)


if __name__ == "__main__":
    unittest.main()
