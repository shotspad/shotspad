#!/usr/bin/env python3
"""Verify a coin from its published proof. Python 3.9+ standard library only.

Offline, from the proof alone:
  1. mint    = Ed25519(SHA-256(entropy_k || drand_R || n)) ends in "shot" and equals the coin's mint
  2. Merkle  : the slice's leaf and path lead to the pool root, which matches seals.json
  3. drand   : R is the round the rule picks from the seal's block time, and randomness = SHA-256(signature)

Online (skipped with --offline), from Solana and drand:
  4. the submit memo names the job and its blockhash before the seal; the seal transaction succeeded, was
     signed by the sealer in seals.json, and its memo names the root
  5. drand serves the same randomness for round R
  6. the launch transaction succeeded, holds pump.fun's create_v2 for this mint, was signed by the mint and
     the sealer, comes after round R, and its memo names the job, slice, round, counter and root
  6b. slice order: in the sealer's history, this pool's launches use slices 0, 1, 2, ... once each, in order
  7. the coin's pump.fun bonding curve has the holder-rewards program address as creator and
     is_holder_reward set: creator fees go to holders, never to a wallet

Not checked here:
  - the drand BLS signature (check the round at https://api.drand.sh/<chain>/public/<R>, or with drand's client)
  - that n is the smallest counter, unless --full (all cores, standard library; minutes per coin)
  - that the bits came from IBM hardware: see the IBM job ID in the proof and docs/AUDITORS.md

Usage:
    python3 verify/verify_token.py proof.json [--offline] [--full] [--rpc URL] [--seals seals.json]
    python3 verify/verify_token.py https://<site>/coins/<MINT>/proof.json
"""

from __future__ import annotations

import argparse
import base64
import multiprocessing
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
CREATOR_OFFSET, QUOTE_MINT_OFFSET, HOLDER_REWARD_OFFSET = 49, 83, 124  # BondingCurve layout, pump IDL (SDK 4.3.1)
SOL_QUOTES = {"11111111111111111111111111111111", "So11111111111111111111111111111111111111112"}
CREATE_V2_DISCRIMINATOR = bytes([214, 144, 76, 236, 95, 139, 49, 180])  # its account 0 is the mint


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


def _scan(task):
    suffix, entropy, drand, start, stop = task
    rule.SUFFIX = suffix  # worker processes may not inherit a changed value
    return rule.first_suffix_hit(entropy, drand, start, stop)


def counter_is_minimal(entropy: bytes, drand: bytes, counter: int) -> bool:
    """No n below the counter gives an address ending in SUFFIX (fast path on all cores; hits re-checked by RFC code)."""
    chunk = 20_000
    tasks = [(rule.SUFFIX, entropy, drand, s, min(s + chunk, counter)) for s in range(0, counter, chunk)]
    if not tasks:
        return True
    with multiprocessing.Pool() as pool:
        for i, hit in enumerate(pool.imap(_scan, tasks)):
            if hit is not None and rule.has_suffix(rule.address(rule.seed(entropy, drand, hit))):
                pool.terminate()
                return False
            if i % 50 == 49:
                print(f"  ... {min((i + 1) * chunk, counter):,} of {counter:,}", file=sys.stderr)
    return True


def main_token_of(seals_all: dict) -> tuple[str | None, str | None]:
    """(main pool job ID, main token mint) from seals.json: the pool marked mainPool, its slice 0."""
    for job_id, entry in seals_all.items():
        if entry.get("mainPool"):
            return job_id, entry.get("mainToken")
    return None, None


def fee_check(curve: bytes | None, mint: str, job_id: str, k: int, seals_all: dict) -> tuple[bool, str]:
    """RULE.md 7-8: the main token's creator is the burner, SOL-paired; every other coin is Holder Rewards
    and paired with the main token."""
    if curve is None or curve[:8] != BONDING_CURVE_DISCRIMINATOR or len(curve) <= HOLDER_REWARD_OFFSET:
        return False, "no pump.fun bonding curve for this mint"
    creator = rule.b58encode(curve[CREATOR_OFFSET:CREATOR_OFFSET + 32])
    quote = rule.b58encode(curve[QUOTE_MINT_OFFSET:QUOTE_MINT_OFFSET + 32])
    holder = curve[HOLDER_REWARD_OFFSET] == 1
    main_job, main_mint = main_token_of(seals_all)
    if job_id == main_job and k == 0:
        burner = seals_all[main_job].get("burner")
        ok = burner is not None and creator == burner and not holder and quote in SOL_QUOTES
        return ok, (f"main token: creator is the burner {burner}, paired with SOL" if ok else
                    f"main token: creator {creator}, quote {quote}, holder rewards {holder}; "
                    f"the rule needs creator = burner {burner}, SOL, no holder rewards")
    pda = rule.holder_rewards_pda(mint)
    if creator != pda or not holder:
        return False, f"creator is {creator}, not the holder-rewards address {pda}"
    if main_mint is None:
        return False, "Holder Rewards, but seals.json names no main token to check the pairing against"
    if quote != main_mint:
        return False, f"Holder Rewards, but paired with {quote}, not the main token {main_mint}"
    return True, f"Holder Rewards (creator is {pda}), paired with the main token {main_mint}"


