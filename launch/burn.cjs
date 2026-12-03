// The main token's creator fees -> buy the main token -> burn it (RULE.md 8).
//
// The main token's pump.fun creator is the burner wallet (named in the seals file). Each run:
//   1. collect  the burner's creator fees (pump curve vault + PumpSwap creator vault) once they reach --min-collect
//   2. buy      the main token with the burner's SOL above --reserve (pump curve while it trades there,
//               Jupiter once it migrated: mainnet only)
//   3. burn     every main token the burner holds (it holds nothing else)
// Each step looks only at on-chain state, so a run that stopped half way is finished by the next one.
// Every landed step is appended to private/burns.jsonl (one JSON object per line).
//
//   node launch/burn.cjs [--network devnet|mainnet]            simulate only, prints what it would do
//   node launch/burn.cjs [--network devnet|mainnet] --send     sends; on mainnet only with QP_ALLOW_MAINNET=1
//                                                              and QP_BURN_APPROVED=1 (the owner's standing go
//                                                              for the automated burn)
"use strict";
const fs = require("node:fs");
const path = require("node:path");
const BN = require("bn.js");
const {
  AddressLookupTableAccount, ComputeBudgetProgram, Connection, Keypair, LAMPORTS_PER_SOL, PublicKey, TransactionInstruction,
  TransactionMessage, VersionedTransaction,
} = require("@solana/web3.js");
const {
  OnlinePumpSdk, PUMP_SDK, getBuyTokenAmountFromSolAmount,
} = require("@pump-fun/pump-sdk");
const { createBurnCheckedInstruction, getAssociatedTokenAddressSync } = require("@solana/spl-token");

const ROOT = path.resolve(__dirname, "..");
const PRIVATE = path.join(ROOT, "private");
const LOG_FILE = path.join(PRIVATE, "burns.jsonl");
// The cluster a send goes to is checked, not assumed from its label (a "devnet" run with a mainnet RPC
// would otherwise skip the mainnet guards).
const GENESIS = { mainnet: "5eykt4UsFv8P8NJdTREpY1vzqKqZKvdpKuc147dw2N9d", devnet: "EtWTRABZaYq6iMfeYKouRu166VU2xqa1wcaWoxPkrZBG" };
async function requireCluster(connection, network) {
  const genesis = await connection.getGenesisHash();
  if (genesis !== GENESIS[network]) throw new Error(`the RPC is not ${network} (genesis ${genesis})`);
}

const WSOL = "So11111111111111111111111111111111111111112";
const JUPITER_OVERHEAD_LAMPORTS = 5_000_000; // fees + temporary WSOL / ATA rent a route may hold back
// programs a Jupiter route may call at top level; anything else is refused before signing
const JUPITER_ALLOWED_PROGRAMS = new Set([
  "JUP6LkbZbjS1jKKwapdHNy74zcZ3tLUZoi5QNyVTaV4", // Jupiter aggregator v6
  "ComputeBudget111111111111111111111111111111",
  "11111111111111111111111111111111", // WSOL wrap: transfer into the burner's own WSOL account
  "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA",
  "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb",
  "ATokenGPvbdGVxr1b2hvZbsiqW5xWH25efTNsLJA8knL",
]);

function opts() {
  const a = process.argv.slice(2);
  const val = (name, dflt) => {
    const i = a.indexOf(name);
    return i >= 0 ? a[i + 1] : dflt;
  };
  return {
    network: val("--network", "mainnet"),
    send: a.includes("--send"),
    minCollect: Math.round(Number(val("--min-collect", "0.02")) * LAMPORTS_PER_SOL),
    reserve: Math.round(Number(val("--reserve", "0.01")) * LAMPORTS_PER_SOL),
    minBuy: Math.round(Number(val("--min-buy", "0.01")) * LAMPORTS_PER_SOL),
    slippagePct: Number(val("--slippage", "3")),
    rpc: val("--rpc", undefined),
  };
}

