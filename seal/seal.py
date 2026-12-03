#!/usr/bin/env python3
"""Memo transactions that fix a pool in time, and the pool's drand round.

    submit JOB    memo "<rule> submit job=… backend=… shots=… blockhash=…", sent right after IBM returns the job ID
    seal JOB      memo "<rule> seal job=… slices=… root=…", before any coin uses the pool; picks drand round R
    drand JOB     wait for round R, fetch it from drand, check randomness = SHA-256(signature), store it
    wallet        show (or create) the sealer wallet of a network and its balance; --airdrop on devnet

Devnet by default. Mainnet needs QP_ALLOW_MAINNET=1 and a typed confirmation after the exact cost
is shown. Simulator (dry-run) pools are never sealed on mainnet. A mainnet seal of a real pool is
recorded in seals.json (public); devnet and dry-run seals go to private/seals-test.json.

Usage:
    .venv/bin/python seal/seal.py wallet --network devnet [--airdrop]
    .venv/bin/python seal/seal.py submit JOB --network devnet
    .venv/bin/python seal/seal.py seal JOB --network devnet
    .venv/bin/python seal/seal.py drand JOB
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import sys
import time
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from qp import config, db as pooldb, rpc  # noqa: E402
import rule  # noqa: E402

MEMO_PROGRAM = "MemoSq4gqABAXKb96qnH8TysNcWxMyWCqXgDLGmfcHr"
TEST_SEALS = os.path.join(config.PRIVATE, "seals-test.json")
SIGNATURE_FEE = 5000  # lamports per signature, no priority fee


def wallet_path(network: str) -> str:
    """'devnet' / 'mainnet' is the sealer; 'burner-<network>' is the main token's creator."""
    name = network if network.startswith("burner-") else f"sealer-{network}"
    return os.path.join(config.PRIVATE, f"{name}.json")


def load_wallet(network: str, create: bool = False):
    from solders.keypair import Keypair

    path = wallet_path(network)
    if not os.path.exists(path):
        if not create:
            raise SystemExit(f"No {network} sealer wallet yet: seal/seal.py wallet --network {network}")
        config.write_private(path, json.dumps(list(bytes(Keypair()))))
    with open(path) as fh:
        return Keypair.from_bytes(bytes(json.load(fh)))


def balance(network: str, pubkey: str) -> int:
    return rpc.call(network, "getBalance", [pubkey, {"commitment": "confirmed"}])["value"]


def guard_mainnet(network: str, what: str) -> None:
    """Never spend mainnet funds without an explicit, typed go."""
    if network != "mainnet":
        return
    if os.environ.get("QP_ALLOW_MAINNET") != "1":
        raise SystemExit("Mainnet is off. Set QP_ALLOW_MAINNET=1 only with the owner's go.")
    print(f"MAINNET     : {what}")
    print(f"Cost        : {SIGNATURE_FEE} lamports ({SIGNATURE_FEE / 1e9:.6f} SOL), one signature, no priority fee")
    if input("Type SEND to send it: ").strip() != "SEND":
        raise SystemExit("Not sent.")


def send_memo(network: str, text: str) -> tuple[str, int]:
    """Send one memo signed by the sealer; wait until finalized; return (signature, block time)."""
    from solders.hash import Hash
    from solders.instruction import AccountMeta, Instruction
    from solders.message import Message
    from solders.pubkey import Pubkey
    from solders.transaction import Transaction

    if len(text.encode()) > 500:
        raise SystemExit("memo too long")
    payer = load_wallet(network)
    guard_mainnet(network, f'memo "{text}" from {payer.pubkey()}')
    memo = Instruction(Pubkey.from_string(MEMO_PROGRAM), text.encode(), [AccountMeta(payer.pubkey(), True, False)])
    blockhash, _ = rpc.latest_blockhash(network)
    tx = Transaction([payer], Message([memo], payer.pubkey()), Hash.from_string(blockhash))
    sim = rpc.call(network, "simulateTransaction",
                   [base64.b64encode(bytes(tx)).decode(), {"encoding": "base64", "commitment": "confirmed"}])
    if sim["value"]["err"]:
        raise SystemExit(f"simulation failed: {sim['value']['err']} {sim['value'].get('logs')}")
    sig = rpc.call(network, "sendTransaction", [base64.b64encode(bytes(tx)).decode(),
                                                {"encoding": "base64", "preflightCommitment": "confirmed"}])
    print(f"Sent        : {sig} ({network}), waiting for finalization")
    for _ in range(120):
        time.sleep(2)
        got = rpc.call(network, "getTransaction", [sig, {"commitment": "finalized", "encoding": "json",
                                                         "maxSupportedTransactionVersion": 0}])
        if got:
            if got["meta"]["err"]:
                raise SystemExit(f"{sig} failed on chain: {got['meta']['err']}")
            return sig, got["blockTime"]
    raise SystemExit(f"{sig} not finalized after 4 minutes; check it and rerun")


