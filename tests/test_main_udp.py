"""Simulate the main server's NAT migration without network access or privileges."""
from pathlib import Path
import os
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]


class PrimaryUDP(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.helper = Path(tmp.name) / "most-altport"
        text = (ROOT / "update-tiktok.sh").read_text()
        code = text.split("<<'PYTHON'\n", 1)[1].split("\ntry:\n    install()")[0]
        scope = {}
        exec(code, scope)
        self.install = scope["install"]
        self.template = scope["template"]
        scope["helper"] = self.helper
        scope["sp"] = Mock(run=self.run_command, check_output=Mock(return_value="51820\n"))
        scope["os"] = Mock(replace=os.replace)
        original = Path.stat
        def stat(p, *args, **kwargs):
            result = original(p, *args, **kwargs)
            if p == self.helper:
                return Mock(st_uid=0, st_mode=result.st_mode)
            return result
        stub = patch.object(Path, "stat", stat)
        stub.start()
        self.addCleanup(stub.stop)
        self.fail = False

    def run_command(self, cmd, **kwargs):
        if cmd[0] == "bash":
            return subprocess.run(cmd, **kwargs)
        ok = subprocess.CompletedProcess(cmd, 0)
        if cmd[0] == "systemctl" or "-S" in cmd:
            return ok
        self.assertEqual(cmd[:5], ["iptables", "-w", "5", "-t", "nat"])
        self.assertEqual(cmd[6:10], ["PREROUTING", "-p", "udp", "--dport"])
        self.assertIn(cmd[11:-4], [[], ["-m", "addrtype", "--dst-type", "LOCAL"]])
        self.assertEqual(cmd[-4:], ["-j", "REDIRECT", "--to-ports", "51820"])
        op, rule = cmd[5], (cmd[10], "LOCAL" in cmd)
        if op == "-C":
            return subprocess.CompletedProcess(cmd, int(rule not in self.rules))
        if op == "-I":
            self.rules.insert(0, rule)
        else:
            self.assertEqual(op, "-D")
            if self.fail and rule == ("8054", False):
                return subprocess.CompletedProcess(cmd, 2, stderr="test failure")
            self.rules.remove(rule)
            self.assertTrue(any(p == rule[0] for p, _ in self.rules))
        return ok

    def setup_ports(self, ports, single=False):
        self.rules = [(port, False) for port in ports.split()] + [("9999", False)]
        self.helper.write_text(self.template(ports, "51820", single, False))
        self.helper.chmod(0o755)
        return self.helper.read_text()

    def test_persistent_migration_and_repeat(self):
        for ports, single in (("443", True), ("443 8054", False)):
            self.setup_ports(ports, single)
            self.rules.append(("443", False))
            for _ in range(2):
                self.install()
                self.assertCountEqual(self.rules, [(p, True) for p in ports.split()] + [("9999", False)])
                self.assertEqual(self.helper.read_text(), self.template(ports, "51820", single, True))

    def test_rollback(self):
        before = self.setup_ports("443 8054")
        previous = self.rules.copy()
        self.fail = True
        with self.assertRaisesRegex(RuntimeError, "test failure"):
            self.install()
        self.assertCountEqual(self.rules, previous)
        self.assertEqual(self.helper.read_text(), before)

    def test_no_new_ports(self):
        before = self.setup_ports("443 8054")
        self.rules.remove(("8054", False))
        previous = self.rules.copy()
        with self.assertRaises(RuntimeError):
            self.install()
        self.assertEqual(self.rules, previous)
        self.assertEqual(self.helper.read_text(), before)


if __name__ == "__main__":
    unittest.main()
