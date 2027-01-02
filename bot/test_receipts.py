"""Offline payment tests. No real transfers or Telegram requests."""
import asyncio
import os
import tempfile
import unittest
from types import SimpleNamespace as Obj
from unittest.mock import AsyncMock, Mock, patch

import receipt_ocr as ocr
with patch.dict(os.environ, BOT_TOKEN="1:test", ADMIN_BOT_TOKEN="2:test", ENDPOINT_HOST="192.0.2.1"):
    import bot

NOW = ocr.datetime(2027, 1, 2, 12, 45, 50, tzinfo=ocr.MSK).timestamp()
PAY = "СБП +7 (123) 456-78-91"


def example(amount=300, operation="123456789012345"):
    return [(line, .98) for line in (f"Сумма перевода: {amount},00 ₽", "Телефон получателя: +7 123 456-78-91",
                                     "Статус: Исполнен", "Дата: 02.01.2027 12:45", f"Номер операции: {operation}")]


class Check(unittest.TestCase):
    def test_strict_checks(self):
        def match(rows, pay=PAY):
            return ocr.inspect(rows, 300, pay, NOW-100, NOW)["match"]
        self.assertTrue(match(example()))
        dated = example()
        dated[3] = ("2 января 2027 г. 12:45:00 (МСК)", .97)
        self.assertTrue(match(dated + [("Итого 300 ₽", .90)]))
        self.assertFalse(match(example(), "болванка"))
        self.assertFalse(match(example(), PAY + " 8 123 456 78 90"))
        for pos, bad in [(0, "Сумма: 300,01 ₽"), (0, "Сумма: 300 USD"), (1, "Телефон получателя: ***7891"),
                         (2, "Статус: Не исполнен"), (3, "Дата: 01.01.2027 12:45"), (3, "02.01.2027 12:50"),
                         (4, "Номер операции: abc")]:
            rows = example()
            rows[pos] = (bad, .99)
            self.assertFalse(match(rows), bad)
        for pos in range(5):
            rows = example()
            rows[pos] = (rows[pos][0], .35)
            self.assertFalse(match(rows))
        for bad in ["Платёж отменён", "Сумма: 450 ₽", "Образец", "Номер операции: 199299299299"]:
            self.assertFalse(match(example() + [(bad, .99)]))
        report = ocr.inspect(example(), 300, PAY, NOW-120, NOW)
        self.assertNotIn("456-78", str(report))
        self.assertNotIn("123456789012345", str(report))


