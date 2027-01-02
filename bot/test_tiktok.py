"""Primary profile routes TikTok through the normal tunnel on every device."""
import base64
import ipaddress
import json
import os
import unittest
import zlib
from unittest.mock import patch

with patch.dict(os.environ, BOT_TOKEN="1:test", ADMIN_BOT_TOKEN="2:test", ENDPOINT_HOST="192.0.2.1"):
    import bot


class TikTok(unittest.TestCase):
    @patch.object(bot, "run", return_value="public")
    def test_primary_file_and_android_key(self, _):
        params = dict(PrivateKey="test", ListenPort="51820")
        for device in ("android", "ios", "pc"):
            peer = dict(name="vpn1", user="42", ip="10.8.0.2", priv="private", kind="device",
                        os=device, mode="smart")
            with patch.multiple(bot, SMART_FULL=True, SMART_PORT="443", ENDPOINT_HOST="192.0.2.1"):
                _, host, port = bot.peer_variants(peer)[0]
                conf = bot.client_conf(peer, params, host, port)
                key = bot.vpn_key(peer, params, host, port, conf)
            self.assertIn("Endpoint = 192.0.2.1:443\n", conf)
            self.assertNotIn("Applications =", conf)
            self.assertIn("AllowedIPs = 0.0.0.0/0, ::/0\n", conf)
            encoded = key.removeprefix("vpn://")
            raw = base64.urlsafe_b64decode(encoded + "="*(-len(encoded) % 4))
            outer = json.loads(zlib.decompress(raw[4:]))
            inner = json.loads(outer["containers"][0]["awg"]["last_config"])
            self.assertEqual(inner["config"], conf.strip())
            self.assertEqual(inner["allowed_ips"], ["0.0.0.0/0", "::/0"])
            for addr in [outer["dns1"], outer["dns2"], "23.212.6.228", "140.248.146.73", "2404:9dc0::1"]:
                self.assertTrue(any(ipaddress.ip_address(addr) in ipaddress.ip_network(n)
                                    for n in inner["allowed_ips"]))

    def test_no_separate_profile(self):
        for mode in bot.MODES:
            self.assertNotIn("dl:tt:", str(bot.download_buttons("pub", mode)))
        self.assertNotIn("tiktok", bot.MODES)


if __name__ == "__main__":
    unittest.main()
