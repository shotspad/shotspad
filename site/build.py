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
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from qp import config, db as pooldb  # noqa: E402
import rule  # noqa: E402

PUBLIC_DIR = os.path.join(config.ROOT, "site", "coins")
TEST_DIR = os.path.join(config.PRIVATE, "site-test", "coins")


def seal_entry(job_id: str) -> dict:
    for path in (config.SEALS_PATH, os.path.join(config.PRIVATE, "seals-test.json")):
        if os.path.exists(path):
            with open(path) as fh:
                entry = json.load(fh).get(job_id)
            if entry:
                return entry
    return {}


def fee_mode(job_id: str, k: int, network: str | None) -> str:
    """RULE.md 7/8: the main token (slice 0 of the main pool) buys back and burns; every other mainnet coin is Holder Rewards."""
    if seal_entry(job_id).get("mainPool") and k == 0:
        return "main-token"
    return "holder-rewards" if network == "mainnet" else "creator (devnet test: Holder Rewards is off on devnet)"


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
        "fees": fee_mode(job_id, k, slot["launch_network"]),
        **({"burner": seal_entry(job_id).get("burner")} if fee_mode(job_id, k, slot["launch_network"]) == "main-token" else {}),
    }


def explorer(kind: str, value: str | None, network: str | None) -> str:
    if not value:
        return "<span class=dim>none</span>"
    suffix = "" if network == "mainnet" else f"?cluster={network or 'devnet'}"
    return f'<a href="https://solscan.io/{kind}/{html.escape(value)}{suffix}">{html.escape(value[:20])}…</a>'


METER = ('<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round">'
         '<path d="M4 17a8 8 0 0 1 16 0"/><path d="M12 17l4-7"/></svg>')
SAMPLE_BITS = ["11000101", "11111011", "00011100", "11001110", "11100110", "00010000", "01100111", "00010011"]


def esc(value) -> str:
    return html.escape(str(value)) if value is not None else ""


def wordmark() -> str:
    name = config.NAME
    if name.endswith("pad"):
        return f"{esc(name[:-3])}<span>pad</span>"
    return esc(name)


def mint_html(mint: str) -> str:
    n = len(rule.SUFFIX)
    return f"{esc(mint[:-n])}<b>{esc(mint[-n:])}</b>"