function readEnv() {
  const out = {};
  const file = path.join(PRIVATE, "launchpad.env");
  if (fs.existsSync(file)) {
    for (const line of fs.readFileSync(file, "utf8").split("\n")) {
      const m = line.match(/^\s*([A-Z0-9_]+)\s*=\s*(.*?)\s*$/);
      if (m) out[m[1]] = m[2];
    }
  }
  return out;
}

function mainPool(network) {
  for (const file of [path.join(ROOT, "seals.json"), path.join(PRIVATE, "seals-test.json")]) {
    if (!fs.existsSync(file)) continue;
    const found = Object.entries(JSON.parse(fs.readFileSync(file, "utf8"))).find(([, s]) => s.mainPool && s.network === network);
    if (found) return { job: found[0], ...found[1] };
  }
  return null;
}

const log = (...a) => console.log(new Date().toISOString().replace(/\.\d+Z$/, "Z"), ...a);
const sol = (lamports) => (Number(lamports) / LAMPORTS_PER_SOL).toFixed(6);

function readLedger(network, mint) {
  let collected = 0n;
  let spent = 0n;
  if (fs.existsSync(LOG_FILE)) {
    for (const line of fs.readFileSync(LOG_FILE, "utf8").split("\n")) {
      if (!line.trim()) continue;
      const e = JSON.parse(line);
      if (e.network !== network || (e.mint && e.mint !== mint)) continue;
      if (e.step === "collect") collected += BigInt(e.lamports || 0);
      if (e.step === "buy") spent += BigInt(e.lamports || 0);
    }
  }
  return { collected, spent };
}

function record(entry) {
  fs.appendFileSync(LOG_FILE, `${JSON.stringify({ at: new Date().toISOString().replace(/\.\d+Z$/, "Z"), ...entry })}\n`, { mode: 0o600 });
}

