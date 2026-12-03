"""Main-token launch bookkeeping and the JS mint derivation, offline."""

import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "verify"))

import rule  # noqa: E402


def load_launch():
    spec = importlib.util.spec_from_file_location("qlaunch", os.path.join(ROOT, "launch", "launch.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class MainTokenRecord(unittest.TestCase):
    def setUp(self):
        self.launch = load_launch()
        self.tmp = tempfile.mkdtemp()
        self.path = os.path.join(self.tmp, "seals.json")
        with open(self.path, "w") as fh:
            json.dump({"main": {"mainPool": True, "burner": "B", "mainToken": None}, "other": {"root": "r"}}, fh)

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def read(self):
        with open(self.path) as fh:
            return json.load(fh)

    def test_records_once(self):
        self.launch.record_main_token(self.path, "main", "MINTshot", "SIG")
        self.assertEqual(self.read()["main"]["mainToken"], "MINTshot")
        self.assertEqual(self.read()["main"]["mainTokenLaunchTx"], "SIG")
        self.assertEqual(self.read()["other"], {"root": "r"})
        self.launch.record_main_token(self.path, "main", "MINTshot", "SIG")  # same mint again: no change
        with self.assertRaises(SystemExit):
            self.launch.record_main_token(self.path, "main", "OTHERshot", "SIG2")

    def test_only_the_main_pool(self):
        with self.assertRaises(SystemExit):
            self.launch.record_main_token(self.path, "other", "MINTshot", "SIG")
        with self.assertRaises(SystemExit):
            self.launch.record_main_token(self.path, "missing", "MINTshot", "SIG")

    def test_seals_path(self):
        self.assertEqual(self.launch.seals_path({"seal_network": "mainnet", "dry_run": 0}), self.launch.config.SEALS_PATH)
        self.assertEqual(self.launch.seals_path({"seal_network": "mainnet", "dry_run": 1}), self.launch.TEST_SEALS)
        self.assertEqual(self.launch.seals_path({"seal_network": "devnet", "dry_run": 0}), self.launch.TEST_SEALS)


NODE_MODULES = os.path.join(ROOT, "launch", "node_modules")


@unittest.skipUnless(shutil.which("node") and os.path.isdir(NODE_MODULES), "node and launch/node_modules are needed")
class JsDerivationMatchesRule(unittest.TestCase):
    """launch/lib.cjs (the server's mint keypair) must give the same address as verify/rule.py."""

    def test_same_address(self):
        bits = [format((i * 40503 + 7) % 65536, "016b") for i in range(16)]
        drand = "2a9c3a2c7766fe3e5095d859de0402093043847bc2efc45759fbe450b4b85d96"
        for n in (0, 1, 2291241, 2 ** 40 + 3):
            expected = rule.address(rule.seed(rule.bits_to_entropy(bits), bytes.fromhex(drand), n))
            script = ("const lib = require('./lib.cjs');"
                      f"process.stdout.write(lib.mintKeypair({json.dumps(bits)}, '{drand}', {n}).publicKey.toBase58())")
            out = subprocess.run(["node", "-e", script], cwd=os.path.join(ROOT, "launch"), capture_output=True, text=True, timeout=60)
            self.assertEqual(out.returncode, 0, out.stderr)
            self.assertEqual(out.stdout, expected, f"n={n}")


if __name__ == "__main__":
    unittest.main()
