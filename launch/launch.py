#!/usr/bin/env python3
"""Launch the next pool mint on pump.fun from this server: the main token, or a devnet test coin.

Public coins (Holder Rewards, paired with the main token) launch through the launchpad API
(launch/server.cjs), signed by their launcher's wallet. This tool launches:
  --main-token   slice 0 of the main pool (RULE.md 8): SOL-paired, creator = the burner named in the
                 seals file, no Holder Rewards. Afterwards its mint is recorded as mainToken there.
  devnet tests   any next slice of a devnet pool, SOL-paired, plain creator fees.

The next coin of a pool always takes its lowest ready slice (RULE.md: slices in increasing order).
Default is build + simulate only. --send sends: on devnet freely, on mainnet only with
QP_ALLOW_MAINNET=1 and a typed confirmation after the exact simulated cost is shown.

Holder Rewards: always on for mainnet. pump.fun has it disabled on devnet, so devnet runs need
--devnet-without-holder-rewards and the coin is a plain creator-fee coin, labeled as a test.

Usage:
    .venv/bin/python launch/launch.py JOB --main-token --network mainnet --name N --symbol S --uri URI [--payer-pubkey PK]
        simulate (a funded account can stand in as payer while the sealer is empty; nothing is signed by it)
    .venv/bin/python launch/launch.py JOB --main-token --network mainnet --name N --symbol S --uri URI --send
    .venv/bin/python launch/launch.py JOB --network devnet --devnet-without-holder-rewards --name N --symbol S --uri URI --send
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from qp import config, db as pooldb  # noqa: E402
import rule  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
TEST_SEALS = os.path.join(config.PRIVATE, "seals-test.json")
SOL_QUOTES = {"11111111111111111111111111111111", "So11111111111111111111111111111111111111112"}


def seals_path(job) -> str:
    """Real mainnet pools are recorded in the public seals.json, every other pool in private/."""
    return config.SEALS_PATH if job["seal_network"] == "mainnet" and not job["dry_run"] else TEST_SEALS


def read_seals(path: str) -> dict:
    if not os.path.exists(path):
        return {}
    with open(path) as fh:
        return json.load(fh)


def record_main_token(path: str, job_id: str, mint: str, signature: str) -> None:
    seals = read_seals(path)
    entry = seals.get(job_id)
    if not entry or not entry.get("mainPool"):
        raise SystemExit(f"{job_id} is not the main pool in {path}")
    if entry.get("mainToken") not in (None, mint):
        raise SystemExit(f"{path} already names main token {entry['mainToken']}")
    entry.update(mainToken=mint, mainTokenLaunchTx=signature)
    tmp = f"{path}.tmp"
    with open(tmp, "w") as fh:
        json.dump(seals, fh, indent=2)
        fh.write("\n")
    os.replace(tmp, path)


def burner_pubkey(network: str) -> str:
    from solders.keypair import Keypair

    path = os.path.join(config.PRIVATE, f"burner-{network}.json")
    if not os.path.exists(path):
        raise SystemExit(f"no burner wallet {path}: the main pool must be sealed with seal/seal.py seal --main-pool")
    with open(path) as fh:
        return str(Keypair.from_bytes(bytes(json.load(fh))).pubkey())


def launch_memo(job, k: int, n: int) -> str:
    return f"{config.RULE_TAG} launch job={job['job_id']} slice={k} round={job['drand_round']} n={n} root={job['merkle_root']}"


def next_slot(db, job_id: str):
    row = db.execute("SELECT * FROM slots WHERE job_id = ? AND status IN ('new', 'ready', 'reserved') "
                     "ORDER BY slice_index LIMIT 1", (job_id,)).fetchone()
    if row is None:
        raise SystemExit("pool exhausted")
    if row["status"] != "ready":
        raise SystemExit(f"slice {row['slice_index']} is {row['status']}; the next coin must use it (run the grinder)")
    return row


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("job_id")
    ap.add_argument("--network", choices=["devnet", "mainnet"], required=True)
    ap.add_argument("--name", required=True)
    ap.add_argument("--symbol", required=True)
    ap.add_argument("--uri", required=True, help="metadata JSON URI (IPFS)")
    ap.add_argument("--payer-pubkey", help="simulation only: a funded system account to simulate as payer")
    ap.add_argument("--send", action="store_true")
    ap.add_argument("--devnet-without-holder-rewards", action="store_true")
    ap.add_argument("--main-token", action="store_true", help="launch slice 0 of the main pool (RULE.md 8)")
    ap.add_argument("--json", action="store_true", help="print the full builder result")
    args = ap.parse_args()

    if args.main_token and args.devnet_without_holder_rewards:
        raise SystemExit("--main-token and --devnet-without-holder-rewards do not combine")
    if not args.main_token and args.network == "mainnet":
        raise SystemExit("mainnet coins other than the main token launch through the launchpad (launch/server.cjs)")
    if not args.main_token and not args.devnet_without_holder_rewards:
        raise SystemExit("Holder Rewards is disabled on devnet: pass --devnet-without-holder-rewards for a test coin")

    db = pooldb.connect()
    job = pooldb.job(db, args.job_id)
    if not (job["seal_sig"] and job["drand_randomness"]):
        raise SystemExit("the pool must be sealed and its drand round fetched before any launch")
    if args.send:
        if job["seal_network"] != args.network:
            raise SystemExit(f"this pool is sealed on {job['seal_network']}; it cannot launch on {args.network}")
        if args.network == "mainnet" and job["dry_run"]:
            raise SystemExit("dry-run pools never launch on mainnet")
    slot = next_slot(db, args.job_id)
    k, n = slot["slice_index"], slot["counter"]
    seals_file = seals_path(job)
    entry = read_seals(seals_file).get(args.job_id) or {}
    creator = None
    if args.main_token:
        if not entry.get("mainPool"):
            raise SystemExit(f"{args.job_id} is not the main pool ({seals_file})")
        if entry.get("mainToken"):
            raise SystemExit(f"the main token is already launched: {entry['mainToken']}")
        if k != 0:
            raise SystemExit(f"the main token is slice 0, but the next slice is {k}")
        creator = entry.get("burner")
        if not creator or creator != burner_pubkey(job["seal_network"]):
            raise SystemExit("the seals file's burner does not match private/burner wallet; refusing")
    elif entry.get("mainPool") and k == 0:
        raise SystemExit("slice 0 of the main pool is the main token: pass --main-token")
    entropy = rule.bits_to_entropy(json.loads(slot["bitstrings"]))
    seed = rule.seed(entropy, bytes.fromhex(job["drand_randomness"]), n)
    if rule.address(seed) != slot["mint"]:
        raise SystemExit("stored mint does not match the rule; refusing")

    launcher, payer = None, args.payer_pubkey
    wallet = os.path.join(config.PRIVATE, f"sealer-{args.network}.json")
    if args.send or not payer:
        if not os.path.exists(wallet):
            raise SystemExit(f"no {args.network} wallet: seal/seal.py wallet --network {args.network}")
        with open(wallet) as fh:
            launcher = json.load(fh)
        from solders.keypair import Keypair
        payer = str(Keypair.from_bytes(bytes(launcher)).pubkey())
    if args.send and payer != args.payer_pubkey and args.payer_pubkey:
        raise SystemExit("--payer-pubkey is for simulation only; a send is paid by the launcher wallet")
    request = {
        "network": args.network, "rpcUrl": config.RPC[args.network], "seedHex": seed.hex(), "mint": slot["mint"],
        "name": args.name, "symbol": args.symbol, "uri": args.uri, "memo": launch_memo(job, k, n),
        "holderReward": False, "payerPubkey": payer, "send": False,
    }
    if creator:
        request["creator"] = creator

    def build(send: bool, approved_cost: int | None = None) -> dict:
        req = {**request, "send": send}
        if send:  # the secret goes to the builder only for an approved send
            req.update(launcherSecret=launcher, approvedCostLamports=approved_cost)
        proc = subprocess.run(["node", os.path.join(HERE, "build.cjs")], input=json.dumps(req),
                              capture_output=True, text=True, cwd=HERE, timeout=300)
        out = json.loads(proc.stdout or "{}")
        if "fatal" in out or proc.returncode:
            raise SystemExit(f"builder: {out.get('fatal', 'failed')}")
        return out

    sim = build(False)
    if args.json:
        print(json.dumps(sim, indent=2))
    print(f"Coin        : slice {k} -> {slot['mint']} (n={n}) on {args.network}, payer {sim['payer']}")
    print(f"Memo        : {request['memo']}")
    print(f"Simulation  : {'OK' if not sim['simulation']['err'] else 'FAILED ' + json.dumps(sim['simulation']['err'])}, "
          f"{sim['simulation']['unitsConsumed']} CU, {sim['txBytes']} bytes")
    if sim["simulation"]["err"]:
        for line in (sim["simulation"]["logs"] or [])[-12:]:
            print(f"   {line}")
        raise SystemExit(1)
    cost = sim["costLamports"]
    print(f"Cost        : fee {sim['feeLamports']} lamports; total incl. rent "
          f"{cost} lamports ({cost / 1e9:.6f} SOL)" if cost is not None else "Cost        : unknown")
    curve = sim["curve"] or {}
    print(f"Fees        : creator fees to {curve.get('creator')}, quote {curve.get('quoteMint')}, "
          f"Holder Rewards {'on' if curve.get('isHolderReward') else 'off'}")
    if args.main_token:
        ok = curve.get("creator") == creator and not curve.get("isHolderReward") and curve.get("quoteMint") in SOL_QUOTES
        print(f"Main token  : {'OK: SOL-paired, creator = burner ' + creator if ok else 'MISMATCH'}")
        if not ok:
            raise SystemExit("simulated curve is not the main token's (burner creator, SOL, no Holder Rewards); refusing")
    if not args.send:
        print("Not sent    : simulation only")
        return

    if args.network == "mainnet":
        if os.environ.get("QP_ALLOW_MAINNET") != "1":
            raise SystemExit("Mainnet is off. Set QP_ALLOW_MAINNET=1 only with the owner's go.")
        if input(f"Send this mainnet launch for {cost / 1e9:.6f} SOL? Type SEND: ").strip() != "SEND":
            raise SystemExit("Not sent.")
    db.execute("UPDATE slots SET status = 'reserved', name = ?, symbol = ?, uri = ? WHERE job_id = ? AND slice_index = ? "
               "AND status = 'ready'", (args.name, args.symbol, args.uri, args.job_id, k))
    db.commit()
    sent = build(True, cost)
    if not sent.get("signature") or sent.get("sendErr"):
        raise SystemExit(f"not landed: {sent.get('sendErr')} {sent.get('signature')} (slice {k} stays reserved; check it)")
    db.execute("UPDATE slots SET status = 'launched', launch_sig = ?, launch_network = ?, launched_utc = ? "
               "WHERE job_id = ? AND slice_index = ?", (sent["signature"], args.network, pooldb.now(), args.job_id, k))
    db.commit()
    if args.main_token:
        record_main_token(seals_file, args.job_id, slot["mint"], sent["signature"])
        print(f"Main token  : recorded in {seals_file} (commit it with the proof)")
    print(f"Launched    : {sent['signature']} (finalized). Publish the proof: site/build.py {args.job_id} {k}")


if __name__ == "__main__":
    main()