def layout(title: str, body: str, root: str, description: str) -> str:
    """root: relative path from the page to the site root ('' or '../../')."""
    repo = config.PROJECT.get("repoUrl")
    site = (config.PROJECT.get("siteUrl") or "").rstrip("/")
    og = f"{site}/assets/og.png" if site else f"{root}assets/og.png"
    gh = f'<a href="{esc(repo)}">GitHub</a>' if repo else ""
    x_url = config.PROJECT.get("xUrl")
    if x_url:
        gh += f'<a href="{esc(x_url)}" rel="noopener">X</a>'
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{esc(title)}</title><meta name="description" content="{esc(description)}">
<meta property="og:title" content="{esc(title)}"><meta property="og:description" content="{esc(description)}">
<meta property="og:image" content="{esc(og)}"><meta name="twitter:card" content="summary_large_image">
<meta name="theme-color" content="#0a0c0f">
<link rel="icon" type="image/png" href="{root}assets/favicon-32.png"><link rel="apple-touch-icon" href="{root}assets/apple-touch-icon.png">
<link rel="preload" href="{root}assets/fonts/space-grotesk.woff2" as="font" type="font/woff2" crossorigin>
<link rel="stylesheet" href="{root}assets/site.css"></head>
<body><div class="wrap">
<header class="top"><a class="wordmark" href="{root}index.html">{wordmark()}</a>
<nav class="nav"><a class="lime" href="{root}launch/">Launch</a><a href="{root}index.html#how">How it works</a><a href="{root}index.html#coins">Coins</a><a href="{root}index.html#top">Leaderboard</a><a href="{root}index.html#burns">Burns</a><a href="{root}index.html#verify">Verify</a>{gh}</nav></header>
{body}
<footer><a class="wordmark" href="{root}index.html">{wordmark()}</a>
<p>Ordinary Solana tokens on pump.fun. The quantum part is where each mint address's randomness came from: IBM Quantum
hardware, sealed on Solana before use, mixed with a public drand beacon.</p>
<p>mints measured from real qubits · coins: creator fees to holders · main token: buyback + burn{(' · <a href="' + esc(repo) + '/blob/main/RULE.md">RULE.md</a>') if repo else ''}{(' · <a href="' + esc(config.PROJECT["xUrl"]) + '" rel="noopener">X</a>') if config.PROJECT.get("xUrl") else ''}</p></footer>
</div>
<script>document.querySelectorAll('.copy').forEach(b=>b.onclick=()=>{{navigator.clipboard.writeText(b.dataset.copy||b.parentElement.innerText.replace(/^copy\\s*/,'').trim());b.textContent='copied';setTimeout(()=>b.textContent='copy',1400)}})</script>
</body></html>
"""


def circuit(bits8: list[str], caption: str) -> str:
    rows = []
    for i, bits in enumerate(bits8):
        fade = f' style="opacity:{1 - i * 0.07:.2f}"' if i else ""
        rows.append(f'<div class="wire"{fade}><span>|0⟩</span><span class="line"></span><span class="gate h">H</span>'
                    f'<span class="line"></span><span class="gate m">{METER}</span><span class="dash"></span>'
                    f'<span class="bits">{esc(bits)}</span></div>')
    return f'<div class="circuit">{"".join(rows)}<p class="caption">{caption}</p></div>'


def verify_block(proof_url: str | None) -> str:
    repo = config.PROJECT.get("repoUrl") or "https://github.com/<owner>/shotspad"
    folder = repo.rstrip("/").split("/")[-1]
    fetch = f"curl -sO {esc(proof_url)}" if proof_url else "# download proof.json from the coin's page"
    return (f'<pre><button class="copy" type="button">copy</button>git clone {esc(repo)} &amp;&amp; cd {esc(folder)}\n'
            f'{fetch}\npython3 verify/verify_token.py proof.json          <span class="c"># MATCH or NO MATCH</span>\n'
            f'python3 verify/verify_token.py proof.json --full   <span class="c"># also proves n is the smallest counter</span></pre>')


def main_token_block() -> str:
    """The live main token (RULE.md 8), read from the public seals.json: name, mint and where to see it."""
    if not os.path.exists(config.SEALS_PATH):
        return ""
    with open(config.SEALS_PATH) as fh:
        main = next((e for e in json.load(fh).values() if e.get("mainPool") and e.get("network") == "mainnet" and e.get("mainToken")), None)
    if not main:
        return ""
    mint = main["mainToken"]
    proof_path = os.path.join(PUBLIC_DIR, mint, "proof.json")
    symbol, name = "", ""
    if os.path.exists(proof_path):
        with open(proof_path) as fh:
            proof = json.load(fh)
        symbol, name = proof.get("symbol") or "", proof.get("name") or ""
    return f"""<div class="maintoken">
      <p class="eyebrow">Main token{(' · ' + esc(name)) if name else ''}</p>
      <div class="mt-row"><span class="sym lime">{esc(symbol or 'Main')}</span><code class="mt-mint">{mint_html(mint)}</code>
        <button class="copy" type="button" data-copy="{esc(mint)}">copy</button></div>
      <p class="mt-links"><a href="https://pump.fun/coin/{esc(mint)}" rel="noopener">pump.fun</a> · <a href="coins/{esc(mint)}/">proof</a>
        · <a href="https://solscan.io/token/{esc(mint)}" rel="noopener">Solscan</a> · creator fees buy it back and burn it</p>
      <p class="mt-live mono" id="mt-live" data-mint="{esc(mint)}"></p>
    </div>"""


def coin_rows(proofs: list[dict], root: str) -> str:
    if not proofs:
        return '<div class="empty">No coins yet. The first pool is measured, sealed and then launched in public.</div>'
    out = []
    for p in proofs:
        net = p["launch"].get("network") or "devnet"
        badge = ('<span class="pill lime">Holder Rewards</span>' if p["fees"] == "holder-rewards"
                 else '<span class="pill lime">Main token · buyback + burn</span>' if p["fees"] == "main-token"
                 else f'<span class="pill warn">{esc(net)} test</span>')
        out.append(f'<a class="coin" href="{root}coins/{esc(p["mint"])}/index.html"><span class="sym">{esc(p.get("symbol") or "?")}</span>'
                   f'<span class="addr">{mint_html(p["mint"])}</span>{badge}</a>')
    return f'<div class="coins">{"".join(out)}</div>'


def index_page(proofs: list[dict]) -> str:
    latest = proofs[0] if proofs else None
    if latest:
        shots = latest["bitstrings"]
        bits8 = ["".join(shots[s][q] for s in range(8)) for q in range(8)]
        caption = f'qubits 0–7 over shots 0–7 of {esc(latest.get("symbol") or "the latest coin")}, as measured'
    else:
        bits8, caption = SAMPLE_BITS, "16 qubits · Hadamard · measure · 16 shots → 256 bits per coin"
    body = f"""