def cmd_wallet(args) -> None:
    kp = load_wallet(args.network, create=True)
    pub = str(kp.pubkey())
    if args.airdrop:
        if args.network != "devnet":
            raise SystemExit("airdrops exist on devnet only")
        sig = rpc.call("devnet", "requestAirdrop", [pub, 1_000_000_000])
        print(f"Airdrop     : {sig}")
        time.sleep(15)
    print(f"Sealer      : {pub} ({args.network}), balance {balance(args.network, pub) / 1e9} SOL")


def cmd_submit(args) -> None:
    db = pooldb.connect()
    job = pooldb.job(db, args.job_id)
    if job["submit_memo"]:
        raise SystemExit(f"already recorded: {job['submit_memo']} ({job['submit_memo_network']})")
    if job["dry_run"] and args.network == "mainnet":
        raise SystemExit("dry-run pools never go to mainnet")
    text = (f"{config.RULE_TAG} submit job={job['job_id']} backend={job['backend']} shots={job['shots']}"
            f" blockhash={job['blockhash'] or '-'}")
    sig, _ = send_memo(args.network, text)
    db.execute("UPDATE jobs SET submit_memo = ?, submit_memo_network = ? WHERE job_id = ?", (sig, args.network, job["job_id"]))
    db.commit()
    print(f"Submit memo : {sig}")


def pool_leaves(db, job_id: str) -> list[bytes]:
    rows = db.execute("SELECT slice_index, bitstrings FROM slots WHERE job_id = ? ORDER BY slice_index", (job_id,)).fetchall()
    if [r["slice_index"] for r in rows] != list(range(len(rows))) or not rows:
        raise SystemExit(f"{job_id} does not hold consecutive slices from 0")
    return [rule.leaf_hash(rule.bits_to_entropy(json.loads(r["bitstrings"]))) for r in rows]


def record_seal(path: str, job, root: str, slices: int, sig: str, block_time: int, sealer: str, network: str,
                burner: str | None = None) -> None:
    seals = {}
    if os.path.exists(path):
        with open(path) as fh:
            seals = json.load(fh)
    if job["job_id"] in seals:
        raise SystemExit(f"{job['job_id']} is already in {path}")
    seals[job["job_id"]] = {"backend": job["backend"], "shots": job["shots"], "slices": slices, "root": root,
                            "network": network, "sealTx": sig, "blockTime": block_time, "sealer": sealer,
                            "drandRound": rule.drand_round_for_seal(block_time), "dryRun": bool(job["dry_run"])}
    if burner:  # RULE.md 8: slice 0 of this pool is the main token; its creator is the burner
        if any(entry.get("mainPool") for entry in seals.values()):
            raise SystemExit("a main pool is already recorded")
        seals[job["job_id"]].update(mainPool=True, burner=burner, mainToken=None)
    tmp = f"{path}.tmp"
    with open(tmp, "w") as fh:
        json.dump(seals, fh, indent=2)
        fh.write("\n")
    os.replace(tmp, path)