def has_create_v2(tx: dict, mint: str) -> bool:
    for ix in tx["transaction"]["message"]["instructions"]:
        if ix.get("programId") == rule.PUMP_PROGRAM_ID and isinstance(ix.get("data"), str):
            data = rule.b58decode(ix["data"]) if ix["data"] else b""
            if data[:8] == CREATE_V2_DISCRIMINATOR and ix.get("accounts", [None])[0] == mint:
                return True
    return False


def launch_order(chain: "Chain", sealer: str, job_id: str, seal_sig: str) -> list[tuple[int, str]]:
    """(slice, signature) of every successful launch memo for this job signed by the sealer, oldest first."""
    found, before = [], None
    while True:
        opts = {"limit": 1000, "commitment": "finalized"}
        if before:
            opts["before"] = before
        page = chain.call("getSignaturesForAddress", [sealer, opts])
        for entry in page:
            if entry["signature"] == seal_sig:
                # newest first within a page: (slot, -position) puts the oldest first
                return [(k, s) for k, s, _ in sorted(found, key=lambda e: e[2])]
            memo = parse_memo(entry.get("memo") or "")
            if entry.get("err") is None and memo["_kind"] == "launch" and memo.get("job") == job_id:
                # anyone can mention the sealer: count only launches the sealer signed that create a coin
                tx = chain.tx(entry["signature"])
                created = tx and any(ix.get("programId") == rule.PUMP_PROGRAM_ID and isinstance(ix.get("data"), str)
                                     and rule.b58decode(ix["data"])[:8] == CREATE_V2_DISCRIMINATOR
                                     for ix in tx["transaction"]["message"]["instructions"])
                if created and sealer in tx_signers(tx):
                    found.append((int(memo["slice"]), entry["signature"], (entry["slot"], -len(found))))
        if len(page) < 1000:
            raise RuntimeError("seal transaction not found in the sealer's history")
        before = page[-1]["signature"]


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
        # 4. submit memo and seal transaction
        sealer = seals.get("sealer") if seals else None
        st = chain.tx(seal["signature"])
        if st is None:
            r.check("Seal tx", False, f"{seal['signature']} not found (finalized) on {network}")
        else:
            memo = next((parse_memo(m) for m in tx_memos(st) if parse_memo(m)["_kind"] == "seal"), {})
            r.check("Seal tx", st["meta"]["err"] is None and st["blockTime"] == int(seal["blockTime"])
                    and memo.get("job") == job["id"] and memo.get("root") == root
                    and memo.get("slices") == str(pool["slices"]) and (sealer is None or sealer in tx_signers(st)),
                    f"block time {st['blockTime']}, memo root {memo.get('root')}, sealer {sealer or 'not listed'}")
        if job.get("dryRun"):
            r.line("Submit memo", "none for a dry-run pool")
        elif not job.get("submitMemo"):
            r.check("Submit memo", False, "the proof names no submit memo")
        else:
            sm = chain.tx(job["submitMemo"])
            memo = next((parse_memo(m) for m in tx_memos(sm) if parse_memo(m)["_kind"] == "submit"), {}) if sm else {}
            r.check("Submit memo", sm is not None and sm["meta"]["err"] is None and memo.get("job") == job["id"]
                    and memo.get("blockhash") == job.get("blockhash") and st is not None and sm["slot"] < st["slot"]
                    and (sealer is None or sealer in tx_signers(sm)),
                    f"job {memo.get('job')}, blockhash {memo.get('blockhash')}, before the seal"
                    if sm else f"{job['submitMemo']} not found (finalized) on {network}")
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
                    and has_create_v2(lt, proof["mint"]) and (sealer is None or sealer in tx_signers(lt))
                    and lt["blockTime"] >= rule.drand_round_time(R)
                    and memo.get("job") == job["id"] and memo.get("slice") == str(k) and memo.get("round") == str(R)
                    and memo.get("n") == str(n) and memo.get("root") == root,
                    f"{launch['signature'][:16]}…: create_v2 of this mint, signed by mint and sealer, after round {R}, memo matches"
                    if lt else f"{launch['signature']} not found (finalized) on {network}")
            if sealer:
                try:
                    order = launch_order(chain, sealer, job["id"], seal["signature"])
                    slices_used = [s for s, _ in order]
                    ok = (slices_used == list(range(len(slices_used))) and k < len(order)
                          and order[k][1] == launch["signature"])
                    r.check("Slice order", ok, f"all {len(order)} launches of this pool so far use slices 0..{len(order) - 1} "
                            f"once each, in order; this coin is launch #{k}" if ok else
                            f"the pool's launches use slices {slices_used[:12]}{'…' if len(slices_used) > 12 else ''}")
                except Exception as exc:
                    r.check("Slice order", False, f"could not read the sealer's history: {exc}")
            else:
                r.check("Slice order", False, "seals.json names no sealer")
        # 7. fee mode and pairing on the bonding curve (RULE.md 7-8)
        all_seals = load(args.seals) if os.path.exists(args.seals) else {}
        ok, text = fee_check(chain.account(rule.bonding_curve_pda(proof["mint"])), proof["mint"], job["id"], k, all_seals)
        r.check("Fees", ok, text)

    if r.failed:
        print(f"RESULT      : NO MATCH ({', '.join(r.failed)})")
        return 1
    print(f"RESULT      : MATCH (mint from slice {k} of the sealed pool and drand round {R}"
          f"{'' if args.offline else ', fee mode and pairing on chain'})")
    if not args.full:
        print("NOT CHECKED : that n is the smallest counter. Run again with --full (minutes, all cores).")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
