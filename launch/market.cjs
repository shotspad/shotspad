"use strict";
// Live market and Holder Rewards figures for launched coins, read straight from the chain (no third-party API).
//   market cap: bonding curve virtual reserves, or the canonical pump-amm pool once migrated, priced in SOL
//               (coins paired with the main token are converted through the main token's own price)
//   holder rewards (token-quoted coins): fees still in the coin's creator vaults, collected fees waiting on the
//               holder-rewards PDA, and everything the PDA has paid out (its quote account's outflows, tracked
//               incrementally in pool.db)
const { PublicKey } = require("@solana/web3.js");
const { PUMP_SDK, bondingCurvePda, canonicalPumpPoolPdaWithQuote, holderRewardsPda, quoteAta, normalizeQuoteMint } = require("@pump-fun/pump-sdk");

const WSOL = new PublicKey("So11111111111111111111111111111111111111112");
const TTL_MS = 60_000;
const PAYOUT_TTL_MS = 10 * 60_000;
const MAX_TX_PER_REFRESH = 100;
const FAIL_BACKOFF_MS = 30_000;

const num = (bn) => Number(BigInt(bn.toString()));

function createMarket({ connection, sdk, db, log = () => {} }) {
  db.exec(`CREATE TABLE IF NOT EXISTS holder_payouts (
    mint TEXT PRIMARY KEY, account TEXT NOT NULL, last_sig TEXT, paid TEXT NOT NULL DEFAULT '0', updated_ms INTEGER NOT NULL DEFAULT 0)`);
  let cache = { at: 0, key: "", data: null };
  let failedAt = 0; // after a failed refresh, no new one for FAIL_BACKOFF_MS (visitors cannot hammer the RPC)
  let inflight = null;
  let initialRealTokenReserves = null;
  let solUsd = null; // last good SOL/USD price (Jupiter price API); market caps fall back to SOL without it

  async function refreshSolUsd() {
    try {
      const r = await fetch(`https://lite-api.jup.ag/price/v3?ids=${WSOL.toBase58()}`, { signal: AbortSignal.timeout(8000) });
      const v = Number((await r.json())?.[WSOL.toBase58()]?.usdPrice);
      if (Number.isFinite(v) && v > 0) solUsd = v;
    } catch (e) {
      log(`market: SOL/USD price unavailable (${e.message})`);
    }
  }

  // { price: quote base units per token base unit, mcapQuote, progress, migrated, quoteMint }
  async function priceAll(mints) {
    if (initialRealTokenReserves === null) initialRealTokenReserves = num((await sdk.fetchGlobal()).initialRealTokenReserves);
    const keys = mints.map((m) => bondingCurvePda(new PublicKey(m)));
    const curves = [];
    for (let i = 0; i < keys.length; i += 100) curves.push(...(await connection.getMultipleAccountsInfo(keys.slice(i, i + 100)))); // RPC limit: 100
    const out = {};
    const migrated = [];
    mints.forEach((mint, i) => {
      if (!curves[i]) return;
      const c = PUMP_SDK.decodeBondingCurve(curves[i]);
      const quoteMint = normalizeQuoteMint(c.quoteMint);
      const supply = num(c.tokenTotalSupply);
      if (!c.complete) {
        const price = num(c.virtualQuoteReserves) / num(c.virtualTokenReserves);
        const progress = Math.max(0, Math.min(100, 100 * (1 - num(c.realTokenReserves) / initialRealTokenReserves)));
        out[mint] = { price, mcapQuote: price * supply, progress, migrated: false, quoteMint: quoteMint.toBase58() };
      } else {
        migrated.push({ mint, quoteMint, supply });
      }
    });
    for (const m of migrated) {
      const pool = canonicalPumpPoolPdaWithQuote(new PublicKey(m.mint), m.quoteMint.equals(PublicKey.default) ? WSOL : m.quoteMint);
      try {
        const p = await sdk.pumpAmmSdk.fetchPool(pool);
        const [base, quote] = await Promise.all([
          connection.getTokenAccountBalance(p.poolBaseTokenAccount), connection.getTokenAccountBalance(p.poolQuoteTokenAccount)]);
        const quoteReserves = Number(quote.value.amount) + (p.virtualQuoteReserves ? num(p.virtualQuoteReserves) : 0);
        const price = quoteReserves / Number(base.value.amount);
        out[m.mint] = { price, mcapQuote: price * m.supply, progress: 100, migrated: true, quoteMint: m.quoteMint.toBase58() };
      } catch (e) {
        // complete but not migrated yet (or the pool is unreadable): no price this round
        out[m.mint] = { price: null, mcapQuote: null, progress: 100, migrated: false, quoteMint: m.quoteMint.toBase58() };
      }
    }
    return out;
  }

  async function tokenAmount(address) {
    const info = await connection.getParsedAccountInfo(address);
    return info.value ? Number(info.value.data.parsed.info.tokenAmount.amount) : 0;
  }

  // Sum of every decrease of the PDA's quote account, oldest new transaction first.
  async function refreshPayouts(mint, account) {
    let row = db.prepare("SELECT * FROM holder_payouts WHERE mint = ?").get(mint);
    if (!row) {
      db.prepare("INSERT INTO holder_payouts (mint, account) VALUES (?, ?)").run(mint, account);
      row = { mint, account, last_sig: null, paid: "0", updated_ms: 0 };
    }
    if (Date.now() - row.updated_ms < PAYOUT_TTL_MS) return BigInt(row.paid);
    // All signatures newer than the checkpoint (pages of 1000, newest first), so none is skipped; then oldest first,
    // at most MAX_TX_PER_REFRESH per refresh, the checkpoint moving only over processed ones.
    const all = [];
    for (let before; ;) {
      const page = await connection.getSignaturesForAddress(new PublicKey(account),
        { ...(row.last_sig ? { until: row.last_sig } : {}), ...(before ? { before } : {}), limit: 1000 });
      all.push(...page);
      if (page.length < 1000) break;
      before = page[page.length - 1].signature;
    }
    const sigs = all.reverse().slice(0, MAX_TX_PER_REFRESH);
    let paid = BigInt(row.paid);
    let last = row.last_sig;
    for (const s of sigs) {
      if (s.err) { last = s.signature; continue; }
      const tx = await connection.getParsedTransaction(s.signature, { maxSupportedTransactionVersion: 0 });
      if (tx && tx.meta) {
        const idx = tx.transaction.message.accountKeys.findIndex((k) => k.pubkey.toBase58() === account);
        const amt = (list) => BigInt((list || []).find((b) => b.accountIndex === idx)?.uiTokenAmount.amount || "0");
        const pre = amt(tx.meta.preTokenBalances);
        const post = amt(tx.meta.postTokenBalances);
        if (idx >= 0 && pre > post) paid += pre - post;
      }
      last = s.signature;
    }
    // more left over: come back on the next refresh instead of waiting PAYOUT_TTL_MS
    const updated = all.length > sigs.length ? 0 : Date.now();
    db.prepare("UPDATE holder_payouts SET last_sig = ?, paid = ?, updated_ms = ? WHERE mint = ?").run(last, String(paid), updated, mint);
    return paid;
  }

  async function holderRewards(mint, quoteMint) {
    const quote = new PublicKey(quoteMint);
    if (quote.equals(PublicKey.default) || quote.equals(WSOL)) return null; // only token-quoted coins (all public launches)
    const pda = holderRewardsPda(new PublicKey(mint));
    const balances = await sdk.getCreatorVaultQuoteBalances(pda, [quote]);
    const entry = balances.find((b) => b.mint.equals(quote));
    const program = entry ? entry.quoteTokenProgram : (await connection.getAccountInfo(quote)).owner;
    const account = quoteAta(pda, quote, program);
    const [held, paid] = await Promise.all([tokenAmount(account), refreshPayouts(mint, account.toBase58())]);
    return { quoteMint, inVaults: entry ? num(entry.total) : 0, collected: held, paidOut: Number(paid) };
  }

  async function build({ coins, mainToken }) {
    const mints = coins.map((c) => c.mint);
    if (mainToken && !mints.includes(mainToken)) mints.push(mainToken);
    const [prices] = await Promise.all([priceAll(mints), refreshSolUsd()]);
    const main = mainToken ? prices[mainToken] : null;
    const solPerQuoteUnit = (q) => (q === PublicKey.default.toBase58() || q === WSOL.toBase58() ? 1 : q === mainToken && main && main.price ? main.price : null);
    const rows = [];
    for (const c of coins) {
      const p = prices[c.mint];
      const row = { mint: c.mint, name: c.name, symbol: c.symbol, fees: c.fees, progress: p ? p.progress : null, migrated: p ? p.migrated : false,
        quoteMint: p ? p.quoteMint : null, marketCapSol: null, holderRewards: null };
      if (p && p.mcapQuote !== null) {
        const rate = solPerQuoteUnit(p.quoteMint);
        if (rate !== null) row.marketCapSol = (p.mcapQuote * rate) / 1e9;
      }
      row.marketCapUsd = row.marketCapSol !== null && solUsd ? row.marketCapSol * solUsd : null;
      if (c.fees === "holder-rewards" && p) {
        try { row.holderRewards = await holderRewards(c.mint, p.quoteMint); } catch (e) { log(`market: holder rewards ${c.mint}: ${e.message}`); }
      }
      rows.push(row);
    }
    rows.sort((a, b) => (b.marketCapSol ?? -1) - (a.marketCapSol ?? -1)); // same order as USD
    return {
      updatedAt: new Date().toISOString().replace(/\.\d+Z$/, "Z"),
      solUsd,
      mainToken: mainToken && main ? { mint: mainToken, priceSol: main.price !== null ? main.price * 1e6 / 1e9 : null, progress: main.progress, migrated: main.migrated } : null,
      coins: rows,
    };
  }

  // Cached for TTL_MS; concurrent callers share one refresh; a failed refresh serves the last good data.
  const market = async function market(input) {
    const key = input.coins.map((c) => c.mint).join(",");
    if (cache.data && cache.key === key && Date.now() - cache.at < TTL_MS) return cache.data;
    if (!inflight && Date.now() - failedAt < FAIL_BACKOFF_MS) {
      if (cache.data) return cache.data;
      throw Object.assign(new Error("market data temporarily unavailable"), { status: 503 });
    }
    if (!inflight) {
      inflight = build(input).then((data) => { cache = { at: Date.now(), key, data }; return data; })
        .catch((e) => { failedAt = Date.now(); log(`market: ${e.message}`); if (cache.data) return cache.data; throw e; })
        .finally(() => { inflight = null; });
    }
    return inflight;
  };
  market.holderRewards = holderRewards; // for tests
  return market;
}

module.exports = { createMarket };
