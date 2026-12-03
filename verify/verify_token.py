#!/usr/bin/env python3
"""Verify a coin from its published proof. Python 3.9+ standard library only.

Offline, from the proof alone:
  1. mint    = Ed25519(SHA-256(entropy_k || drand_R || n)) ends in "shot" and equals the coin's mint
  2. Merkle  : the slice's leaf and path lead to the pool root, which matches seals.json
  3. drand   : R is the round the rule picks from the seal's block time, and randomness = SHA-256(signature)

Online (skipped with --offline), from Solana and drand:
  4. the seal transaction exists, succeeded, was signed by the sealer in seals.json, and its memo names the root
  5. drand serves the same randomness for round R
  6. the launch transaction succeeded, was signed by the mint, comes after round R, and its memo names
     the job, slice, round, counter and root
  7. the coin's pump.fun bonding curve has the holder-rewards program address as creator and
     is_holder_reward set: creator fees go to holders, never to a wallet

Not checked here:
  - the drand BLS signature (check the round at https://api.drand.sh/<chain>/public/<R>, or with drand's client)
  - that n is the smallest counter: add --full (pure Python, slow) or re-run derive/grind.py
  - that the bits came from IBM hardware: see the IBM job ID in the proof and docs/AUDITORS.md

Usage:
    python3 verify/verify_token.py proof.json [--offline] [--full] [--rpc URL] [--seals seals.json]
    python3 verify/verify_token.py https://<site>/coins/<MINT>/proof.json
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import sys
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import rule  # noqa: E402

DRAND_URLS = ("https://api.drand.sh", "https://drand.cloudflare.com")
RPC_DEFAULT = {"mainnet": "https://api.mainnet-beta.solana.com", "devnet": "https://api.devnet.solana.com"}
BONDING_CURVE_DISCRIMINATOR = bytes([23, 183, 248, 55, 96, 216, 172, 96])
CREATOR_OFFSET, HOLDER_REWARD_OFFSET = 49, 124  # BondingCurve layout, pump IDL (SDK 4.3.1)


def fetch_json(url: str, body: dict | None = None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data, {"content-type": "application/json", "user-agent": "verify_token"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.load(resp)


def load(source: str) -> dict:
    if source.startswith("https://"):
        return fetch_json(source)
    with open(source) as fh:
        return json.load(fh)


def parse_memo(text: str) -> dict:
    """Memos are '<rule tag> <kind> key=value ...'."""
    words = text.split()
    fields = dict(w.split("=", 1) for w in words if "=" in w)
    fields["_kind"] = next((w for w in words if w in ("submit", "seal", "launch")), None)
    return fields


class Chain:
    def __init__(self, url: str):
        self.url = url

    def call(self, method: str, params: list):
        out = fetch_json(self.url, {"jsonrpc": "2.0", "id": 1, "method": method, "params": params})
        if "error" in out:
            raise RuntimeError(f"{method}: {out['error'].get('message')}")
        return out["result"]

    def tx(self, sig: str) -> dict | None:
        return self.call("getTransaction", [sig, {"encoding": "jsonParsed", "commitment": "finalized",
                                                  "maxSupportedTransactionVersion": 0}])

    def account(self, addr: str) -> bytes | None:
        value = self.call("getAccountInfo", [addr, {"encoding": "base64", "commitment": "finalized"}])["value"]
        return base64.b64decode(value["data"][0]) if value else None


def tx_memos(tx: dict) -> list[str]:
    return [ix["parsed"] for ix in tx["transaction"]["message"]["instructions"]
            if ix.get("program") == "spl-memo" and isinstance(ix.get("parsed"), str)]


def tx_signers(tx: dict) -> set[str]:
    return {k["pubkey"] for k in tx["transaction"]["message"]["accountKeys"] if k.get("signer")}


class Report:
    def __init__(self):
        self.failed: list[str] = []

    def line(self, label: str, text: str) -> None:
        print(f"{label:<12}: {text}")

    def check(self, name: str, ok: bool, text: str) -> bool:
        self.line(name, f"{'ok' if ok else 'FAIL'}  {text}")
        if not ok:
            self.failed.append(name)
        return ok


def counter_is_minimal(entropy: bytes, drand: bytes, counter: int) -> bool:
    for n in range(counter):
        if n and n % 100_000 == 0:
            print(f"  ... {n:,} of {counter:,}", file=sys.stderr)
        if rule.has_suffix(rule.address(rule.seed(entropy, drand, n))):
            return False
    return True


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description="Verify a coin's proof.")
    ap.add_argument("proof")
    ap.add_argument("--offline", action="store_true", help="no Solana or drand requests")
    ap.add_argument("--full", action="store_true", help="also prove n is the smallest counter (slow)")
    ap.add_argument("--rpc", help="Solana RPC URL (default: the public endpoint of the proof's network)")
    ap.add_argument("--seals", default=os.path.join(os.path.dirname(HERE), "seals.json"))
    args = ap.parse_args(argv[1:])

    proof = load(args.proof)
    r = Report()
    job, pool, drand, launch = proof["job"], proof["pool"], proof["drand"], proof.get("launch") or {}
    seal = proof["seal"]
    network = seal.get("network", "mainnet")
    k, n, R = int(proof["slice"]), int(proof["counter"]), int(drand["round"])

    r.line("Rule", proof.get("rule", "?"))
    r.line("IBM job", f"{job['id']} on {job['backend']}, {job['shots']} shots, slice {k} of {pool['slices']}")
    if job.get("dryRun"):
        r.line("WARNING", "DRY RUN pool from a local simulator, not quantum hardware")
    if network != "mainnet":
        r.line("WARNING", f"{network} proof: a test, not a mainnet coin")

    # 1. mint
    entropy = rule.bits_to_entropy(proof["bitstrings"])
    drand_bytes = bytes.fromhex(drand["randomness"])
    derived = rule.address(rule.seed(entropy, drand_bytes, n))
    r.check("Mint", derived == proof["mint"] and rule.has_suffix(derived),
            f"{derived} from slice {k}, drand round {R}, n={n} (claimed {proof['mint']})")
    if args.full:
        r.check("Smallest n", counter_is_minimal(entropy, drand_bytes, n), f"no counter below {n} ends in {rule.SUFFIX}")

    # 2. Merkle path and seals.json
    path = [bytes.fromhex(h) for h in pool["path"]]
    fits = 0 <= k < int(pool["slices"]) and len(path) == (int(pool["slices"]) - 1).bit_length()
    root = rule.root_from_path(rule.leaf_hash(entropy), k, path).hex() if fits else None
    r.check("Merkle", root is not None and root == pool["root"], f"path leads to {root}")
    seals = load(args.seals).get(job["id"]) if os.path.exists(args.seals) else None
    if seals is None:
        r.check("seals.json", False, f"job {job['id']} is not in {args.seals}")
    else:
        r.check("seals.json", seals["root"] == root and int(seals["slices"]) == int(pool["slices"])
                and seals["sealTx"] == seal["signature"], f"root {seals['root']}, seal tx {seals['sealTx']}")

    # 3. drand round rule and randomness
    expected_round = rule.drand_round_for_seal(int(seal["blockTime"]))
    r.check("drand round", R == expected_round,
            f"{R}; the rule gives {expected_round} for seal block time {seal['blockTime']} + {rule.DRAND_DELAY} s")
    r.check("drand value", rule.drand_randomness_ok(drand["signature"], drand["randomness"]),
            "randomness = SHA-256(signature) (BLS signature itself not checked)")

    if args.offline:
        r.line("Online", "skipped (--offline): seal, drand, launch and Holder Rewards not checked on chain")
    else:
        chain = Chain(args.rpc or RPC_DEFAULT[network])
        # 4. seal transaction
        st = chain.tx(seal["signature"])
        if st is None:
            r.check("Seal tx", False, f"{seal['signature']} not found (finalized) on {network}")
        else:
            memo = next((parse_memo(m) for m in tx_memos(st) if parse_memo(m)["_kind"] == "seal"), {})
            sealer = seals.get("sealer") if seals else None
            r.check("Seal tx", st["meta"]["err"] is None and st["blockTime"] == int(seal["blockTime"])
                    and memo.get("job") == job["id"] and memo.get("root") == root
                    and memo.get("slices") == str(pool["slices"]) and (sealer is None or sealer in tx_signers(st)),
                    f"block time {st['blockTime']}, memo root {memo.get('root')}, sealer {sealer or 'not listed'}")
        # 5. drand from its relays
        served = None
        for base in DRAND_URLS:
            try:
                served = fetch_json(f"{base}/{rule.DRAND_CHAIN_HASH}/public/{R}")
                break
            except Exception:
                continue
        r.check("drand relay", served is not None and served.get("randomness") == drand["randomness"]
                and served.get("signature") == drand["signature"],
                f"round {R} as served by drand" if served else "no drand relay reachable")
        # 6. launch transaction
        if not launch.get("signature"):
            r.check("Launch tx", False, "the proof names no launch transaction")
        else:
            lt = chain.tx(launch["signature"])
            memo = next((parse_memo(m) for m in tx_memos(lt) if parse_memo(m)["_kind"] == "launch"), {}) if lt else {}
            r.check("Launch tx", lt is not None and lt["meta"]["err"] is None and proof["mint"] in tx_signers(lt)
                    and lt["blockTime"] >= rule.drand_round_time(R)
                    and memo.get("job") == job["id"] and memo.get("slice") == str(k) and memo.get("round") == str(R)
                    and memo.get("n") == str(n) and memo.get("root") == root,
                    f"{launch['signature'][:16]}…, signed by the mint, after round {R}, memo matches"
                    if lt else f"{launch['signature']} not found (finalized) on {network}")
        # 7. Holder Rewards on the bonding curve
        curve = chain.account(rule.bonding_curve_pda(proof["mint"]))
        pda = rule.holder_rewards_pda(proof["mint"])
        if curve is None or curve[:8] != BONDING_CURVE_DISCRIMINATOR or len(curve) <= HOLDER_REWARD_OFFSET:
            r.check("Fees", False, "no pump.fun bonding curve for this mint")
        else:
            creator = rule.b58encode(curve[CREATOR_OFFSET:CREATOR_OFFSET + 32])
            r.check("Fees", creator == pda and curve[HOLDER_REWARD_OFFSET] == 1,
                    "Holder Rewards: creator is the holder-rewards address " + pda if creator == pda
                    else f"creator is {creator}, not the holder-rewards address {pda}")

    if r.failed:
        print(f"RESULT      : NO MATCH ({', '.join(r.failed)})")
        return 1
    print(f"RESULT      : MATCH (mint from slice {k} of the sealed pool and drand round {R}"
          f"{'' if args.offline else ', Holder Rewards on chain'})")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