def cmd_seal(args) -> None:
    db = pooldb.connect()
    job = pooldb.job(db, args.job_id)
    if job["status"] != "stored":
        raise SystemExit(f"{args.job_id} is {job['status']}; only a stored job can be sealed")
    if job["seal_sig"]:
        raise SystemExit(f"already sealed: {job['seal_sig']} ({job['seal_network']})")
    if job["dry_run"] and args.network == "mainnet":
        raise SystemExit("dry-run pools never go to mainnet")
    if not job["submit_memo"] and not job["dry_run"]:
        raise SystemExit("send the submit memo first: seal/seal.py submit")
    if db.execute("SELECT 1 FROM slots WHERE job_id = ? AND status != 'new'", (args.job_id,)).fetchone():
        raise SystemExit("slices were already derived from this pool; a pool must be sealed before any use")
    burner = None
    if args.main_pool:
        seals_path = config.SEALS_PATH if args.network == "mainnet" and not job["dry_run"] else TEST_SEALS
        if os.path.exists(seals_path):
            with open(seals_path) as fh:
                if any(e.get("mainPool") for e in json.load(fh).values()):
                    raise SystemExit("a main pool is already recorded")
        burner = str(load_wallet(f"burner-{args.network}", create=True).pubkey())
        print(f"Burner      : {burner} (creator of the main token, slice 0 of this pool)")
    leaves = pool_leaves(db, args.job_id)
    root = rule.merkle_root(leaves).hex()
    text = f"{config.RULE_TAG} seal job={job['job_id']} slices={len(leaves)} root={root}"
    sig, block_time = send_memo(args.network, text)
    R = rule.drand_round_for_seal(block_time)
    db.execute("UPDATE jobs SET merkle_root = ?, seal_sig = ?, seal_network = ?, seal_block_time = ?, drand_round = ? "
               "WHERE job_id = ?", (root, sig, args.network, block_time, R, job["job_id"]))
    db.commit()
    public = args.network == "mainnet" and not job["dry_run"]
    record_seal(config.SEALS_PATH if public else TEST_SEALS, job, root, len(leaves), sig, block_time,
                str(load_wallet(args.network).pubkey()), args.network, burner)
    print(f"Sealed      : root {root}, {len(leaves)} slices, block time {block_time}")
    print(f"drand round : {R}, published at {time.strftime('%H:%M:%S', time.gmtime(rule.drand_round_time(R)))} UTC"
          f" -> then: seal/seal.py drand {job['job_id']}")


def cmd_drand(args) -> None:
    db = pooldb.connect()
    job = pooldb.job(db, args.job_id)
    if not job["drand_round"]:
        raise SystemExit("seal the pool first")
    if job["drand_randomness"]:
        print(f"drand round {job['drand_round']}: {job['drand_randomness']} (already stored)")
        return
    R = job["drand_round"]
    wait = rule.drand_round_time(R) - time.time()
    if wait > 0:
        print(f"Waiting     : {wait:.0f}s for round {R}")
        time.sleep(wait + 2)
    url = f"https://api.drand.sh/{rule.DRAND_CHAIN_HASH}/public/{R}"
    req = urllib.request.Request(url, headers={"user-agent": "seal"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        beacon = json.load(resp)
    if beacon.get("round") != R or not rule.drand_randomness_ok(beacon["signature"], beacon["randomness"]):
        raise SystemExit(f"drand returned an inconsistent beacon for round {R}")
    db.execute("UPDATE jobs SET drand_randomness = ?, drand_signature = ? WHERE job_id = ?",
               (beacon["randomness"], beacon["signature"], job["job_id"]))
    db.commit()
    print(f"drand round : {R} randomness {beacon['randomness']}. Next: derive/grind.py {job['job_id']}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    w = sub.add_parser("wallet")
    w.add_argument("--network", choices=["devnet", "mainnet"], default="devnet")
    w.add_argument("--airdrop", action="store_true")
    for name in ("submit", "seal"):
        p = sub.add_parser(name)
        p.add_argument("job_id")
        p.add_argument("--network", choices=["devnet", "mainnet"], default="devnet")
        if name == "seal":
            p.add_argument("--main-pool", action="store_true", help="slice 0 of this pool is the main token (RULE.md 8)")
    sub.add_parser("drand").add_argument("job_id")
    args = parser.parse_args()
    {"wallet": cmd_wallet, "submit": cmd_submit, "seal": cmd_seal, "drand": cmd_drand}[args.command](args)


if __name__ == "__main__":
    main()
