"""Offline checks for the optional Умный VPN profile."""
import ipaddress
import os
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

with patch.dict(os.environ, BOT_TOKEN="1:test", ADMIN_BOT_TOKEN="2:test", ENDPOINT_HOST="192.0.2.1"):
    import bot


PUB = "a"*43 + "="
PEER = dict(name="vpn1", user="42", ip="10.8.0.2", priv="private", kind="device",
            until=4102444800, mode="split")
PARAMS = dict(PrivateKey="test", ListenPort="51820")


def through(ip, routes):
    return any(ipaddress.ip_address(ip) in ipaddress.ip_network(n) for n in routes.split(","))


class SmartRU(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        for cache in (bot.SELECT_IPS, bot.PC_HOST_IPS):
            ctx = patch.dict(cache, clear=True)
            ctx.start()
            self.addCleanup(ctx.stop)
        self.state = bot.normalize_state({"peers": {PUB: PEER.copy()}, "users": {"42": {}}})

    def test_selective_only(self):
        routes = bot.selected_routes("vpn.example.org")
        for addr in ("1.1.1.1", "1.0.0.1", "91.108.4.1", "157.240.1.1", "142.250.1.1",
                     "35.217.20.191", "66.22.245.1", "71.18.16.1", "2a03:2880::1"):
            self.assertTrue(through(addr, routes), addr)
        for addr in ("10.0.0.1", "192.168.1.1", "127.0.0.1", "100.64.0.1", "77.88.55.55",
                     "87.250.250.242", "87.240.190.67", "194.186.207.9", "195.208.72.20",
                     "104.16.0.1", "128.116.48.3", "2a02:6b8::1", "fd00::1"):
            self.assertFalse(through(addr, routes), addr)
        self.assertNotIn("/0", routes)

    def test_endpoint_and_untrusted_dynamic_data(self):
        with patch.object(bot, "TIKTOK_NETS", {"0.0.0.0/0", "::/0", "127.0.0.0/8", "192.168.1.0/24"}):
            routes = bot.selected_routes("91.108.4.1")
            self.assertTrue(through("91.108.4.2", routes))
            for ip in ("91.108.4.1", "127.0.0.1", "192.168.1.1", "8.8.8.8", "fd00::1"):
                self.assertFalse(through(ip, routes), ip)
        self.assertFalse(through("2a03:2880::1", bot.selected_routes("2a03:2880::1")))

    async def test_dynamic_and_partial_failure(self):
        bot.SELECT_IPS["auth.openai.com"] = {"9.9.9.1"}
        bot.PC_HOST_IPS.update({"discord.com": {"9.9.9.4"}, "www.roblox.com": {"9.9.9.6"}})
        rolling = iter([{"9.9.9.9"}, {"9.9.9.10"}])
        async def fake(hosts, limit):
            if hosts == ("www.tiktok.com",):
                return next(rolling)
            if hosts == ("chatgpt.com",):
                return {"9.9.9.2", "10.1.2.3", "224.1.1.1"}
            return set()
        with patch.object(bot, "resolve", fake), patch.object(bot, "SMART_FULL", True):
            await bot.refresh_selected()
        routes = bot.selected_routes("192.0.2.1")
        for ip in ("9.9.9.1", "9.9.9.2", "9.9.9.4", "9.9.9.9", "9.9.9.10"):
            self.assertTrue(through(ip, routes), ip)
        for ip in ("9.9.9.3", "9.9.9.6", "10.1.2.3", "224.1.1.1"):
            self.assertFalse(through(ip, routes), ip)

    @patch.object(bot, "run", return_value="public")
    def test_all_profiles_and_router(self, _):
        host = "192.0.2.1"
        with patch.multiple(bot, SMART_PORT="8054", GAME_PORT="443", ENDPOINT_HOST=host):
            for full in (True, False):
                with patch.object(bot, "SMART_FULL", full):
                    for mode, port, allowed in (
                            ("smart", "8054", bot.FULL_TUNNEL if full else bot.smart_allowed_ips()),
                            ("game", "443", bot.smart_allowed_ips(True)),
                            ("pcgame", "443", bot.pcgame_allowed_ips(host)),
                            ("split", "8054", bot.selected_routes(host))):
                        peer = dict(PEER, mode=mode)
                        self.assertEqual(bot.peer_variants(peer)[0][1:], (host, port))
                        conf = bot.client_conf(peer, PARAMS, host, port)
                        self.assertIn("AllowedIPs = " + allowed + "\n", conf)
                        self.assertIn(f"Endpoint = {host}:{port}", conf)
            self.assertEqual(bot.mode_of({}), "smart")
            for kind in bot.ROUTER_KINDS:
                peer = dict(PEER, kind=kind)
                self.assertIn("AllowedIPs = " + bot.router_allowed_ips(host) + "\n",
                              bot.client_conf(peer, PARAMS, host))

    async def click(self, data, uid=42):
        q = AsyncMock()
        q.data = data
        q.from_user.id = uid
        with patch.object(bot, "load_state", return_value=self.state), patch.object(bot, "save_state"):
            await bot.on_user_button(SimpleNamespace(callback_query=q), None)
        return q

    async def test_choice_and_download(self):
        p = self.state["peers"][PUB]
        p["mode"] = "smart"
        q = await self.click("mode:"+PUB)
        rows = q.edit_message_text.await_args.kwargs["reply_markup"].inline_keyboard
        self.assertEqual([r[0].callback_data for r in rows[:-1]], ["mset:"+mode+":"+PUB for mode in bot.MODES])
        self.assertEqual(len(rows), 5)
        self.assertTrue(all(len(r[0].callback_data.encode()) <= 64 for r in rows))
        q = await self.click("mset:split:"+PUB)
        self.assertEqual(p, PEER)
        for action in (None, "get:", "dl:and:", "dl:key:"):
            if action:
                q = await self.click(action+PUB)
            rows = q.edit_message_text.await_args.kwargs["reply_markup"].inline_keyboard
            self.assertEqual(rows[0][0].callback_data, "dl:file:"+PUB)
            self.assertNotIn("dl:key:"+PUB, [r[0].callback_data for r in rows])
        await self.click("mset:smart:"+PUB)
        self.assertEqual(p, dict(PEER, mode="smart"))

    async def test_ownership_and_router(self):
        p = self.state["peers"][PUB]
        p["mode"] = "smart"
        await self.click("mset:split:"+PUB, 99)
        self.assertEqual(p["mode"], "smart")
        p["kind"] = "router-awg"
        await self.click("mset:split:"+PUB)
        self.assertEqual(p["mode"], "smart")

    async def test_bundle_and_qr_fallback(self):
        for device in ("ios", "android", "pc"):
            sender = AsyncMock()
            sender.send_document.return_value.message_id = 1
            peer = dict(PEER, os=device, mode="smart")
            with patch.multiple(bot, USER_BOT=sender, server_params=Mock(return_value=PARAMS),
                                run=Mock(return_value="public"), qr_png=Mock(return_value=None)):
                await bot.deliver_all_modes(42, peer)
                files = sender.send_document.await_args_list
                self.assertEqual(len(files), 3)
                self.assertTrue(files[1].kwargs["filename"].endswith("-split.conf"))
                self.assertNotIn(b"0.0.0.0/0", files[1].kwargs["document"].getvalue())
                self.assertEqual(peer["mode"], "smart")
                await bot.deliver_peer(42, PEER, "qr")
                self.assertEqual(sender.send_document.await_count, 4)
                await bot.deliver_all_modes(42, peer, "amk")
                self.assertIn("AmneziaWG", sender.send_document.await_args.kwargs["caption"])


if __name__ == "__main__":
    unittest.main()