async function main() {
  const o = opts();
  if (!["devnet", "mainnet"].includes(o.network)) throw new Error("--network devnet|mainnet");
  const env = { ...readEnv(), ...process.env };
  const rpcUrl = o.rpc || ((env.NETWORK || "devnet") === o.network ? env.RPC_URL : undefined)
    || env[o.network === "mainnet" ? "MAINNET_RPC_URL" : "DEVNET_RPC_URL"]
    || (o.network === "mainnet" ? "https://api.mainnet-beta.solana.com" : "https://api.devnet.solana.com");
  if (o.send && o.network === "mainnet" && (process.env.QP_ALLOW_MAINNET !== "1" || process.env.QP_BURN_APPROVED !== "1")) {
    throw new Error("mainnet burn sends need QP_ALLOW_MAINNET=1 and QP_BURN_APPROVED=1 (the owner's go)");
  }
  const pool = mainPool(o.network);
  if (!pool || !pool.mainToken) throw new Error(`no main token on ${o.network}`);
  if (o.network === "mainnet" && pool.dryRun) throw new Error("the mainnet main pool is a dry run; refusing");
  const burner = Keypair.fromSecretKey(Uint8Array.from(JSON.parse(fs.readFileSync(path.join(PRIVATE, `burner-${o.network}.json`), "utf8"))));
  if (burner.publicKey.toBase58() !== pool.burner) throw new Error("private burner wallet is not the seals file's burner");
  const mint = new PublicKey(pool.mainToken);
  const connection = new Connection(rpcUrl, "confirmed");
  await requireCluster(connection, o.network);
  const sdk = new OnlinePumpSdk(connection);
  // Reads after a send must see it: the RPC may answer from a node that is behind, so reads after a send
  // ask for at least the slot the send landed in (minContextSlot) and retry until a node has it.
  let lastSlot = 0;
  async function fresh(read) {
    for (let i = 0; ; i += 1) {
      try {
        return await read({ commitment: "confirmed", ...(lastSlot ? { minContextSlot: lastSlot } : {}) });
      } catch (e) {
        if (i >= 20 || !/context slot|min context/i.test(String(e.message || e))) throw e;
        await new Promise((r) => setTimeout(r, 1500));
      }
    }
  }

  // check(simAccounts) inspects the simulated post-state of `watch` addresses and throws to refuse the send
  async function run(label, instructions, lookupTables = [], extra = {}, watch = null) {
    const { blockhash, lastValidBlockHeight } = await connection.getLatestBlockhash("confirmed");
    const msg = new TransactionMessage({ payerKey: burner.publicKey, recentBlockhash: blockhash, instructions }).compileToV0Message(lookupTables);
    const txn = new VersionedTransaction(msg); // unsigned until every check passed and a send was asked for
    const sim = await connection.simulateTransaction(txn, {
      sigVerify: false, replaceRecentBlockhash: false, commitment: "confirmed",
      ...(watch ? { accounts: { encoding: "base64", addresses: watch.addresses.map(String) } } : {}),
    });
    if (!sim.value.err && watch) watch.check(sim.value.accounts || []);
    if (sim.value.err) {
      log(`${label}: simulation failed ${JSON.stringify(sim.value.err)}`);
      for (const line of (sim.value.logs || []).slice(-8)) log(`   ${line}`);
      throw new Error(`${label} would fail`);
    }
    if (!o.send) {
      log(`${label}: simulation OK (${sim.value.unitsConsumed} CU), not sent`);
      return null;
    }
    txn.sign([burner]);
    const sig = await connection.sendRawTransaction(txn.serialize(), { skipPreflight: true, maxRetries: 5 });
    const st = await connection.confirmTransaction({ signature: sig, blockhash, lastValidBlockHeight }, "finalized");
    if (st.value.err) throw new Error(`${label} failed on chain: ${JSON.stringify(st.value.err)} (${sig})`);
    const slot = (await connection.getSignatureStatus(sig)).value?.slot;
    if (slot) lastSlot = Math.max(lastSlot, slot);
    log(`${label}: ${sig}`);
    record({ network: o.network, mint: mint.toBase58(), step: label, signature: sig, ...extra });
    return sig;
  }

  // 1. collect
  const vault = BigInt((await sdk.getCreatorVaultBalanceBothPrograms(burner.publicKey)).toString());
  log(`burner ${burner.publicKey.toBase58()}, main token ${mint.toBase58()}, creator fees waiting ${sol(vault)} SOL`);
  if (vault >= BigInt(o.minCollect)) {
    await run("collect", await sdk.collectCoinCreatorFeeInstructions(burner.publicKey, burner.publicKey), [], { lamports: vault.toString() });
  } else {
    log(`collect: below ${sol(o.minCollect)} SOL, skipped`);
  }

  // 2. buy
  const balance = await fresh((c) => connection.getBalance(burner.publicKey, c));
  const simulatedCollect = o.send || vault < BigInt(o.minCollect) ? 0n : vault; // a dry run plans as if the collect had landed
  // Only collected creator fees are ever spent: the ledger (burns.jsonl) holds every collect and buy of this
  // network and main token. The burner's own funding (for transaction fees) is never used to buy.
  const ledger = readLedger(o.network, mint.toBase58());
  const unspentFees = ledger.collected - ledger.spent + simulatedCollect;
  const byBalance = BigInt(balance) + simulatedCollect - BigInt(o.reserve);
  const spend = unspentFees < byBalance ? unspentFees : byBalance;
  log(`fees collected ${sol(ledger.collected)} SOL, spent on buys ${sol(ledger.spent)} SOL, available ${sol(spend > 0n ? spend : 0n)} SOL`);
  if (spend >= BigInt(o.minBuy)) {
    const state = await sdk.fetchBuyState(mint, burner.publicKey);
    if (!state.bondingCurve.complete) {
      const [global, feeConfig] = await Promise.all([sdk.fetchGlobal(), sdk.fetchFeeConfig()]);
      const quoteAmount = new BN(spend.toString()).muln(100).divn(100 + Math.ceil(o.slippagePct)); // max cost stays within spend
      const amount = getBuyTokenAmountFromSolAmount({
        global, feeConfig, mintSupply: state.bondingCurve.tokenTotalSupply, bondingCurve: state.bondingCurve, amount: quoteAmount,
        quoteMint: state.quoteMint,
      });
      const ixs = await PUMP_SDK.buyV2Instructions({
        global, bondingCurveAccountInfo: state.bondingCurveAccountInfo, bondingCurve: state.bondingCurve,
        associatedUserAccountInfo: state.associatedUserAccountInfo, mint, user: burner.publicKey, amount, quoteAmount,
        slippage: o.slippagePct, quoteTokenProgram: state.quoteTokenProgram,
      });
      log(`buy: ${sol(quoteAmount.toString())} SOL on the pump curve for ~${amount.toString()} base units`);
      if (o.send || simulatedCollect === 0n) {
        await run("buy", [ComputeBudgetProgram.setComputeUnitLimit({ units: 250_000 }), ...ixs], [], { lamports: quoteAmount.toString(), venue: "pump-curve" });
      } else {
        log("buy: not simulated (needs the collect to land first)");
      }
    } else if (o.network === "mainnet") {
      const amount = spend * 100n / BigInt(100 + Math.ceil(o.slippagePct));
      const { instructions, lookupTables, minOut } = await jupiterBuy(connection, { outputMint: mint, amount, owner: burner.publicKey, slippageBps: Math.round(o.slippagePct * 100) });
      log(`buy: ${sol(amount)} SOL via Jupiter (the main token has migrated), at least ${minOut} base units`);
      // The route comes from an outside service: before signing, the simulated result must be a buy of the
      // main token into the burner's own account, paid with at most the planned SOL (+ fees and rent).
      const mintOwner = (await connection.getAccountInfo(mint, "confirmed")).owner;
      const ata = getAssociatedTokenAddressSync(mint, burner.publicKey, false, mintOwner);
      const tokenBefore = await connection.getTokenAccountBalance(ata, "confirmed").then((r) => BigInt(r.value.amount)).catch(() => 0n);
      const watch = {
        addresses: [burner.publicKey, ata],
        check: ([payerAfter, ataAfter]) => {
          const spent = BigInt(balance) - BigInt(payerAfter ? payerAfter.lamports : 0);
          if (spent > amount + BigInt(JUPITER_OVERHEAD_LAMPORTS)) throw new Error(`Jupiter route would take ${spent} lamports, planned ${amount}; refusing`);
          const got = ataAfter ? Buffer.from(ataAfter.data[0], "base64").readBigUInt64LE(64) - tokenBefore : 0n;
          if (got < minOut) throw new Error(`Jupiter route would deliver ${got} main-token units to the burner, quoted at least ${minOut}; refusing`);
        },
      };
      if (o.send || simulatedCollect === 0n) await run("buy", instructions, lookupTables, { lamports: amount.toString(), venue: "jupiter" }, watch);
      else log("buy: not simulated (needs the collect to land first)");
    } else {
      log("buy: the devnet main token migrated; Jupiter has no devnet routes, skipped");
    }
  } else {
    log(`buy: ${sol(spend > 0n ? spend : 0n)} SOL of collected fees available, below ${sol(o.minBuy)}, skipped`);
  }

  // 3. burn everything the burner holds of the main token
  const mintInfo = await fresh((c) => connection.getParsedAccountInfo(mint, c));
  const tokenProgram = mintInfo.value.owner;
  const decimals = mintInfo.value.data.parsed.info.decimals;
  const ata = getAssociatedTokenAddressSync(mint, burner.publicKey, false, tokenProgram);
  const ataInfo = await fresh((c) => connection.getParsedAccountInfo(ata, c));
  const held = ataInfo.value ? BigInt(ataInfo.value.data.parsed.info.tokenAmount.amount) : 0n;
  if (held > 0n) {
    await run("burn", [createBurnCheckedInstruction(ata, mint, burner.publicKey, held, decimals, [], tokenProgram)], [], { tokens: held.toString(), decimals });
  } else {
    log("burn: nothing to burn");
  }
}