<main>
<div class="hero">
  <div>
    <p class="eyebrow lime"><span class="dot"></span>The quantum launchpad</p>
    <h1>Memecoins, measured into <span class="lime">existence.</span></h1>
    <p class="lede">Every mint address is born from real qubits: put in superposition, measured on IBM Quantum hardware,
    sealed on Solana. Launched coins pay their creator fees to their holders; the main token's buy it back and burn it.
    Verify every launch.</p>
    <div class="actions"><a class="btn primary" href="launch/">Launch a coin</a><a class="btn" href="#coins">See the coins</a><a class="btn" href="#verify">Verify</a></div>
    {main_token_block()}
  </div>
  {circuit(bits8, caption)}
</div>

<section class="qubit">
  <svg viewBox="0 0 300 330" aria-hidden="true">
    <text x="150" y="22" fill="#8b95a1" font-family="JetBrains Mono,monospace" font-size="15" text-anchor="middle">|0⟩</text>
    <line x1="150" y1="40" x2="150" y2="300" stroke="#222932" stroke-dasharray="4 5"/>
    <ellipse cx="150" cy="170" rx="130" ry="37" fill="none" stroke="#4a535e" stroke-width="2"/>
    <line x1="150" y1="170" x2="230" y2="170" stroke="#4a535e" stroke-dasharray="5 6"/>
    <circle cx="150" cy="170" r="130" fill="none" stroke="#eef1f3" stroke-width="3"/>
    <line x1="150" y1="170" x2="235" y2="96" stroke="#c8ff3d" stroke-width="4" stroke-linecap="round"/>
    <circle cx="237" cy="94" r="12" fill="#c8ff3d"/><circle cx="150" cy="170" r="5" fill="#eef1f3"/>
    <text x="150" y="326" fill="#8b95a1" font-family="JetBrains Mono,monospace" font-size="15" text-anchor="middle">|1⟩</text>
  </svg>
  <div>
    <p class="psi">|ψ⟩ = (|0⟩ + |1⟩) / √2</p>
    <h2>Born from <span class="lime">qubits.</span></h2>
    <p class="lede">Until it's measured, a qubit is both. We measure it, for real, and the answer becomes your coin.
    The address is still an ordinary Solana key: the quantum part is only where its randomness came from.</p>
  </div>
</section>

<section id="how">
  <p class="eyebrow">How a {esc(config.NAME)} coin is born</p>
  <h2>From superposition <span class="lime">to mint.</span></h2>
  <div class="steps">
    <div class="step"><span class="n">01</span><div><h3>Superpose</h3><p>A Hadamard gate puts 16 qubits into 0 and 1 at once.</p></div></div>
    <div class="step"><span class="n">02</span><div><h3>Measure</h3><p>16 shots on IBM Quantum hardware collapse them into 256 random bits.</p></div></div>
    <div class="step"><span class="n">03</span><div><h3>Seal &amp; derive</h3><p>Fingerprint the pool on Solana first, add a public drand
      beacon, then bits → seed → an address ending in <code>…{esc(rule.SUFFIX)}</code>.</p></div></div>
    <div class="step final"><span class="n">04</span><div><h3>Verify</h3><p>Run one Python script. Get <span class="match">MATCH</span>.</p></div></div>
  </div>
  <div class="tagline"><span>Holder Rewards for coins · buyback + burn for the main token</span><span>{esc(config.NAME)}</span></div>
</section>

<section id="coins">
  <p class="eyebrow">Launched</p>
  <h2>Coins</h2>
  <div id="coin-list">{coin_rows(proofs, "")}</div>
