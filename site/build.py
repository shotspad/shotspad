#!/usr/bin/env python3
"""Publish a coin's proof: site/coins/<MINT>/proof.json + index.html, and the site index.

Only launched coins are published (RULE.md: a slice is revealed only after its create
transaction is confirmed). Real mainnet coins go to site/coins/ (public, committed); dry-run
and devnet coins go to private/site-test/ and are never committed.

Usage:
    .venv/bin/python site/build.py JOB_ID SLICE
    .venv/bin/python site/build.py --index
"""

from __future__ import annotations

import argparse
import html
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from qp import config, db as pooldb  # noqa: E402
import rule  # noqa: E402

PUBLIC_DIR = os.path.join(config.ROOT, "site", "coins")
TEST_DIR = os.path.join(config.PRIVATE, "site-test", "coins")


def make_proof(db, job_id: str, k: int, allow_unlaunched: bool = False) -> dict:
    job = pooldb.job(db, job_id)
    slot = db.execute("SELECT * FROM slots WHERE job_id = ? AND slice_index = ?", (job_id, k)).fetchone()
    if slot is None:
        raise SystemExit(f"no slice {k} in {job_id}")
    if slot["status"] != "launched" and not (allow_unlaunched and job["dry_run"]):
        raise SystemExit(f"slice {k} is {slot['status']}: a slice is published only after its launch is confirmed")
    rows = db.execute("SELECT bitstrings FROM slots WHERE job_id = ? ORDER BY slice_index", (job_id,)).fetchall()
    leaves = [rule.leaf_hash(rule.bits_to_entropy(json.loads(r["bitstrings"]))) for r in rows]
    if rule.merkle_root(leaves).hex() != job["merkle_root"]:
        raise SystemExit("pool no longer matches its sealed root; refusing")
    return {
        "rule": config.RULE_TAG,
        "mint": slot["mint"], "counter": slot["counter"], "slice": k,
        "bitstrings": json.loads(slot["bitstrings"]),
        "name": slot["name"], "symbol": slot["symbol"],
        "job": {"id": job_id, "backend": job["backend"], "shots": job["shots"], "dryRun": bool(job["dry_run"]),
                "blockhash": job["blockhash"], "submitMemo": job["submit_memo"]},
        "pool": {"slices": len(leaves), "root": job["merkle_root"],
                 "path": [h.hex() for h in rule.merkle_path(leaves, k)]},
        "seal": {"network": job["seal_network"], "signature": job["seal_sig"], "blockTime": job["seal_block_time"]},
        "drand": {"chain": rule.DRAND_CHAIN_HASH, "round": job["drand_round"],
                  "randomness": job["drand_randomness"], "signature": job["drand_signature"]},
        "launch": {"network": slot["launch_network"], "signature": slot["launch_sig"], "at": slot["launched_utc"]},
        "fees": "holder-rewards" if slot["launch_network"] == "mainnet" else "creator (devnet test: Holder Rewards is off on devnet)",
    }


def explorer(kind: str, value: str | None, network: str | None) -> str:
    if not value:
        return "<span class=dim>none</span>"
    suffix = "" if network == "mainnet" else f"?cluster={network or 'devnet'}"
    return f'<a href="https://solscan.io/{kind}/{html.escape(value)}{suffix}">{html.escape(value[:20])}…</a>'