// What a Jupiter buy may do outside its own program: wrap SOL into the burner's own WSOL account,
// create the burner's own token accounts, sync and close (to the burner) the WSOL account. Anything else
// (approve, set authority, transfers out, ...) is refused before signing.
function checkJupiterInstruction(ix, owner) {
  const program = ix.programId.toBase58();
  const me = owner.toBase58();
  const key = (i) => (ix.keys[i] ? ix.keys[i].pubkey.toBase58() : null);
  const refuse = (why) => {
    throw new Error(`Jupiter route: ${why} (${program}); refusing`);
  };
  if (!JUPITER_ALLOWED_PROGRAMS.has(program)) refuse("calls a program outside the allow-list");
  if (program === "JUP6LkbZbjS1jKKwapdHNy74zcZ3tLUZoi5QNyVTaV4" || program === "ComputeBudget111111111111111111111111111111") return;
  if (program === "11111111111111111111111111111111") {
    // only Transfer (index 2) from the burner into its own WSOL associated account
    const wsolAta = getAssociatedTokenAddressSync(new PublicKey(WSOL), owner, false).toBase58();
    if (ix.data.length < 4 || ix.data.readUInt32LE(0) !== 2 || key(0) !== me || key(1) !== wsolAta) refuse("system instruction other than wrapping SOL");
    return;
  }
  if (program === "ATokenGPvbdGVxr1b2hvZbsiqW5xWH25efTNsLJA8knL") {
    // Create (empty data or 0) / CreateIdempotent (1) of an account owned by the burner
    if (!(ix.data.length === 0 || ix.data[0] === 0 || ix.data[0] === 1) || key(2) !== me) refuse("token account for someone else");
    return;
  }
  // SPL Token / Token-2022: SyncNative (17), or CloseAccount (9) of a burner account back to the burner
  const op = ix.data[0];
  if (op === 17) return;
  if (op === 9 && key(1) === me && key(2) === me) return;
  refuse(`token instruction ${op}`);
}

