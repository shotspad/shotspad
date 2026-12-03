"""Fixed vectors for every step of RULE.md, the QUBIT mint, Merkle edge cases, and the offline verifier."""

import contextlib
import hashlib
import io
import json
import os
import random
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "verify"))

import rule  # noqa: E402
import verify_token  # noqa: E402

try:
    from solders.keypair import Keypair
except ImportError:  # the verifier must not need it; the cross-check runs where it is installed
    Keypair = None


def bits(seed: int, count: int) -> list[str]:
    rnd = random.Random(seed)
    return ["".join(rnd.choice("01") for _ in range(16)) for _ in range(count)]


class Ed25519AndBase58(unittest.TestCase):
    def test_rfc8032_test_1(self):
        secret = bytes.fromhex("9d61b19deffd5a60ba844af492ec2cc44449c5697b326919703bac031cae7f60")
        self.assertEqual(rule.secret_to_public(secret).hex(),
                         "d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a")

    def test_zero_seed_is_solanas_known_address(self):
        self.assertEqual(rule.address(bytes(32)), "4zvwRjXUKGfvwnParsHAS3HuSVzV5cA4McphgmoCtajS")

    def test_base58_round_trip_and_leading_zeros(self):
        for data in (bytes(32), b"\0\0\x01", os.urandom(32), b"\xff" * 32):
            self.assertEqual(rule.b58decode(rule.b58encode(data)), data)
        self.assertEqual(rule.b58encode(bytes(32)), "1" * 32)

    def test_qubit_published_mint(self):
        """QUBIT's rule (seed = SHA-256(entropy || n), no drand) on their published bits gives their mint."""
        with open(os.path.join(ROOT, "tests", "vectors", "qubit_quantum_results.json"), "rb") as fh:
            raw = fh.read()
        self.assertEqual(hashlib.sha256(raw).hexdigest(),
                         "70f278b95b555fc6b6ea2637169228b81c47fa861afa5c4f3f0938658f802668")
        entropy = rule.bits_to_entropy(json.loads(raw)["bitstrings"])
        seed = hashlib.sha256(entropy + (78704486).to_bytes(8, "big")).digest()
        self.assertEqual(rule.address(seed), "ERkmk5rs8KKD9u2fxoDZUmwwuVc7rT3sSeowGTrQuBit")

    @unittest.skipIf(Keypair is None, "solders not installed")
    def test_matches_solders(self):
        for i in range(25):
            seed = hashlib.sha256(b"x" + bytes([i])).digest()
            self.assertEqual(rule.address(seed), str(Keypair.from_seed(seed).pubkey()))


class Slices(unittest.TestCase):
    def test_entropy_packs_msb_first_in_shot_order(self):
        shots = ["1000000000000000"] + ["0" * 16] * 14 + ["0000000000000001"]
        self.assertEqual(rule.bits_to_entropy(shots), b"\x80" + bytes(30) + b"\x01")
        self.assertEqual(rule.bits_to_entropy(["1" * 16] * 16), b"\xff" * 32)

    def test_entropy_rejects_bad_shapes(self):
        for bad in (["0" * 16] * 15, ["0" * 15] * 16, ["2" * 16] * 16):
            with self.assertRaises(ValueError):
                rule.bits_to_entropy(bad)

    def test_slices_are_consecutive_16_shots(self):
        shots = bits(1, 48)
        self.assertEqual(rule.slices(shots), [shots[0:16], shots[16:32], shots[32:48]])
        with self.assertRaises(ValueError):
            rule.slices(shots[:40])


class Seed(unittest.TestCase):
    def test_seed_layout(self):
        entropy, drand = bytes(range(32)), bytes(range(32, 64))
        expected = hashlib.sha256(entropy + drand + b"\0\0\0\0\0\0\x01\x02").digest()
        self.assertEqual(rule.seed(entropy, drand, 258), expected)

    def test_drand_changes_the_mint(self):
        e = bytes(32)
        self.assertNotEqual(rule.seed(e, bytes(32), 0), rule.seed(e, b"\x01" + bytes(31), 0))

    def test_suffix_is_exact_case(self):
        self.assertTrue(rule.has_suffix("abcshot"))
        self.assertFalse(rule.has_suffix("abcShot"))
        self.assertFalse(rule.has_suffix("abcSHOT"))