class Receipts(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.admin, self.client, self.msg = AsyncMock(), AsyncMock(), AsyncMock()
        self.admin.send_photo.return_value = Obj(message_id=101, photo=[Obj(file_id="img")])
        self.admin.send_document.return_value = Obj(message_id=102, document=Obj(file_id="doc"))
        self.rows = AsyncMock(return_value=example())
        self.user = Obj(full_name="Customer", username="testuser", id=11)
        self.clock = Mock(return_value=NOW)
        self.buy = AsyncMock(return_value=(True, "ok"))
        mocks = patch.multiple(bot, STATE_DB=tmp.name + "/db", STATE_FILE=tmp.name + "/state",
                               ADMINS={7}, ACCESS="open", USER_BOT=self.client, ADMIN_BOT=self.admin,
                               pay_text=Mock(return_value=PAY), time=Obj(time=self.clock), buy_with_balance=self.buy,
                               ocr_installed=Mock(return_value=True), TOPUP_MIN=100)
        mocks.start()
        self.addCleanup(mocks.stop)
        worker = patch.object(ocr, "read", self.rows)
        worker.start()
        self.addCleanup(worker.stop)
        bot.save_state(bot.normalize_state({"users":{"11":{"name":"A"}, "12":{"name":"B"}}}))

    async def click(self, data, admin=7):
        q = AsyncMock()
        q.data = data
        q.from_user.id = admin
        q.message.photo = [Obj(file_id="img")]
        q.message.caption = "receipt"
        await bot.on_admin_button(Obj(callback_query=q), Obj(user_data={}))
        return q

    async def request(self, amount=300, then=None):
        rid = str(bot.load_state()["next_pay_req"])
        await bot.request_requisites(self.user.id, amount, then)
        await self.click("prq:ok:" + rid)
        return rid

    async def upload(self, data=b"image", wait=True):
        self.msg.photo = [AsyncMock()]
        self.msg.photo[0].get_file.return_value.download_as_bytearray.return_value = data
        self.msg.caption = None
        await bot.on_screenshot(Obj(effective_user=self.user, message=self.msg), Obj(user_data={}))
        if wait and bot.receipt_tasks:
            await asyncio.gather(*bot.receipt_tasks)

    async def test_auto_and_duplicate_click(self):
        await self.request(then=[bot.NEW, 1, 150])
        await self.upload()
        state = bot.load_state()
        self.assertEqual(state["users"]["11"]["balance"], 300)
        self.assertEqual(state["payments"]["1"]["via"], "easyocr")
        self.assertEqual(state["payments"]["1"]["photo"], "img")
        self.assertEqual(state["pay_req"]["1"]["payment"], "1")
        self.admin.send_photo.assert_awaited_once()
        self.assertIsNone(self.admin.edit_message_caption.await_args.kwargs["reply_markup"])
        await self.click("ok:1")
        self.assertEqual(bot.balance(bot.load_state(), 11), 300)
        self.buy.assert_awaited_once()

    async def test_duplicate_across_clients_and_new_images(self):
        await self.request()
        await self.upload()
        self.user.id = 12
        for data in (b"other-file", b"image"):
            await self.request()
            await self.upload(data)
        await self.click("ok:2")
        state = bot.load_state()
        self.assertEqual(bot.balance(state, 12), 0)
        self.assertIn("Повтор", state["payments"]["2"]["ocr_note"])
        self.assertEqual(self.admin.send_photo.await_count, 3)

    async def test_daily_cap(self):
        for i, amount in enumerate((300, 200, 150)):
            self.rows.return_value = example(amount, str(12345678901234+i))
            await self.request(amount)
            await self.upload(str(i).encode())
        s = bot.load_state()
        self.assertEqual(bot.balance(s, 11), 500)
        self.assertIn("Лимит", s["payments"]["3"]["ocr_note"])
        self.assertEqual(s["payments"]["3"]["status"], "pending")
        await self.click("ok:3")
        self.assertEqual(bot.balance(bot.load_state(), 11), 650)
        self.clock.return_value += 86401
        self.rows.return_value = [(v.replace("02.01", "03.01"), c) for v,c in example(300,"12345678999999")]
        await self.request()
        await self.upload(b"day2")
        self.assertEqual(bot.balance(bot.load_state(), 11), 950)

    async def test_manual_wins_while_recognizing(self):
        gate = asyncio.Event()
        async def slow(_):
            await gate.wait()
            return example()
        self.rows.side_effect = slow
        await self.request()
        await self.upload(wait=False)
        self.admin.send_photo.assert_awaited_once()
        await self.click("no:1")
        gate.set()
        await asyncio.gather(*bot.receipt_tasks)
        self.assertEqual(bot.balance(bot.load_state(), 11), 0)
        self.assertEqual(bot.load_state()["payments"]["1"]["status"], "rejected")

    async def test_unavailable_or_failed_ocr(self):
        await self.request()
        self.rows.side_effect = TimeoutError()
        with self.assertLogs(bot.log, level="WARNING"):
            await self.upload()
        self.assertEqual(bot.load_state()["payments"]["1"]["status"], "pending")
        self.assertIn("Вручную", self.admin.edit_message_caption.await_args.kwargs["caption"])
        await self.click("ok:1")
        self.assertEqual(bot.balance(bot.load_state(), 11), 300)

    async def test_disabled_missing_request_and_changed_details(self):
        await bot.admin_ocr(Obj(effective_user=Obj(id=7), message=self.msg), Obj(args=["off"]))
        await self.request()
        await self.upload()
        self.assertIn("отключено", bot.load_state()["payments"]["1"]["ocr_note"])
        await bot.admin_ocr(Obj(effective_user=Obj(id=7), message=self.msg), Obj(args=["on"]))
        self.rows.return_value = example(300, "222222222222")
        await self.request()
        bot.pay_text.return_value = PAY + " updated"
        await self.upload(b"img2")
        self.rows.return_value = example(300,"333333333333")
        await bot.submit_payment(self.user, bot.TOPUP, b"img3", "", self.msg, amount=300)
        await asyncio.gather(*bot.receipt_tasks)
        self.assertEqual(bot.balance(bot.load_state(), 11), 0)
        self.assertEqual(self.rows.await_count, 3)

    async def test_no_delivery_no_automatic_credit(self):
        self.admin.send_photo.side_effect = RuntimeError()
        self.admin.send_document.side_effect = RuntimeError()
        await self.request()
        with self.assertLogs(bot.log, level="WARNING"):
            await self.upload()
        self.assertEqual(bot.balance(bot.load_state(), 11), 0)

    async def test_blocked_and_invalid(self):
        await self.request()
        self.rows.return_value = example(1)
        await self.upload()
        self.assertEqual(bot.balance(bot.load_state(), 11), 0)
        rid = await self.request()
        s = bot.load_state()
        s["users"]["11"]["blocked_until"] = NOW+100
        bot.save_state(s)
        self.rows.return_value = example(300,"444444444444")
        await bot.submit_payment(self.user, bot.TOPUP, b"blocked", None, self.msg, amount=300,request_id=rid)
        await asyncio.gather(*bot.receipt_tasks)
        self.assertEqual(bot.balance(bot.load_state(), 11), 0)


if __name__ == "__main__":
    unittest.main()
