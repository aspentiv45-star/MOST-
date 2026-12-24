"""Offline regression tests. Run with python bot/test_pcgame.py."""
import asyncio
import base64
import ipaddress
import json
import os
import unittest
import zlib
from unittest.mock import patch

with patch.dict(os.environ, BOT_TOKEN="1:test", ADMIN_BOT_TOKEN="2:test",
                ENDPOINT_HOST="192.0.2.1", GAME_PORT="443", SMART_FULL="1"):
    import bot


def via_vpn(ip, allowed):
    return any(ipaddress.ip_address(ip) in ipaddress.ip_network(n.strip()) for n in allowed.split(","))


class PCGame(unittest.TestCase):
    def setUp(self):
        cache = patch.dict(bot.PC_HOST_IPS, clear=True)
        cache.start()
        self.addCleanup(cache.stop)

    def test_cold_start(self):
        allowed = bot.pcgame_allowed_ips(bot.ENDPOINT_HOST)
        self.assertNotIn("/0", allowed)
        self.assertLess(len(allowed.split(",")), 60)
        for ip in ("66.22.245.1", "162.159.135.234", "128.116.48.3", "1.1.1.1", "1.0.0.1"):
            self.assertTrue(via_vpn(ip, allowed), ip)
        for ip in ("155.133.248.1", "162.254.197.1", "162.249.72.1", "162.159.135.100",
                   "104.16.0.1", "8.8.8.8", "192.168.1.1", "2606:4700::1111"):
            self.assertFalse(via_vpn(ip, allowed), ip)

    def test_rtc_regions_without_dns(self):
        allowed = bot.pcgame_allowed_ips(bot.ENDPOINT_HOST)
        for ip in ("35.217.20.191", "35.217.52.126", "35.214.171.28", "104.29.1.1",
                   "35.213.129.2", "138.128.140.249", "34.0.48.1", "35.216.1.1"):
            self.assertTrue(via_vpn(ip, allowed), ip)
        for ip in ("104.28.1.1", "104.30.1.1", "35.217.64.1", "35.214.127.255",
                   "34.0.224.1", "35.192.1.1", "35.207.1.1", "172.65.202.18"):
            self.assertFalse(via_vpn(ip, allowed), ip)

    def test_no_route_to_endpoint(self):
        allowed = bot.pcgame_allowed_ips("66.22.245.1")
        self.assertFalse(via_vpn("66.22.245.1", allowed))
        self.assertTrue(via_vpn("66.22.245.2", allowed))

    def test_partial_refresh(self):
        async def resolve(hosts, limit):
            return {"9.9.9.9", "10.0.0.1", "127.0.0.1", "224.1.2.3"} if hosts == ("discord.com",) else set()
        bot.PC_HOST_IPS["discord.gg"] = {"8.8.4.4"}
        with patch.object(bot, "resolve", resolve), patch.object(bot, "ROBLOX_NETS", {"0.0.0.0/0", "::/0"}):
            asyncio.run(bot.refresh_pcgame())
            allowed = bot.pcgame_allowed_ips("vpn.example.org")
        self.assertTrue(via_vpn("9.9.9.9", allowed))
        self.assertTrue(via_vpn("8.8.4.4", allowed))
        for ip in ("10.0.0.1", "127.0.0.1", "224.1.2.3", "8.8.8.8"):
            self.assertFalse(via_vpn(ip, allowed))

    @patch.object(bot, "run", return_value="public")
    def test_file_key_and_modes(self, run):
        peer = dict(name="test", mode="pcgame", kind="device", priv="private", ip="10.8.0.2")
        params = dict(PrivateKey="test", ListenPort="51820")
        _, host, port = bot.peer_variants(peer)[0]
        self.assertEqual(port, "443")
        conf = bot.client_conf(peer, params, host, port)
        self.assertIn("MTU = 1280", conf)
        self.assertIn("Endpoint = 192.0.2.1:443", conf)
        self.assertIn("AllowedIPs = " + bot.pcgame_allowed_ips(host) + "\n", conf)
        key = bot.vpn_key(peer, params, host, port, conf)
        raw = base64.urlsafe_b64decode(key[6:] + "===")
        container = json.loads(zlib.decompress(raw[4:]))["containers"][0]
        self.assertEqual(container["awg"]["transport_proto"], "udp")
        inner = json.loads(container["awg"]["last_config"])
        self.assertEqual(inner["allowed_ips"], bot.pcgame_allowed_ips(host).split(","))
        for mode, expected in (("smart", bot.FULL_TUNNEL), ("game", bot.smart_allowed_ips(True))):
            self.assertIn("AllowedIPs = " + expected + "\n",
                          bot.client_conf(dict(peer, mode=mode), params, host, port))


if __name__ == "__main__":
    unittest.main()