class Merkle(unittest.TestCase):
    @staticmethod
    def naive_root(leaves):
        size = 1
        while size < len(leaves):
            size *= 2
        level = leaves + [bytes(32)] * (size - len(leaves))
        while len(level) > 1:
            level = [hashlib.sha256(b"\x01" + level[i] + level[i + 1]).digest() for i in range(0, len(level), 2)]
        return level[0]

    def leaves(self, count):
        return [rule.leaf_hash(hashlib.sha256(bytes([i % 256, i // 256])).digest()) for i in range(count)]

    def test_single_leaf_is_its_own_root(self):
        leaves = self.leaves(1)
        self.assertEqual(rule.merkle_root(leaves), leaves[0])
        self.assertEqual(rule.merkle_path(leaves, 0), [])

    def test_counts_and_every_path(self):
        for count in (1, 2, 3, 4, 5, 7, 8, 9, 16, 17, 33):
            leaves = self.leaves(count)
            root = rule.merkle_root(leaves)
            self.assertEqual(root, self.naive_root(leaves), count)
            for k in range(count):
                path = rule.merkle_path(leaves, k)
                self.assertEqual(len(path), (count - 1).bit_length())
                self.assertEqual(rule.root_from_path(leaves[k], k, path), root, (count, k))

    def test_first_and_last_of_a_large_pool(self):
        leaves = self.leaves(4096 + 3)
        root = rule.merkle_root(leaves)
        for k in (0, len(leaves) - 1):
            self.assertEqual(rule.root_from_path(leaves[k], k, rule.merkle_path(leaves, k)), root)

    def test_wrong_index_or_leaf_fails(self):
        leaves = self.leaves(5)
        root, path = rule.merkle_root(leaves), rule.merkle_path(leaves, 2)
        self.assertNotEqual(rule.root_from_path(leaves[2], 3, path), root)
        self.assertNotEqual(rule.root_from_path(leaves[1], 2, path), root)

    def test_leaf_and_node_domains_differ(self):
        e = bytes(32)
        self.assertNotEqual(rule.leaf_hash(e), hashlib.sha256(e).digest())
        self.assertEqual(rule.leaf_hash(e), hashlib.sha256(b"\0" + e).digest())

    def test_fixed_vector(self):
        leaves = [rule.leaf_hash(bytes([i]) * 32) for i in range(3)]
        n01 = rule.node_hash(leaves[0], leaves[1])
        n23 = rule.node_hash(leaves[2], bytes(32))
        self.assertEqual(rule.merkle_root(leaves), rule.node_hash(n01, n23))


class Drand(unittest.TestCase):
    def test_round_times(self):
        self.assertEqual(rule.drand_round_time(1), 1692803367)
        self.assertEqual(rule.drand_round_time(34506312), 1692803367 + 34506311 * 3)

    def test_round_for_seal_is_first_at_or_after_plus_60(self):
        for t in range(1764786000, 1764786000 + 12):
            r = rule.drand_round_for_seal(t)
            self.assertGreaterEqual(rule.drand_round_time(r), t + 60)
            self.assertLess(rule.drand_round_time(r - 1), t + 60)

    def test_exact_boundary(self):
        t = rule.drand_round_time(1000) - 60
        self.assertEqual(rule.drand_round_for_seal(t), 1000)
        self.assertEqual(rule.drand_round_for_seal(t + 1), 1001)

    def test_published_quicknet_round(self):
        # round 34506312 as served by api.drand.sh (2026-12-03)
        self.assertTrue(rule.drand_randomness_ok(
            "89719170d1d14226cce4383557c35681c150a84c2234aff919486b55f92cadf106bba74243f3dee842f523927907eef2",
            "06ecd22236bf792d51417a666fca6ab80a75682376f70bb926df2cfb5bed2291"))


class ProgramAddresses(unittest.TestCase):
    def test_match_pump_sdk(self):
        # holderRewardsPda / bondingCurvePda from @pump-fun/pump-sdk 4.3.1
        self.assertEqual(rule.holder_rewards_pda("ERkmk5rs8KKD9u2fxoDZUmwwuVc7rT3sSeowGTrQuBit"),
                         "FCC4cKzjfBaoovitCsJDhwBaf4EA9XGghituSn3uUBFw")
        self.assertEqual(rule.bonding_curve_pda("ERkmk5rs8KKD9u2fxoDZUmwwuVc7rT3sSeowGTrQuBit"),
                         "Hf7KzmqEJcWSt8jPi8UDRKGjy92F7dc58dCnLDSMaCya")
        self.assertEqual(rule.holder_rewards_pda("4zvwRjXUKGfvwnParsHAS3HuSVzV5cA4McphgmoCtajS"),
                         "7z6sn1vjKgrQbtkTKLKyjrDQStY3PCQCb2DrbMeyrt3Q")


class OfflineVerifier(unittest.TestCase):
    """Build a proof for a small pool with a one-character test suffix (pure Python grinding), then verify it."""

    def setUp(self):
        self._suffix = rule.SUFFIX
        rule.SUFFIX = "1"

    def tearDown(self):
        rule.SUFFIX = self._suffix

    def make(self, k=3):
        shots = bits(7, 16 * 5)
        entropies = [rule.bits_to_entropy(s) for s in rule.slices(shots)]
        leaves = [rule.leaf_hash(e) for e in entropies]
        sig = os.urandom(48).hex()
        drand = hashlib.sha256(bytes.fromhex(sig)).hexdigest()
        block_time = 1764786000
        n = next(i for i in range(100000) if rule.has_suffix(rule.address(rule.seed(entropies[k], bytes.fromhex(drand), i))))
        proof = {
            "rule": "test/rule-v1", "mint": rule.address(rule.seed(entropies[k], bytes.fromhex(drand), n)),
            "counter": n, "slice": k, "bitstrings": rule.slices(shots)[k],
            "job": {"id": "dryrun-test", "backend": "LOCAL_SIMULATOR_DRY_RUN", "shots": len(shots), "dryRun": True},
            "pool": {"slices": len(leaves), "root": rule.merkle_root(leaves).hex(),
                     "path": [h.hex() for h in rule.merkle_path(leaves, k)]},
            "seal": {"network": "devnet", "signature": "SEALSIG", "blockTime": block_time},
            "drand": {"round": rule.drand_round_for_seal(block_time), "randomness": drand, "signature": sig},
        }
        seals = {"dryrun-test": {"root": proof["pool"]["root"], "slices": len(leaves), "sealTx": "SEALSIG"}}
        return proof, seals

    def run_verifier(self, proof, seals):
        with tempfile.TemporaryDirectory() as d:
            p, s = os.path.join(d, "proof.json"), os.path.join(d, "seals.json")
            for path, obj in ((p, proof), (s, seals)):
                with open(path, "w") as fh:
                    json.dump(obj, fh)
            out = io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
                code = verify_token.main(["verify_token.py", p, "--offline", "--full", "--seals", s])
        return code, out.getvalue()

    def test_match(self):
        code, out = self.run_verifier(*self.make())
        self.assertEqual(code, 0, out)
        self.assertIn("RESULT      : MATCH", out)

    def test_tampering_is_caught(self):
        for field, change in (
            ("counter", lambda p: p.update(counter=p["counter"] + 1)),
            ("bits", lambda p: p["bitstrings"].__setitem__(0, "1" * 16)),
            ("slice", lambda p: p.update(slice=2)),
            ("round", lambda p: p["drand"].update(round=p["drand"]["round"] + 1)),
            ("randomness", lambda p: p["drand"].update(randomness="00" * 32)),
            ("path", lambda p: p["pool"]["path"].__setitem__(0, "00" * 32)),
        ):
            proof, seals = self.make()
            change(proof)
            code, out = self.run_verifier(proof, seals)
            self.assertEqual(code, 1, f"{field}: {out}")
            self.assertIn("NO MATCH", out)

    def test_not_smallest_counter_fails_full_check(self):
        proof, seals = self.make()
        entropy = rule.bits_to_entropy(proof["bitstrings"])
        drand = bytes.fromhex(proof["drand"]["randomness"])
        later = next(i for i in range(proof["counter"] + 1, 10**6)
                     if rule.has_suffix(rule.address(rule.seed(entropy, drand, i))))
        proof.update(counter=later, mint=rule.address(rule.seed(entropy, drand, later)))
        code, out = self.run_verifier(proof, seals)
        self.assertEqual(code, 1, out)
        self.assertIn("Smallest n  : FAIL", out)


class FastKeygen(unittest.TestCase):
    def test_matches_rfc8032(self):
        for i in range(40):
            secret = hashlib.sha256(b"fast" + bytes([i])).digest()
            self.assertEqual(rule.fast_secret_to_public(secret), rule.secret_to_public(secret))

    def test_first_suffix_hit(self):
        saved, rule.SUFFIX = rule.SUFFIX, "1"
        try:
            e, d = bytes(32), b"\x07" * 32
            expected = next(n for n in range(10**5) if rule.address(rule.seed(e, d, n)).endswith("1"))
            self.assertEqual(rule.first_suffix_hit(e, d, 0, expected + 1), expected)
            self.assertIsNone(rule.first_suffix_hit(e, d, 0, expected))
        finally:
            rule.SUFFIX = saved


class LaunchChecks(unittest.TestCase):
    MINT = "4zvwRjXUKGfvwnParsHAS3HuSVzV5cA4McphgmoCtajS"

    def tx(self, program, data, accounts):
        return {"transaction": {"message": {"instructions": [
            {"programId": program, "data": rule.b58encode(data), "accounts": accounts}]}}}

    def test_create_v2_detected(self):
        good = self.tx(rule.PUMP_PROGRAM_ID, verify_token.CREATE_V2_DISCRIMINATOR + b"rest", [self.MINT, "x"])
        self.assertTrue(verify_token.has_create_v2(good, self.MINT))
        for bad in (self.tx("11111111111111111111111111111111", verify_token.CREATE_V2_DISCRIMINATOR, [self.MINT]),
                    self.tx(rule.PUMP_PROGRAM_ID, bytes(8), [self.MINT]),
                    self.tx(rule.PUMP_PROGRAM_ID, verify_token.CREATE_V2_DISCRIMINATOR, ["other", self.MINT])):
            self.assertFalse(verify_token.has_create_v2(bad, self.MINT))

    def test_launch_order_from_history(self):
        def entry(sig, slot, memo, err=None):
            return {"signature": sig, "slot": slot, "memo": memo, "err": err}
        L = "[90] x/rule-v1 launch job=J slice={} round=1 n=1 root=r"
        history = [  # newest first, as getSignaturesForAddress returns it
            entry("c", 30, L.format(2)), entry("bad", 25, L.format(2), err={"x": 1}),
            entry("b", 20, L.format(1)), entry("other", 15, "[50] x/rule-v1 launch job=K slice=0"),
            entry("a", 10, L.format(0)), entry("SEAL", 5, "[60] x/rule-v1 seal job=J"),
        ]

        history.insert(1, entry("spam", 28, L.format(7)))  # someone else's tx mentioning the sealer
        create = {"programId": rule.PUMP_PROGRAM_ID, "data": rule.b58encode(verify_token.CREATE_V2_DISCRIMINATOR), "accounts": []}

        class FakeChain:
            def call(self, method, params):
                return history

            def tx(self, sig):
                signer = "S" if sig != "spam" else "attacker"
                return {"transaction": {"message": {"instructions": [create],
                                                    "accountKeys": [{"pubkey": signer, "signer": True}]}}}

        self.assertEqual(verify_token.launch_order(FakeChain(), "S", "J", "SEAL"), [(0, "a"), (1, "b"), (2, "c")])


class FeeRule(unittest.TestCase):
    MAIN = "4zvwRjXUKGfvwnParsHAS3HuSVzV5cA4McphgmoCtajS"
    COIN = "ERkmk5rs8KKD9u2fxoDZUmwwuVc7rT3sSeowGTrQuBit"
    BURNER = "7z6sn1vjKgrQbtkTKLKyjrDQStY3PCQCb2DrbMeyrt3Q"
    SEALS = {"J": {"mainPool": True, "burner": BURNER, "mainToken": MAIN}}

    @staticmethod
    def curve(creator, quote, holder):
        data = bytearray(160)
        data[:8] = verify_token.BONDING_CURVE_DISCRIMINATOR
        data[49:81] = rule.b58decode(creator)
        data[83:115] = rule.b58decode(quote) if quote != "11111111111111111111111111111111" else bytes(32)
        data[124] = 1 if holder else 0
        return bytes(data)

    def test_main_token(self):
        sol = "11111111111111111111111111111111"
        self.assertTrue(verify_token.fee_check(self.curve(self.BURNER, sol, False), self.MAIN, "J", 0, self.SEALS)[0])
        for bad in (self.curve(self.COIN, sol, False), self.curve(self.BURNER, self.COIN, False),
                    self.curve(self.BURNER, sol, True)):
            self.assertFalse(verify_token.fee_check(bad, self.MAIN, "J", 0, self.SEALS)[0])

    def test_paired_holder_coin(self):
        pda = rule.holder_rewards_pda(self.COIN)
        self.assertTrue(verify_token.fee_check(self.curve(pda, self.MAIN, True), self.COIN, "J", 5, self.SEALS)[0])
        sol = "11111111111111111111111111111111"
        for bad in (self.curve(pda, sol, True), self.curve(pda, self.MAIN, False), self.curve(self.BURNER, self.MAIN, True)):
            self.assertFalse(verify_token.fee_check(bad, self.COIN, "J", 5, self.SEALS)[0])
        self.assertFalse(verify_token.fee_check(self.curve(pda, self.MAIN, True), self.COIN, "J", 5, {"J": {}})[0])


class MemoParsing(unittest.TestCase):
    def test_parse(self):
        m = verify_token.parse_memo("shotspad/rule-v1 launch job=abc slice=4 round=9 n=12 root=ff")
        self.assertEqual(m["_kind"], "launch")
        self.assertEqual((m["job"], m["slice"], m["round"], m["n"], m["root"]), ("abc", "4", "9", "12", "ff"))


if __name__ == "__main__":
    unittest.main()
