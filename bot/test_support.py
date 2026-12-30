"""Offline checks for the client support menu."""
import os
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

with patch.dict(os.environ, BOT_TOKEN="1:test", ADMIN_BOT_TOKEN="2:test", ENDPOINT_HOST="192.0.2.1"):
    import bot


class Support(unittest.IsolatedAsyncioTestCase):
    def test_menu_and_legacy_buttons(self):
        for keyboard in (bot.KEYBOARD, bot.CABINET_KEYBOARD):
            labels = [button.text for row in keyboard.keyboard for button in row]
            self.assertEqual(labels.count("🆘 Поддержка"), 1)
        app = bot.build_user_app()
        for text in ("🆘 Поддержка", "Поддержка", "🆘 Нужна помощь", "Нужна помощь"):
            msg = {"message_id": 1, "date": 123, "text": text, "chat": {"id": 42, "type": "private"},
                   "from": {"id": 42, "first_name": "Client", "is_bot": False}}
            update = bot.Update.de_json({"update_id": 1, "message": msg}, app.bot)
            for group, callback in [(-1, bot.user_menu_begin), (0, bot.support_start)]:
                handler = next(h for h in app.handlers[group] if h.check_update(update))
                self.assertIs(handler.callback, callback)

    async def test_contact_and_tickets(self):
        update = SimpleNamespace(message=AsyncMock(), effective_user=SimpleNamespace(id=42))
        ctx = SimpleNamespace(user_data={"pay_for": "old"})
        with patch.object(bot, "load_state", return_value={"users": {}}):
            await bot.support_start(update, ctx)
        reply = update.message.reply_text.await_args
        self.assertIn("@sttfvv123", reply.args[0])
        self.assertEqual(ctx.user_data, {"await": "ticket"})
        with patch.dict(bot.ICON_IDS, support="123"):
            buttons = bot.decorate(reply.kwargs["reply_markup"]).inline_keyboard
        self.assertEqual(buttons[0][0].url, "https://t.me/sttfvv123")
        self.assertIn("@sttfvv123", buttons[0][0].text)
        self.assertEqual([row[0].callback_data for row in buttons[1:]], ["rfd:", "tpc:bad", "tpc:own"])

    async def test_support_restriction(self):
        update = SimpleNamespace(message=AsyncMock(), effective_user=SimpleNamespace(id=42))
        state = {"users": {"42": {"support_ban_until": time.time() + 3600}}}
        with patch.object(bot, "load_state", return_value=state):
            await bot.support_start(update, SimpleNamespace(user_data={}))
        reply = update.message.reply_text.await_args
        self.assertNotIn("@sttfvv123", reply.args[0])
        self.assertIs(reply.kwargs["reply_markup"], bot.KEYBOARD)


if __name__ == "__main__":
    unittest.main()
