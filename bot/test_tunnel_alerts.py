"""Offline regression checks for optional awg1 alerts."""
import asyncio
import os
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

with patch.dict(os.environ, BOT_TOKEN="1:test", ADMIN_BOT_TOKEN="2:test", ENDPOINT_HOST="192.0.2.1"):
    import bot


class Alerts(unittest.IsolatedAsyncioTestCase):
    async def test_no_loss_notifications(self):
        with patch.multiple(bot, TUN_ALERTS=False, tunnel_loss=AsyncMock(), notify_admins=AsyncMock()), \
             patch.object(asyncio, "sleep", side_effect=AssertionError("unexpected poll")):
            await bot.tunnel_loop()
            bot.tunnel_loss.assert_not_awaited()
            bot.notify_admins.assert_not_awaited()

    async def test_monitor_keeps_primary_alerts(self):
        with patch.multiple(bot, TUN_ALERTS=False, notify_admins=AsyncMock(),
                            server_status=AsyncMock(return_value=("", ["VPN", "disk"]))), \
             patch.object(asyncio, "sleep", side_effect=[None, None, asyncio.CancelledError()]):
            with self.assertRaises(asyncio.CancelledError):
                await bot.monitor_loop()
            self.assertEqual(bot.server_status.await_count, 2)
            for args in bot.server_status.await_args_list:
                self.assertEqual(args.kwargs, {"include_tunnel": False})
            self.assertEqual(bot.notify_admins.await_count, 2)

    async def test_manual_report_keeps_tunnel_check(self):
        with patch.multiple(bot, sh=AsyncMock(return_value=(0, "")), _cpu_times=Mock(return_value=(1, 1)),
                            _net_bytes=Mock(return_value=(0, 0)), last_handshakes=Mock(return_value={}),
                            unit_active=AsyncMock(return_value=False), ping_host=AsyncMock()), \
             patch.object(bot.shutil, "disk_usage", return_value=SimpleNamespace(used=98, total=100)), \
             patch.object(os.path, "exists", return_value=True), patch.object(asyncio, "sleep"):
            text, problems = await bot.server_status(include_tunnel=False)
            self.assertNotIn("туннель", text)
            self.assertTrue(any("VPN" in p for p in problems))
            self.assertTrue(any("диск" in p for p in problems))
            bot.unit_active.assert_awaited_once_with(f"awg-quick@{bot.IFACE}")
            manual, _ = await bot.server_status()
            self.assertIn("туннель для российских сайтов", manual)


if __name__ == "__main__":
    unittest.main()