</section>
<script>
// Coins launched since this page was built, straight from the launchpad.
fetch("/api/coins").then(r => r.ok ? r.json() : null).then(d => {{
  if (!d || !d.coins || !d.coins.length) return;
  const e = s => String(s ?? "").replace(/[&<>"']/g, c => ({{"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}})[c]);
  const badge = c => c.fees === "main-token" ? '<span class="pill lime">Main token · buyback + burn</span>'
    : c.fees === "holder-rewards" ? '<span class="pill lime">Holder Rewards</span>' : `<span class="pill warn">${{e(d.network)}} test</span>`;
  document.getElementById("coin-list").innerHTML = '<div class="coins">' + d.coins.map(c =>
    `<a class="coin" href="coins/${{e(c.mint)}}/"><span class="sym">${{e(c.symbol || "?")}}</span><span class="addr">${{e(c.mint.slice(0, -4))}}<b>${{e(c.mint.slice(-4))}}</b></span>${{badge(c)}}</a>`).join("") + "</div>";
}}).catch(() => {{}});
</script>

<section id="top">
  <p class="eyebrow">Live · on chain</p>
  <h2>Leaderboard of <span class="lime">quantum-born</span> coins.</h2>
  <p class="lede">Ranked by market cap in US dollars, read straight from each coin's pump.fun curve or pool. Holder Rewards shows
  the SHOT each coin's creator fees have paid out to its holders.</p>
  <div id="board"><div class="empty">Loading the leaderboard…</div></div>
</section>

<section id="burns">
  <p class="eyebrow">Main token · buyback + burn</p>
  <h2>Fees in, <span class="lime">tokens burned.</span></h2>
  <p class="lede">The main token's creator fees are collected every 5 minutes, spent on buying it back, and every bought
  token is burned. Only collected fees are spent. Every step below is a Solana transaction you can check.</p>
  <div class="stats" id="burn-stats"></div>
  <div id="burn-list"><div class="empty">Loading the burn log…</div></div>
</section>
<script src="assets/live.js"></script>

