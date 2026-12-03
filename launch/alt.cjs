// The launchpad's address lookup table: the accounts every paired launch shares, so a create_v2 with
// Holder Rewards + the main token's pump quote accounts + the launch memo fits one 1232-byte packet.
//
//   node launch/alt.cjs plan   [--network N]     address set, what the current table lacks, cost; sends nothing
//   node launch/alt.cjs create [--network N] --send   new table owned and paid by the sealer, extended with the set
//   node launch/alt.cjs extend [--network N] --send   add what the configured table lacks (e.g. after the
//                                                      main token migrated and its pool accounts joined)
//
// The set: accounts that appear in two launch builds with different random mints and launchers (so
// nothing per-coin), minus signers and invoked programs (those must stay static keys). The table's
// address is written as LOOKUP_TABLE= into private/launchpad.env, where launch/server.cjs reads it.
// Mainnet sends need QP_ALLOW_MAINNET=1 and a typed SEND after the simulated cost is shown.
"use strict";
const fs = require("node:fs");
const path = require("node:path");
const readline = require("node:readline");
const {
  AddressLookupTableProgram, Connection, Keypair, PublicKey, TransactionMessage, VersionedTransaction,
} = require("@solana/web3.js");
const { OnlinePumpSdk } = require("@pump-fun/pump-sdk");
const lib = require("./lib.cjs");

const ROOT = path.resolve(__dirname, "..");
const PRIVATE = path.join(ROOT, "private");
const ENV_FILE = path.join(PRIVATE, "launchpad.env");
// The cluster a send goes to is checked, not assumed from its label (a "devnet" run with a mainnet RPC
// would otherwise skip the mainnet guards).
const GENESIS = { mainnet: "5eykt4UsFv8P8NJdTREpY1vzqKqZKvdpKuc147dw2N9d", devnet: "EtWTRABZaYq6iMfeYKouRu166VU2xqa1wcaWoxPkrZBG" };
async function requireCluster(connection, network) {
  const genesis = await connection.getGenesisHash();
  if (genesis !== GENESIS[network]) throw new Error(`the RPC is not ${network} (genesis ${genesis})`);
}

const MAX_PER_EXTEND = 20; // keeps each extend transaction well under the packet size

function readEnv() {
  const out = {};
  if (fs.existsSync(ENV_FILE)) {
    for (const line of fs.readFileSync(ENV_FILE, "utf8").split("\n")) {
      const m = line.match(/^\s*([A-Z0-9_]+)\s*=\s*(.*?)\s*$/);
      if (m) out[m[1]] = m[2];
    }
  }
  return out;
}

function writeEnvKey(key, value) {
  const lines = fs.existsSync(ENV_FILE) ? fs.readFileSync(ENV_FILE, "utf8").split("\n").filter((l) => l !== "") : [];
  const kept = lines.filter((l) => !l.startsWith(`${key}=`));
  kept.push(`${key}=${value}`);
  fs.writeFileSync(ENV_FILE, `${kept.join("\n")}\n`, { mode: 0o600 });
}

function readSeals() {
  const all = {};
  for (const file of [path.join(ROOT, "seals.json"), path.join(PRIVATE, "seals-test.json")]) {
    if (fs.existsSync(file)) Object.assign(all, JSON.parse(fs.readFileSync(file, "utf8")));
  }
  return all;
}

function args() {
  const a = process.argv.slice(2);
  const opt = (name) => {
    const i = a.indexOf(name);
    return i >= 0 ? a[i + 1] : undefined;
  };
  return { cmd: a[0], network: opt("--network"), send: a.includes("--send"), rpc: opt("--rpc") };
}

async function ask(question) {
  const rl = readline.createInterface({ input: process.stdin, output: process.stdout });
  return new Promise((resolve) => rl.question(question, (answer) => {
    rl.close();
    resolve(answer.trim());
  }));
}