async function jupiterBuy(connection, { outputMint, amount, owner, slippageBps }) {
  const base = (process.env.JUPITER_URL || "https://lite-api.jup.ag/swap/v1").replace(/\/$/, "");
  const params = new URLSearchParams({ inputMint: WSOL, outputMint: outputMint.toBase58(), amount: amount.toString(), slippageBps: String(slippageBps) });
  const quote = await (await fetch(`${base}/quote?${params}`, { signal: AbortSignal.timeout(10_000) })).json();
  if (!quote || !quote.outAmount) throw new Error(`Jupiter found no route: ${JSON.stringify(quote).slice(0, 200)}`);
  const res = await (await fetch(`${base}/swap-instructions`, {
    method: "POST", headers: { "content-type": "application/json" }, signal: AbortSignal.timeout(15_000),
    body: JSON.stringify({ quoteResponse: quote, userPublicKey: owner.toBase58(), wrapAndUnwrapSol: true, dynamicComputeUnitLimit: true, useSharedAccounts: false }),
  })).json();
  if (!res || !res.swapInstruction) throw new Error(`Jupiter returned no swap: ${JSON.stringify(res).slice(0, 200)}`);
  const toIx = (ix) => new TransactionInstruction({
    programId: new PublicKey(ix.programId), data: Buffer.from(ix.data, "base64"),
    keys: ix.accounts.map((k) => ({ pubkey: new PublicKey(k.pubkey), isSigner: k.isSigner, isWritable: k.isWritable })),
  });
  const instructions = [...(res.computeBudgetInstructions || []), ...(res.setupInstructions || []), res.swapInstruction,
    ...(res.cleanupInstruction ? [res.cleanupInstruction] : [])].map(toIx);
  for (const ix of instructions) checkJupiterInstruction(ix, owner);
  const lookupTables = [];
  for (const address of res.addressLookupTableAddresses || []) {
    const t = (await connection.getAddressLookupTable(new PublicKey(address))).value;
    if (t) lookupTables.push(new AddressLookupTableAccount({ key: t.key, state: t.state }));
  }
  return { instructions, lookupTables, minOut: BigInt(quote.otherAmountThreshold || quote.outAmount) };
}

if (require.main === module) {
  main().catch((error) => {
    console.error(`burn: ${error.message || error}`);
    process.exit(1);
  });
}

module.exports = { checkJupiterInstruction, jupiterBuy };
