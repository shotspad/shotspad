"""End-to-end dry run with zero network calls: simulator pool -> seal -> drand -> derive -> proof -> verify MATCH.

The seal and drand values are made up locally (no Solana, no drand). The suffix is shortened to two
characters so grinding takes milliseconds; every other step is the production code.
"""

import contextlib
import hashlib
import importlib.util
import io
import json
import os
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "verify"))

try:
    import qiskit  # noqa: F401
    import solders  # noqa: F401
    HAVE_DEPS = True
except ImportError:
    HAVE_DEPS = False


def load(relpath, name):
    spec = importlib.util.spec_from_file_location(name, os.path.join(ROOT, relpath))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class InProcessPool:
    map = staticmethod(lambda fn, tasks: list(map(fn, tasks)))


@unittest.skipUnless(HAVE_DEPS, "qiskit and solders are needed for the pipeline (pip install -r requirements.txt)")
class DryRunEndToEnd(unittest.TestCase):
    def test_pipeline(self):
        import rule
        import verify_token
        from qp import config, db as pooldb

        pool_mod = load("quantum/pool.py", "qpool")
        seal_mod = load("seal/seal.py", "qseal")
        grind_mod = load("derive/grind.py", "qgrind")
        site_mod = load("site/build.py", "qsite")

        saved = (rule.SUFFIX, config.PRIVATE)
        rule.SUFFIX = "sh"
        with tempfile.TemporaryDirectory() as tmp:
            config.PRIVATE = tmp
            try:
                db = pooldb.connect(os.path.join(tmp, "pool.db"))
                # quantum: simulator job, 5 slices
                from qiskit.primitives import StatevectorSampler
                shots = 16 * 5
                circuit = pool_mod.build_circuit({"rule": config.RULE_TAG, "dry_run": True})
                bits = list(StatevectorSampler().run([circuit], shots=shots).result()[0].data.meas.get_bitstrings())
                db.execute("INSERT INTO jobs (job_id, backend, shots, dry_run, submitted_utc, status) "
                           "VALUES ('dryrun-e2e', 'LOCAL_SIMULATOR_DRY_RUN', ?, 1, ?, 'submitted')", (shots, pooldb.now()))
                self.assertEqual(pool_mod.store(db, "dryrun-e2e", bits), 5)
                # seal: the root as seal.py computes it; block time and drand made up offline
                root = rule.merkle_root(seal_mod.pool_leaves(db, "dryrun-e2e")).hex()
                block_time = 1764786000
                R = rule.drand_round_for_seal(block_time)
                sig = hashlib.sha256(b"offline").digest().hex() + "00" * 16
                randomness = hashlib.sha256(bytes.fromhex(sig)).hexdigest()
                db.execute("UPDATE jobs SET merkle_root = ?, seal_sig = 'OFFLINE', seal_network = 'devnet', "
                           "seal_block_time = ?, drand_round = ?, drand_randomness = ?, drand_signature = ? "
                           "WHERE job_id = 'dryrun-e2e'", (root, block_time, R, randomness, sig))
                # derive: slice 0 with the production search and the two-implementation check
                entropy = rule.bits_to_entropy(json.loads(db.execute(
                    "SELECT bitstrings FROM slots WHERE job_id = 'dryrun-e2e' AND slice_index = 0").fetchone()[0]))
                n = grind_mod.find_counter(entropy, bytes.fromhex(randomness), InProcessPool, 1)
                mint, _ = grind_mod.mint_for(entropy, bytes.fromhex(randomness), n)
                self.assertTrue(mint.endswith("sh"))
                db.execute("UPDATE slots SET counter = ?, mint = ?, status = 'launched', launch_network = 'devnet' "
                           "WHERE job_id = 'dryrun-e2e' AND slice_index = 0", (n, mint))
                db.commit()
                # publish + verify
                proof = site_mod.make_proof(db, "dryrun-e2e", 0)
                self.assertIn(mint, site_mod.page(proof))
                with self.assertRaises(SystemExit):  # unlaunched slices are never published
                    site_mod.make_proof(db, "dryrun-e2e", 1)
                proof_path, seals_path = os.path.join(tmp, "proof.json"), os.path.join(tmp, "seals.json")
                with open(proof_path, "w") as fh:
                    json.dump(proof, fh)
                with open(seals_path, "w") as fh:
                    json.dump({"dryrun-e2e": {"root": root, "slices": 5, "sealTx": "OFFLINE"}}, fh)
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    code = verify_token.main(["v", proof_path, "--offline", "--seals", seals_path])
                self.assertEqual(code, 0, out.getvalue())
                self.assertIn("RESULT      : MATCH", out.getvalue())
            finally:
                rule.SUFFIX, config.PRIVATE = saved


if __name__ == "__main__":
    unittest.main()
