"""Offline regression checks for the split route list and Android TikTok download."""
import ipaddress
import os
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

with patch.dict(os.environ, BOT_TOKEN="1:test", ADMIN_BOT_TOKEN="2:test", ENDPOINT_HOST="192.0.2.1"):
    import bot


PUB = "a"*43 + "="
PEER = dict(name="vpn1", label="test12345678", user="42", ip="10.8.0.2", priv="private", kind="device",
            until=4102444800, mode="split")
PARAMS = dict(PrivateKey="test", ListenPort="51820")


class TikTok(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.sender = AsyncMock()
        self.state = bot.normalize_state({"peers": {PUB: PEER.copy()}, "users": {"42": {}}})
        self.peer = self.state["peers"][PUB]
        ctx = patch.multiple(bot, SELECT_IPS={}, PC_HOST_IPS={}, USER_BOT=self.sender,
                             ENDPOINT_HOST="192.0.2.1", SMART_PORT="8054", ADMINS=set(),
                             load_state=Mock(return_value=self.state), save_state=Mock(),
                             run=Mock(return_value="public"), server_params=Mock(return_value=PARAMS))
        ctx.start()
        self.addCleanup(ctx.stop)

    async def test_regional_hosts_and_rotation(self):
        host = "api16-normal-useastred.tiktokv.eu"
        other = "v16m.tiktokcdn-eu.com"
        self.assertIn(host, bot.SELECT_HOSTS)
        self.assertIn(other, bot.SELECT_HOSTS)
        self.assertIn("location.tiktokw.eu", bot.SELECT_HOSTS)
        answers = [{"9.8.7.1", "192.168.3.2"}, {"9.8.7.2"}, {"9.8.7.3"}, set(), set(), set()]
        with patch.object(bot, "resolve", AsyncMock(side_effect=answers)):
            for _ in range(3):
                await bot.refresh_selected((host,))
        self.assertEqual(bot.SELECT_IPS[host], ("9.8.7.3", "9.8.7.1", "9.8.7.2"))
        routes = [ipaddress.ip_network(n) for n in bot.selected_routes("9.8.7.2").split(",")]
        for ip in ("9.8.7.3", "9.8.7.1"):
            self.assertTrue(any(ipaddress.ip_address(ip) in n for n in routes))
        for ip in ("9.8.7.2", "9.8.7.4", "192.168.3.2", "77.88.55.55"):
            self.assertFalse(any(ipaddress.ip_address(ip) in n for n in routes))

    async def test_bounds_and_priority(self):
        for i, host in enumerate(bot.SELECT_TIKTOK):
            bot.SELECT_IPS[host] = tuple(f"9.9.{i}.{n}" for n in range(32))
        result = bot.tiktok_answers()
        self.assertEqual(len(result), bot.SELECT_TIKTOK_LIMIT)
        self.assertTrue(all(ips[0] in result for ips in bot.SELECT_IPS.values()))
        with patch.object(bot, "resolve", AsyncMock(return_value={"9.9.255.1"})):
            await bot.refresh_selected((bot.SELECT_TIKTOK[0],))
        self.assertIn("9.9.255.1", bot.tiktok_answers())
        self.assertEqual(len(bot.SELECT_IPS[bot.SELECT_TIKTOK[0]]), 32)

    async def click(self, uid=42):
        q = AsyncMock()
        q.data = "dl:tt:" + PUB
        q.from_user.id = uid
        q.message.chat_id = -123  # Always send the private key directly to the owner.
        await bot.on_user_button(SimpleNamespace(callback_query=q), None)

    async def test_download(self):
        for mode in ("smart", "split"):
            self.peer["mode"] = mode
            buttons = bot.download_buttons(PUB, mode).inline_keyboard
            self.assertIn("dl:tt:" + PUB, [b.callback_data for row in buttons for b in row])
            self.assertTrue(all(len(b.callback_data.encode()) <= 64 for row in buttons for b in row))
            for full in (False, True):
                with patch.object(bot, "SMART_FULL", full):
                    await self.click()
                call = self.sender.send_document.await_args
                self.assertEqual(call.args[0], 42)
                self.assertLessEqual(len(call.kwargs["filename"].removesuffix(".conf")), 15)
                conf = call.kwargs["document"].getvalue().decode()
                interface, peer = conf.split("[Peer]")
                self.assertIn("IncludedApplications = com.zhiliaoapp.musically\n", interface)
                self.assertIn("PrivateKey = private\n", interface)
                self.assertIn("DNS = " + bot.CLIENT_DNS, interface)
                self.assertIn("AllowedIPs = 0.0.0.0/0, ::/0\n", peer)
                self.assertIn("Endpoint = 192.0.2.1:8054\n", peer)
                self.assertEqual(self.peer, dict(PEER, mode=mode))
        self.assertEqual(self.sender.send_document.await_count, 4)
        bot.save_state.assert_not_called()

    async def test_access(self):
        await self.click(77)
        for override in (dict(until=1), dict(kind="router"), dict(kind="router-awg"),
                         dict(mode="game"), dict(mode="pcgame")):
            with patch.dict(self.peer, override):
                await self.click()
        self.state["users"]["42"]["blocked_until"] = 4102444800
        await self.click()
        self.sender.send_document.assert_not_awaited()
        bot.server_params.assert_not_called()

    def test_normal_files_unchanged(self):
        for mode in bot.MODES:
            conf = bot.client_conf(dict(PEER, mode=mode), PARAMS, bot.ENDPOINT_HOST)
            self.assertNotIn("IncludedApplications", conf)
            if mode != "smart":
                self.assertNotIn("0.0.0.0/0", conf)
            if mode in ("game", "pcgame"):
                self.assertNotIn("dl:tt:", str(bot.download_buttons(PUB, mode)))


if __name__ == "__main__":
    unittest.main()
