#!/usr/bin/env python3
"""Find each slice's counter and mint (RULE.md steps 5 and 6).

For slice k of a sealed pool with drand round R published:
    seed = SHA-256(entropy_k || drand_R || n), smallest n >= 0 whose address ends in "shot" (exact case).
The mint is recomputed at launch from the same seed, so no key file is written.
Every result is checked by two independent Ed25519 implementations, solders (Rust)
and the RFC 8032 reference code in verify/rule.py, before it is stored.

Usage:
    .venv/bin/python derive/grind.py JOB_ID [--stock 20] [--workers N] [--once]
    .venv/bin/python derive/grind.py JOB_ID --drand-hex HEX     dry-run pools only, offline tests
"""

from __future__ import annotations

import argparse
import json
import multiprocessing
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from qp import config, db as pooldb  # noqa: E402
import rule  # noqa: E402

CHUNK = 20_000


def scan(task: tuple[bytes, bytes, int, int]) -> int | None:
    """First counter in [start, start + size) whose address ends in SUFFIX, or None."""
    import hashlib

    from solders.keypair import Keypair

    entropy, drand, start, size = task
    prefix = entropy + drand
    for n in range(start, start + size):
        if str(Keypair.from_seed(hashlib.sha256(prefix + n.to_bytes(8, "big")).digest()).pubkey()).endswith(rule.SUFFIX):
            return n
    return None


def find_counter(entropy: bytes, drand: bytes, pool, workers: int) -> int:
    """Smallest counter. Each round completes before the next, so the lowest hit of the first hit round is minimal."""
    start = 0
    while True:
        tasks = [(entropy, drand, start + i * CHUNK, CHUNK) for i in range(workers * 4)]
        hits = [n for n in pool.map(scan, tasks) if n is not None]
        if hits:
            return min(hits)
        start += len(tasks) * CHUNK


def mint_for(entropy: bytes, drand: bytes, counter: int) -> tuple[str, bytes]:
    """Mint address and seed, refusing unless solders and RFC 8032 agree and the suffix matches."""
    from solders.keypair import Keypair

    seed = rule.seed(entropy, drand, counter)
    via_solders = str(Keypair.from_seed(seed).pubkey())
    via_rfc = rule.address(seed)
    if via_solders != via_rfc or not rule.has_suffix(via_rfc):
        raise SystemExit("solders and RFC 8032 disagree, or the suffix does not match. Nothing stored.")
    return via_rfc, seed


def drand_for(job, override: str | None) -> bytes:
    if override:
        if not job["dry_run"]:
            raise SystemExit("--drand-hex is for dry-run pools only; real pools use the published round.")
        return bytes.fromhex(override)
    if not job["merkle_root"] or not job["seal_sig"]:
        raise SystemExit(f"{job['job_id']} is not sealed. Seal first: nothing may be derived before the seal.")
    if not job["drand_randomness"]:
        raise SystemExit(f"drand round {job['drand_round'] or '?'} not fetched yet: seal/seal.py drand {job['job_id']}")
    return bytes.fromhex(job["drand_randomness"])


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("job_id")
    parser.add_argument("--stock", type=int, default=20, help="keep this many ready mints")
    parser.add_argument("--workers", type=int, default=max(1, (os.cpu_count() or 2) - 1))
    parser.add_argument("--once", action="store_true", help="stop when the stock is full instead of waiting")
    parser.add_argument("--drand-hex", help=argparse.SUPPRESS)
    args = parser.parse_args()

    db = pooldb.connect()
    drand = drand_for(pooldb.job(db, args.job_id), args.drand_hex)
    with multiprocessing.Pool(args.workers) as pool:
        while True:
            ready = db.execute("SELECT COUNT(*) FROM slots WHERE job_id = ? AND status = 'ready'",
                               (args.job_id,)).fetchone()[0]
            row = db.execute("SELECT slice_index, bitstrings FROM slots WHERE job_id = ? AND status = 'new' "
                             "ORDER BY slice_index LIMIT 1", (args.job_id,)).fetchone()
            if ready >= args.stock or row is None:
                if args.once:
                    print(f"Stock       : {ready} ready{', pool has no new slices' if row is None else ''}")
                    return
                time.sleep(20)
                continue
            k = row["slice_index"]
            entropy = rule.bits_to_entropy(json.loads(row["bitstrings"]))
            started = time.monotonic()
            counter = find_counter(entropy, drand, pool, args.workers)
            mint, _ = mint_for(entropy, drand, counter)
            db.execute("UPDATE slots SET counter = ?, mint = ?, status = 'ready' "
                       "WHERE job_id = ? AND slice_index = ? AND status = 'new'", (counter, mint, args.job_id, k))
            db.commit()
            print(f"Ready       : slice {k} -> {mint} (n={counter}, {time.monotonic() - started:.0f}s)", flush=True)


if __name__ == "__main__":
    main()