async function addressSet(sdk, { mainToken, sealer }) {
  const resolved = await sdk.resolveQuoteMint(new PublicKey(mainToken));
  if (resolved.source !== "pumpCoin" || !resolved.pumpQuote) throw new Error(`${mainToken} cannot be a pump quote right now`);
  const quote = { mint: new PublicKey(mainToken), tokenProgram: resolved.quoteTokenProgram, pumpQuote: resolved.pumpQuote.accounts };
  const build = async () => {
    const mint = Keypair.generate().publicKey;
    const launcher = Keypair.generate().publicKey;
    const ixs = await lib.launchInstructions({ mint, name: "x", symbol: "x", uri: "x", launcher, sealer, memo: "x", holderReward: true, quote });
    const programs = new Set(ixs.map((i) => i.programId.toBase58()));
    const keys = ixs.flatMap((i) => i.keys.filter((k) => !k.isSigner).map((k) => k.pubkey.toBase58()));
    return new Set(keys.filter((k) => !programs.has(k)));
  };
  const [a, b] = [await build(), await build()];
  return { addresses: [...a].filter((k) => b.has(k)).sort(), depth: resolved.pumpQuote.depth };
}

async function main() {
  const { cmd, network: netArg, send, rpc } = args();
  if (!["plan", "create", "extend"].includes(cmd)) throw new Error("usage: node launch/alt.cjs plan|create|extend [--network devnet|mainnet] [--send]");
  const env = { ...readEnv(), ...process.env };
  const network = netArg || env.NETWORK || "devnet";
  if (!["devnet", "mainnet"].includes(network)) throw new Error("--network devnet|mainnet");
  const rpcUrl = rpc || (network === (env.NETWORK || "devnet") ? env.RPC_URL : undefined) || process.env[network === "mainnet" ? "MAINNET_RPC_URL" : "DEVNET_RPC_URL"]
    || (network === "mainnet" ? "https://api.mainnet-beta.solana.com" : "https://api.devnet.solana.com");
  const connection = new Connection(rpcUrl, "confirmed");
  await requireCluster(connection, network);
  const sdk = new OnlinePumpSdk(connection);
  const sealer = Keypair.fromSecretKey(Uint8Array.from(JSON.parse(fs.readFileSync(path.join(PRIVATE, `sealer-${network}.json`), "utf8"))));
  const main = Object.values(readSeals()).find((s) => s.mainPool && s.network === network);
  if (!main || !main.mainToken) throw new Error(`no main token on ${network} yet (launch/launch.py --main-token first)`);
  if (network === "mainnet" && main.dryRun) throw new Error("the mainnet main pool is a dry run; refusing");

  const { addresses, depth } = await addressSet(sdk, { mainToken: main.mainToken, sealer: sealer.publicKey });
  const configured = env.LOOKUP_TABLE && (env.NETWORK || "devnet") === network ? env.LOOKUP_TABLE : "";
  let existing = [];
  if (configured) {
    const t = await connection.getAddressLookupTable(new PublicKey(configured));
    if (!t.value) throw new Error(`configured LOOKUP_TABLE ${configured} not found on ${network}`);
    if (!t.value.state.authority || !t.value.state.authority.equals(sealer.publicKey)) throw new Error("configured table's authority is not the sealer");
    existing = t.value.state.addresses.map(String);
  }
  const missing = addresses.filter((k) => !existing.includes(k));
  console.log(`Network     : ${network}, main token ${main.mainToken} (quote depth ${depth})`);
  console.log(`Shared set  : ${addresses.length} addresses`);
  for (const k of addresses) console.log(`   ${existing.includes(k) ? "have" : "ADD "} ${k}`);
  console.log(`Table       : ${configured || "none configured"}; missing ${missing.length}`);
  if (cmd === "plan") return;
  if (cmd === "create" && configured) throw new Error(`a table is already configured (${configured}); use extend`);
  if (cmd === "extend" && !configured) throw new Error("no table configured; use create");
  if (cmd === "extend" && !missing.length) {
    console.log("Nothing to add.");
    return;
  }

  // Build every transaction first, simulate them, show the total cost, then (only if asked) send.
  const steps = [];
  let table = configured ? new PublicKey(configured) : null;
  if (cmd === "create") {
    // a slot the simulating and executing bank both hold in SlotHashes
    const recentSlot = (await connection.getSlot("confirmed")) - 2;
    const [ix, address] = AddressLookupTableProgram.createLookupTable({ authority: sealer.publicKey, payer: sealer.publicKey, recentSlot });
    table = address;
    steps.push({ label: "create", ixs: [ix] });
  }
  for (let i = 0; i < missing.length; i += MAX_PER_EXTEND) {
    const chunk = missing.slice(i, i + MAX_PER_EXTEND).map((k) => new PublicKey(k));
    const ix = AddressLookupTableProgram.extendLookupTable({ lookupTable: table, authority: sealer.publicKey, payer: sealer.publicKey, addresses: chunk });
    if (cmd === "create" && i === 0) steps[0].ixs.push(ix);
    else steps.push({ label: `extend ${chunk.length}`, ixs: [ix] });
  }
  const finalCount = existing.length + missing.length;
  const rentFor = async (count) => connection.getMinimumBalanceForRentExemption(56 + 32 * count);
  const rent = (await rentFor(finalCount)) - (existing.length ? await rentFor(existing.length) : 0);
  const fees = steps.length * 5000;
  const cost = rent + fees;
  const balance = await connection.getBalance(sealer.publicKey, "confirmed");
  console.log(`Plan        : ${steps.map((s) => s.label).join(", ")} -> table ${table.toBase58()} with ${finalCount} addresses`);
  console.log(`Cost        : rent ${rent} + fees ${fees} = ${cost} lamports (${(cost / 1e9).toFixed(6)} SOL); sealer ${sealer.publicKey.toBase58()} holds ${(balance / 1e9).toFixed(6)} SOL`);
  if (cmd === "create") {
    // only the create can be simulated before the table exists
    const { blockhash } = await connection.getLatestBlockhash("confirmed");
    const msg = new TransactionMessage({ payerKey: sealer.publicKey, recentBlockhash: blockhash, instructions: steps[0].ixs }).compileToV0Message();
    const sim = await connection.simulateTransaction(new VersionedTransaction(msg), { sigVerify: false, replaceRecentBlockhash: true });
    console.log(`Simulation  : ${sim.value.err ? `FAILED ${JSON.stringify(sim.value.err)}` : "OK"} (create${steps[0].ixs.length > 1 ? " + first extend" : ""})`);
    if (sim.value.err) {
      console.log((sim.value.logs || []).slice(-6).join("\n"));
      process.exit(1);
    }
  }
  if (!send) {
    console.log("Not sent    : add --send to create it");
    return;
  }
  if (balance < cost + 10_000) throw new Error("the sealer cannot pay this");
  if (network === "mainnet") {
    if (process.env.QP_ALLOW_MAINNET !== "1") throw new Error("Mainnet is off. Set QP_ALLOW_MAINNET=1 only with the owner's go.");
    if ((await ask(`Send ${steps.length} mainnet transaction(s) for ${(cost / 1e9).toFixed(6)} SOL? Type SEND: `)) !== "SEND") throw new Error("Not sent.");
  }
  for (const step of steps) {
    const { blockhash, lastValidBlockHeight } = await connection.getLatestBlockhash("confirmed");
    const msg = new TransactionMessage({ payerKey: sealer.publicKey, recentBlockhash: blockhash, instructions: step.ixs }).compileToV0Message();
    const txn = new VersionedTransaction(msg);
    txn.sign([sealer]);
    const sig = await connection.sendRawTransaction(txn.serialize(), { skipPreflight: false, maxRetries: 5 });
    const st = await connection.confirmTransaction({ signature: sig, blockhash, lastValidBlockHeight }, "finalized");
    if (st.value.err) throw new Error(`${step.label} failed: ${JSON.stringify(st.value.err)} (${sig})`);
    console.log(`Sent        : ${step.label} ${sig}`);
    if (step.label === "create") {
      if ((env.NETWORK || "devnet") === network) {
        writeEnvKey("LOOKUP_TABLE", table.toBase58());
        console.log(`Recorded    : LOOKUP_TABLE=${table.toBase58()} in private/launchpad.env (restart the launchpad API to load it)`);
      } else {
        console.log(`Table       : ${table.toBase58()} (private/launchpad.env is for ${env.NETWORK || "devnet"}: set LOOKUP_TABLE there when it switches to ${network})`);
      }
    }
  }
}

main().catch((error) => {
  console.error(`alt: ${error.message || error}`);
  process.exit(1);
});