<section id="verify">
  <p class="eyebrow">Don't trust, measure</p>
  <h2>Verify any launch.</h2>
  <p class="lede">The verifier uses only the Python standard library. It recomputes the mint from the published bits and
  drand round, walks the Merkle path to the sealed pool root, and checks the seal, the launch and the fee mode on chain (Holder Rewards, or the main token's burner).</p>
  {verify_block(None)}
</section>
</main>"""
    return layout(f"{config.NAME} · the quantum launchpad", body, "",
                  "Memecoins whose mint addresses are measured on IBM Quantum hardware. Coins pay creator fees to holders; the main token buys back and burns. Verify every launch.")


def launch_page() -> str:
    body = f"""
<main class="launch">
<section>
  <p class="eyebrow lime"><span class="dot"></span>Launch</p>
  <h1>Launch a coin on a <span class="lime">quantum mint.</span></h1>
  <p class="lede">Your coin takes the next mint address from the sealed pool: bits measured on IBM Quantum hardware, mixed
  with a drand beacon, ending in <span class="mono lime">{esc(rule.SUFFIX)}</span>. It launches on pump.fun from your own
  wallet, paired with the main token, with Holder Rewards: its creator fees go to its holders.</p>
</section>
<div class="grid2">
<form id="form" class="card form" autocomplete="off">
  <label>Image <span class="dim">PNG, JPEG, GIF or WebP, at most 4 MB</span>
    <div class="drop"><input id="image" type="file" accept="image/png,image/jpeg,image/gif,image/webp" required><div id="preview"></div></div></label>
  <div class="row2">
    <label>Name <input id="name" maxlength="32" required placeholder="Schrodinger Cat"></label>
    <label>Ticker <input id="symbol" maxlength="10" required placeholder="SCAT"></label>
  </div>
  <label>Description <span class="dim">optional</span><textarea id="description" maxlength="1000" rows="3"></textarea></label>
  <div class="row3">
    <label>X / Twitter <input id="twitter" type="url" placeholder="https://x.com/…"></label>
    <label>Telegram <input id="telegram" type="url" placeholder="https://t.me/…"></label>
    <label>Website <input id="website" type="url" placeholder="https://…"></label>
  </div>
  <div class="walletbar"><span class="dim">Wallet</span><div id="wallets"></div></div>
  <button id="go" class="btn primary" type="submit" disabled>Launch</button>
  <p id="say" class="say" role="status" aria-live="polite"></p>
</form>
<aside class="card">
  <p class="eyebrow">What you get</p>
  <ul id="facts" class="facts"><li class="dim">Loading…</li></ul>
  <p class="note">Coins launch one at a time, so the pool's slices stay in order (RULE.md). The mint key never leaves
  the launchpad: it signs only the transaction your wallet approved. After the launch is final, the coin's proof is
  published and anyone can check it with <span class="mono">verify_token.py</span>.</p>
</aside>
</div>
</main>
<script src="../assets/launch.js" defer></script>"""
    return layout(f"Launch · {config.NAME}", body, "../", "Launch a pump.fun coin on a mint address measured on IBM Quantum hardware.")


def page(proof: dict) -> str:
    net = proof["launch"].get("network") or proof["seal"].get("network")
    mint, holder, main = proof["mint"], proof["fees"] == "holder-rewards", proof["fees"] == "main-token"
    site = (config.PROJECT.get("siteUrl") or "").rstrip("/")
    badges = ['<span class="pill lime">Holder Rewards · creator fees to holders</span>' if holder
              else '<span class="pill lime">Main token · creator fees buy it back and burn it</span>' if main
              else f'<span class="pill warn">{esc(net)} test · creator fees (Holder Rewards is off on devnet)</span>']
    if proof["job"]["dryRun"]:
        badges.append('<span class="pill warn">simulator bits · not quantum hardware</span>')
    badges.append(f'<span class="pill">slice {proof["slice"]} of {proof["pool"]["slices"]}</span>')
    matrix = "".join(f'<i class="on"></i>' if b == "1" else "<i></i>" for shot in proof["bitstrings"] for b in shot)
    shots = "".join(f'<div><span>{i:02d}</span>{esc(b)}</div>' for i, b in enumerate(proof["bitstrings"]))
    drand_url = f"https://api.drand.sh/{rule.DRAND_CHAIN_HASH}/public/{proof['drand']['round']}"
    path = "\n".join(proof["pool"]["path"]) or "(single-slice pool: the leaf is the root)"
    rows = [
        ("IBM job", f"{esc(proof['job']['id'])}<br><span class=dim>{esc(proof['job']['backend'])} · {proof['job']['shots']} shots</span>"),
        ("Counter n", esc(proof["counter"])),
        ("drand round", f'<a href="{drand_url}">{proof["drand"]["round"]}</a> <span class=dim>quicknet</span>'),
        ("drand randomness", esc(proof["drand"]["randomness"])),
        ("Pool root", esc(proof["pool"]["root"])),
        ("Submit memo", explorer("tx", proof["job"].get("submitMemo"), proof["seal"]["network"])),
        ("Seal memo", explorer("tx", proof["seal"]["signature"], proof["seal"]["network"])),
        ("Launch tx", explorer("tx", proof["launch"]["signature"], net)),
        ("Fee mode", ("Holder Rewards: creator is " + esc(rule.holder_rewards_pda(mint))) if holder
                     else ("Main token, paired with SOL: creator is the burner " + esc(proof.get("burner") or "")
                           + "; its creator fees buy it back and burn it") if main else esc(proof["fees"])),
    ]
    table = "".join(f"<tr><td>{k}</td><td class=v>{v}</td></tr>" for k, v in rows)
    sealed = proof["seal"].get("blockTime")
    sealed_txt = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(sealed)) if sealed else "?"
    qrows = [
        ("Machine", ("simulator (dry run)" if proof["job"]["dryRun"] else "IBM Quantum " + esc(proof["job"]["backend"]))),
        ("Qubits × shots", "16 × 16 = 256 bits for this coin"),
        ("Pool", f'{proof["pool"]["slices"]} coins from {proof["job"]["shots"]:,} shots · this is #{proof["slice"]}'),
        ("Sealed", f'{sealed_txt}, before anything was derived'),
        ("drand round", f'<a href="{drand_url}">{proof["drand"]["round"]}</a>'),
        ("Tries to …" + esc(rule.SUFFIX), f'{int(proof["counter"]) + 1:,} <span class=dim>(n = {esc(proof["counter"])})</span>'),
    ]
    quantum = "".join(f"<tr><td>{k}</td><td class=v>{v}</td></tr>" for k, v in qrows)
    live_fee_rows = ('<tr><td>Buyback + burn</td><td class="v" id="lc-burn">…</td></tr>' if main
                     else '<tr><td>Holder Rewards paid</td><td class="v" id="lc-paid">…</td></tr>'
                          '<tr><td>Waiting for holders</td><td class="v" id="lc-wait">…</td></tr>' if holder else "")
    body = f"""
<main>
<div class="proof-head">
  <a class="back" href="../../index.html#coins">← all coins</a>
  <p class="eyebrow lime" style="margin-top:34px"><span class="dot"></span>Coin proof</p>
  <h1>{esc(proof.get('name') or 'Coin')} <span class="dim">{esc(proof.get('symbol') or '')}</span></h1>
  <p class="mint">{mint_html(mint)}</p>
  <div class="badges">{''.join(badges)}</div>
</div>

<section style="padding-top:64px">
  <div class="grid2">
    <div class="card"><h3>Quantum stats</h3><table class="rec">{quantum}</table></div>
    <div class="card" id="live-coin" data-mint="{esc(mint)}" data-fees="{esc(proof['fees'])}"><h3>Live</h3>
      <table class="rec"><tr><td>Market cap</td><td class="v" id="lc-mcap">…</td></tr>
      <tr><td>Curve</td><td class="v" id="lc-curve">…</td></tr>
      {live_fee_rows}</table>
      <p class="note">Read on chain by the launchpad, refreshed every minute.</p></div>
  </div>
</section>
<script src="../../assets/live.js"></script>

<section style="padding-top:64px">
  <div class="grid2">
    <div class="card"><h3>The 256 bits</h3><div class="matrix" aria-label="16 shots by 16 qubits">{matrix}</div>
      <div class="shots">{shots}</div>
      <p class="note">16 shots × 16 qubits, in shot order, exactly as IBM returned them.</p></div>
    <div class="card"><h3>Record</h3><table class="rec">{table}</table></div>
  </div>
</section>

<section style="padding-top:64px">
  <p class="eyebrow">Merkle path · leaf to root</p>
  <pre>{esc(path)}</pre>
</section>

<section style="padding-top:64px" id="verify">
  <p class="eyebrow">Verify it yourself</p>
  {verify_block(f"{site}/coins/{mint}/proof.json" if site else None)}
  <p class="note">Standard library only; the Ed25519 code is RFC 8032's. Not checked by the script: drand's BLS signature
  (compare the round at <a href="{drand_url}">api.drand.sh</a>) and that the bits came from IBM (see the job ID and
  the reviewer notes). <a href="proof.json">proof.json</a></p>
</section>
</main>"""
    return layout(f"{proof.get('symbol') or 'Coin'} proof · {config.NAME}", body, "../../",
                  f"Proof that {mint} was derived from IBM quantum hardware output. "
                  + ("Its creator fees buy it back and burn it." if main else "Creator fees go to holders." if holder else "Devnet test coin."))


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
    site_root = os.path.dirname(base)
    if base == TEST_DIR:  # the test site borrows the real assets
        link = os.path.join(site_root, "assets")
        if not os.path.exists(link):
            os.symlink(os.path.join(config.ROOT, "site", "assets"), link)
    proofs = []
    for mint in os.listdir(base) if os.path.isdir(base) else []:
        path = os.path.join(base, mint, "proof.json")
        if os.path.exists(path):
            with open(path) as fh:
                proofs.append(json.load(fh))
    proofs.sort(key=lambda p: p["launch"].get("at") or "", reverse=True)
    with open(os.path.join(site_root, "index.html"), "w") as fh:
        fh.write(index_page(proofs))
    os.makedirs(os.path.join(site_root, "launch"), exist_ok=True)
    with open(os.path.join(site_root, "launch", "index.html"), "w") as fh:
        fh.write(launch_page())


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("job_id", nargs="?")
    ap.add_argument("slice", nargs="?", type=int)
    ap.add_argument("--index", action="store_true", help="rebuild the public site index")
    ap.add_argument("--test-index", action="store_true", help="rebuild the private test site index")
    ap.add_argument("--dry-preview", action="store_true", help=argparse.SUPPRESS)
    args = ap.parse_args()
    if args.index or args.test_index:
        build_index(PUBLIC_DIR if args.index else TEST_DIR)
        return
    db = pooldb.connect()
    proof = make_proof(db, args.job_id, args.slice, allow_unlaunched=args.dry_preview)
    public = proof["launch"]["network"] == "mainnet" and not proof["job"]["dryRun"]
    print(f"Published   : {write(proof, public)}")


if __name__ == "__main__":
    main()