STYLE = """
:root{--bg:#06050f;--card:#100e1d;--line:rgba(255,255,255,.1);--dim:rgba(255,255,255,.58);--violet:#7c5cff;
--magenta:#d94fd0;--amber:#ffb020;--r:1rem}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:#fff;font:15px/1.55 ui-sans-serif,system-ui,
-apple-system,"Segoe UI",sans-serif}main{max-width:880px;margin:0 auto;padding:40px 20px 80px}
h1{font-size:28px;margin:0 0 4px}h2{font-size:15px;margin:32px 0 10px;color:var(--dim);font-weight:600}
.mark{background:linear-gradient(90deg,var(--violet),var(--magenta),var(--amber));-webkit-background-clip:text;
background-clip:text;color:transparent}.card{background:var(--card);border:1px solid var(--line);border-radius:var(--r);
padding:18px 20px}table{width:100%;border-collapse:collapse}td{padding:7px 0;border-bottom:1px solid var(--line);
vertical-align:top}td:first-child{color:var(--dim);width:190px}tr:last-child td{border:0}
code,pre,.mono{font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:13px}a{color:#b9a8ff}
.mint{font-size:15px;word-break:break-all}.mint b{color:var(--amber)}.bits{display:grid;
grid-template-columns:repeat(4,auto);gap:4px 18px;justify-content:start}pre{background:#0b0a16;border:1px solid
var(--line);border-radius:12px;padding:14px;overflow:auto;margin:0}.dim{color:var(--dim)}.warn{border-color:var(--amber);
color:var(--amber)}.ok{color:var(--amber);font-weight:600}footer{margin-top:40px;color:var(--dim);font-size:13px}
"""


def page(proof: dict) -> str:
    e = html.escape
    net = proof["launch"]["network"] or proof["seal"]["network"]
    mint = proof["mint"]
    mint_html = f"{e(mint[:-len(rule.SUFFIX)])}<b>{e(mint[-len(rule.SUFFIX):])}</b>"
    bits = "".join(f"<span>{e(b)}</span>" for b in proof["bitstrings"])
    path = "\n".join(proof["pool"]["path"]) or "(single-slice pool: the leaf is the root)"
    proof_url = f"{config.PROJECT.get('siteUrl') or '<site>'}/coins/{mint}/proof.json"
    repo = config.PROJECT.get("repoUrl") or "<repo>"
    warn = ""
    if proof["job"]["dryRun"] or net != "mainnet":
        warn = (f'<div class="card warn">Test coin ({e(net)}{", local simulator bits" if proof["job"]["dryRun"] else ""}).'
                " Not a mainnet launch.</div>")
    holder = proof["fees"] == "holder-rewards"
    return f"""<!doctype html><html lang=en><head><meta charset=utf-8><meta name=viewport content="width=device-width,initial-scale=1">
<title>{e(proof.get('symbol') or 'Coin')} proof · {e(config.NAME)}</title><style>{STYLE}</style></head><body><main>
<p class=dim><a href="../../index.html">{e(config.NAME)}</a> / proof</p>
<h1>{e(proof.get('name') or 'Coin')} <span class=dim>{e(proof.get('symbol') or '')}</span></h1>
<p class="mono mint">{mint_html}</p>
<p>The mint address was derived from IBM quantum hardware output and a drand beacon round, by a rule published before
the bits existed. It is an ordinary Solana token: the quantum part is where the address's randomness came from.
{'Zero creator fees: the coin was created in pump.fun Holder Rewards mode.' if holder else ''}</p>
{warn}
<h2>Record</h2><div class=card><table>
<tr><td>IBM job</td><td class=mono>{e(proof['job']['id'])} on {e(proof['job']['backend'])}, {proof['job']['shots']} shots</td></tr>
<tr><td>Slice</td><td class=mono>{proof['slice']} of {proof['pool']['slices']}</td></tr>
<tr><td>Counter n</td><td class=mono>{proof['counter']}</td></tr>
<tr><td>drand round</td><td class=mono><a href="https://api.drand.sh/{rule.DRAND_CHAIN_HASH}/public/{proof['drand']['round']}">{proof['drand']['round']}</a> (quicknet)</td></tr>
<tr><td>drand randomness</td><td class=mono>{e(proof['drand']['randomness'])}</td></tr>
<tr><td>Pool root</td><td class=mono>{e(proof['pool']['root'])}</td></tr>
<tr><td>Job submit memo</td><td class=mono>{explorer('tx', proof['job']['submitMemo'], proof['seal']['network'])}</td></tr>
<tr><td>Seal memo</td><td class=mono>{explorer('tx', proof['seal']['signature'], proof['seal']['network'])}</td></tr>
<tr><td>Launch transaction</td><td class=mono>{explorer('tx', proof['launch']['signature'], net)}</td></tr>
<tr><td>Fee mode</td><td>{'<span class=ok>Holder Rewards</span>: creator = holder-rewards address ' + e(rule.holder_rewards_pda(mint)) if holder else e(proof['fees'])}</td></tr>
</table></div>
<h2>The 256 bits (16 shots × 16 qubits, in shot order)</h2><div class="card mono bits">{bits}</div>
<h2>Merkle path (leaf to root)</h2><pre>{e(path)}</pre>
<h2>Verify it yourself</h2>
<pre>git clone {e(repo)} && cd {e(repo.rstrip('/').split('/')[-1])}
curl -sO {e(proof_url)}
python3 verify/verify_token.py proof.json            # mint, Merkle path, seal, drand, launch, Holder Rewards
python3 verify/verify_token.py proof.json --full     # also proves n is the smallest counter (slow)</pre>
<p class=dim>The verifier uses only the Python standard library. Its Ed25519 code is RFC 8032's. It does not check the
drand BLS signature; compare the round with <a href="https://api.drand.sh/{rule.DRAND_CHAIN_HASH}/public/{proof['drand']['round']}">api.drand.sh</a>.</p>
<p><a href="proof.json">proof.json</a></p>
<footer>Rule: <a href="{e(repo)}/blob/main/RULE.md">RULE.md</a> ({e(proof['rule'])})</footer>
</main></body></html>
"""


def write(proof: dict, public: bool) -> str:
    base = PUBLIC_DIR if public else TEST_DIR
    folder = os.path.join(base, proof["mint"])
    os.makedirs(folder, exist_ok=True)
    with open(os.path.join(folder, "proof.json"), "w") as fh:
        json.dump(proof, fh, indent=2)
        fh.write("\n")
    with open(os.path.join(folder, "index.html"), "w") as fh:
        fh.write(page(proof))
    build_index(base)
    return folder


def build_index(base: str) -> None:
    rows = []
    for mint in sorted(os.listdir(base)) if os.path.isdir(base) else []:
        path = os.path.join(base, mint, "proof.json")
        if os.path.exists(path):
            with open(path) as fh:
                p = json.load(fh)
            rows.append((p["launch"].get("at") or "", p))
    rows.sort(key=lambda r: r[0], reverse=True)
    items = "".join(
        f'<tr><td><a href="coins/{html.escape(p["mint"])}/index.html">{html.escape(p.get("symbol") or "?")}</a></td>'
        f'<td class=mono>{html.escape(p["mint"])}</td><td class=mono>{p["slice"]}</td><td>{html.escape(p["fees"])}</td></tr>'
        for _, p in rows)
    out = f"""<!doctype html><html lang=en><head><meta charset=utf-8><meta name=viewport content="width=device-width,initial-scale=1">
<title>{html.escape(config.NAME)}</title><style>{STYLE}</style></head><body><main>
<h1><span class=mark>{html.escape(config.NAME)}</span></h1>
<p>Solana coins on pump.fun whose mint addresses are derived from IBM quantum hardware output, verifiable by anyone,
with zero creator fees (Holder Rewards).</p>
<h2>Coins</h2><div class=card><table><tr><td>Symbol</td><td>Mint</td><td>Slice</td><td>Fees</td></tr>{items}</table></div>
</main></body></html>
"""
    with open(os.path.join(os.path.dirname(base), "index.html"), "w") as fh:
        fh.write(out)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("job_id", nargs="?")
    ap.add_argument("slice", nargs="?", type=int)
    ap.add_argument("--index", action="store_true")
    ap.add_argument("--dry-preview", action="store_true", help=argparse.SUPPRESS)
    args = ap.parse_args()
    if args.index:
        build_index(PUBLIC_DIR)
        return
    db = pooldb.connect()
    proof = make_proof(db, args.job_id, args.slice, allow_unlaunched=args.dry_preview)
    public = proof["launch"]["network"] == "mainnet" and not proof["job"]["dryRun"]
    print(f"Published   : {write(proof, public)}")


if __name__ == "__main__":
    main()
