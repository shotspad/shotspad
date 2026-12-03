// shotspad launchpad API: anyone launches the next pool coin from their own wallet.
//
//   browser                                server (this file)                        chain
//     |-- POST /upload/image, /upload/metadata -> Pinata (IPFS)
//     |-- POST /launch/prepare ------------>| one reservation at a time (slices go out in order),
//     |   name, symbol, uri, launcher       | next ready slice, mint keypair from the rule,
//     |                                     | create_v2 (Holder Rewards, paired with the main
//     |                                     | token) + launch memo, simulated with the launcher
//     |<-- unsigned tx, launchId -----------| as payer
//     | wallet signs (the launcher pays everything)
//     |-- POST /launch/submit ------------->| exactly the prepared message? launcher signature
//     |                                     | valid? then the mint and the sealer sign, and it is
//     |                                     | broadcast until it lands or its blockhash expires -->|
//     |-- GET /launch/:id (poll) ---------->| landed -> slice launched, proof published
//
// The mint's private key never leaves this process: the browser only ever sees its public key and
// the mint's signature on a transaction the launcher already signed. A slice is revealed (proof
// published) only after its create transaction is finalized.
"use strict";
const crypto = require("node:crypto");
const fs = require("node:fs");
const http = require("node:http");
const path = require("node:path");
const { execFile } = require("node:child_process");
const { DatabaseSync } = require("node:sqlite");
const {
  Connection, Keypair, PublicKey, TransactionMessage, VersionedTransaction,
} = require("@solana/web3.js");
const { OnlinePumpSdk } = require("@pump-fun/pump-sdk");
const bs58mod = require("bs58");
const lib = require("./lib.cjs");
const { createMarket } = require("./market.cjs");

const bs58 = bs58mod.default || bs58mod;
const ROOT = path.resolve(__dirname, "..");
const PRIVATE = path.join(ROOT, "private");
const PROJECT = JSON.parse(fs.readFileSync(path.join(ROOT, "project.json"), "utf8"));
const RULE_TAG = `${PROJECT.name}/rule-v${PROJECT.ruleVersion}`;
const ED25519_SPKI_PREFIX = Buffer.from("302a300506032b6570032100", "hex");
const PACKET_DATA_SIZE = 1232;

// ---------- configuration (private/launchpad.env, KEY=VALUE) ----------
function readEnvFile(file) {
  const out = {};
  if (!fs.existsSync(file)) return out;
  for (const line of fs.readFileSync(file, "utf8").split("\n")) {
    const m = line.match(/^\s*([A-Z0-9_]+)\s*=\s*(.*?)\s*$/);
    if (m) out[m[1]] = m[2];
  }
  return out;
}
const env = { ...readEnvFile(path.join(PRIVATE, "launchpad.env")), ...process.env };
const cfg = {
  port: Number(env.PORT || 34360),
  network: env.NETWORK === "mainnet" ? "mainnet" : "devnet",
  poolJob: env.POOL_JOB || "",
  rpcUrl: env.RPC_URL || "https://api.devnet.solana.com",
  lookupTable: env.LOOKUP_TABLE || "",
  open: env.LAUNCHES_OPEN === "1",
  // devnet only: pump.fun has Holder Rewards off there and no main token exists, so test coins are SOL-paired
  devnetSolPairing: env.DEVNET_SOL_PAIRING === "1",
  gateway: (env.PUBLIC_IPFS_GATEWAY || "https://ipfs.io/ipfs/").replace(/\/?$/, "/"),
  allowedOrigins: (env.ALLOWED_ORIGINS || "https://shotspad.com").split(",").map((s) => s.trim()).filter(Boolean),
  reservationMs: Number(env.RESERVATION_MS || 75_000),
  python: path.join(ROOT, ".venv", "bin", "python"),
};
if (cfg.network === "mainnet" && cfg.devnetSolPairing) throw new Error("DEVNET_SOL_PAIRING is for devnet only");
const holderReward = cfg.network === "mainnet";

function readSecret(name) {
  return fs.readFileSync(path.join(PRIVATE, name), "utf8").trim();
}
const sealer = Keypair.fromSecretKey(Uint8Array.from(JSON.parse(readSecret(`sealer-${cfg.network}.json`))));
const pinataJwt = fs.existsSync(path.join(PRIVATE, "pinata-jwt")) ? readSecret("pinata-jwt") : "";
const connection = new Connection(cfg.rpcUrl, "confirmed");
const sdk = new OnlinePumpSdk(connection);

// ---------- database (shared with the Python tools) ----------
const db = new DatabaseSync(path.join(PRIVATE, "pool.db"));
db.exec("PRAGMA busy_timeout = 5000");
db.exec(`CREATE TABLE IF NOT EXISTS launch_requests (
  id TEXT PRIMARY KEY, job_id TEXT NOT NULL, slice_index INTEGER NOT NULL, mint TEXT NOT NULL, network TEXT NOT NULL,
  launcher TEXT NOT NULL, name TEXT NOT NULL, symbol TEXT NOT NULL, uri TEXT NOT NULL,
  blockhash TEXT NOT NULL, last_valid INTEGER NOT NULL, message_hash TEXT NOT NULL, expires_ms INTEGER NOT NULL,
  status TEXT NOT NULL,            -- prepared | sending | launched | expired | failed
  signature TEXT, signed_tx TEXT, error TEXT, ip TEXT, created_utc TEXT NOT NULL, updated_utc TEXT NOT NULL)`);
db.exec("CREATE INDEX IF NOT EXISTS launch_requests_status ON launch_requests (status)");

const nowIso = () => new Date().toISOString().replace(/\.\d+Z$/, "Z");
const one = (sql, ...args) => db.prepare(sql).get(...args);
const run = (sql, ...args) => db.prepare(sql).run(...args);
function tx(fn) {
  db.exec("BEGIN IMMEDIATE");
  try {
    const out = fn();
    db.exec("COMMIT");
    return out;
  } catch (error) {
    db.exec("ROLLBACK");
    throw error;
  }
}

class HttpError extends Error {
  constructor(status, message, code) {
    super(message);
    this.status = status;
    this.code = code;
  }
}

function log(...args) {
  console.log(nowIso(), ...args);
}

// Leaderboard and Holder Rewards figures (market.cjs); errors are logged without any URL (the RPC URL holds a key).
const market = createMarket({ connection, sdk, db, log: (m) => log(String(m).replace(/https?:\/\/\S+/g, "<url>")) });
function mainTokenMint() {
  const main = Object.values(readSeals()).find((s) => s.mainPool && s.network === cfg.network && s.mainToken);
  return main ? main.mainToken : null;
}

// ---------- seals: the pool, its sealer and the main token ----------
function readSeals() {
  const all = {};
  for (const file of [path.join(ROOT, "seals.json"), path.join(PRIVATE, "seals-test.json")]) {
    if (fs.existsSync(file)) Object.assign(all, JSON.parse(fs.readFileSync(file, "utf8")));
  }
  return all;
}

function poolState() {
  const seals = readSeals();
  const seal = seals[cfg.poolJob];
  if (!seal) throw new HttpError(503, "Launches are not available yet", "no_pool");
  if (seal.network !== cfg.network) throw new HttpError(503, "Launches are not available yet", "pool_network");
  if (seal.sealer && seal.sealer !== sealer.publicKey.toBase58()) throw new Error("the pool's sealer is not this server's sealer");
  if (cfg.network === "mainnet" && seal.dryRun) throw new Error("dry-run pools never launch on mainnet");
  const job = one("SELECT * FROM jobs WHERE job_id = ?", cfg.poolJob);
  if (!job || !job.seal_sig || !job.drand_randomness || job.merkle_root !== seal.root) throw new Error("pool database does not match its seal");
  let mainToken = null;
  if (!cfg.devnetSolPairing) {
    const main = Object.values(seals).find((s) => s.mainPool && s.network === cfg.network);
    if (!main || !main.mainToken) throw new HttpError(503, "The main token is not launched yet", "no_main_token");
    mainToken = main.mainToken;
  }
  return { seal, job, mainToken };
}

// ---------- the slice that goes next ----------
function nextSlot(job, seal) {
  const row = one("SELECT * FROM slots WHERE job_id = ? AND status IN ('new', 'ready', 'reserved') ORDER BY slice_index LIMIT 1", job.job_id);
  if (!row) throw new HttpError(410, "This pool is used up; the next pool opens soon", "pool_exhausted");
  if (seal.mainPool && row.slice_index === 0) throw new HttpError(503, "The main token is not launched yet", "no_main_token");
  if (row.status !== "ready") throw new HttpError(503, "The next coin address is still being prepared; try again in a few minutes", "slot_not_ready");
  return row;
}

function launchMemo(job, k, n) {
  return `${RULE_TAG} launch job=${job.job_id} slice=${k} round=${job.drand_round} n=${n} root=${job.merkle_root}`;
}

// ---------- reservations ----------
// A prepared request holds the reservation until its blockhash can no longer land; settle() then looks
// on chain whether the launcher broadcast it without /launch/submit, and only then frees the slice.
function activeReservation() {
  return one("SELECT id, status, expires_ms FROM launch_requests WHERE status IN ('prepared', 'sending') ORDER BY created_utc LIMIT 1");
}

// ---------- input checks ----------
function text(value, max, label) {
  const s = typeof value === "string" ? value.trim() : "";
  if (!s) throw new HttpError(400, `${label} is required`);
  if ([...s].length > max) throw new HttpError(400, `${label} is at most ${max} characters`);
  if (/[\u0000-\u001f\u007f]/.test(s)) throw new HttpError(400, `${label} has control characters`);
  return s;
}

function walletKey(value) {
  let key;
  try {
    key = new PublicKey(String(value || ""));
  } catch {
    throw new HttpError(400, "Connect a Solana wallet");
  }
  if (!PublicKey.isOnCurve(key.toBytes())) throw new HttpError(400, "The launcher must be a wallet address");
  return key;
}

function metadataUri(value) {
  const s = text(value, 200, "Metadata");
  const cid = s.startsWith(cfg.gateway) ? s.slice(cfg.gateway.length) : "";
  if (!/^[A-Za-z0-9]{20,100}$/.test(cid)) throw new HttpError(400, "Upload the coin's metadata first");
  return s;
}

// ---------- rate limits (per client IP, in memory) ----------
const buckets = new Map();
function limit(kind, ip, max, windowMs) {
  const key = `${kind}:${ip}`;
  const now = Date.now();
  if (buckets.size > 20_000) buckets.clear();
  const b = buckets.get(key);
  if (!b || now - b.start >= windowMs) {
    buckets.set(key, { start: now, count: 1 });
    return;
  }
  if (b.count >= max) throw new HttpError(429, "Too many requests; wait a minute and try again", "rate_limited");
  b.count += 1;
}

// ---------- lookup table (mainnet: a paired launch does not fit one packet without it) ----------
let tableCache = null;
async function lookupTable() {
  if (!cfg.lookupTable) return null;
  if (tableCache && Date.now() - tableCache.at < 600_000) return tableCache.value;
  const res = await connection.getAddressLookupTable(new PublicKey(cfg.lookupTable));
  if (!res.value) throw new Error("configured lookup table not found");
  tableCache = { at: Date.now(), value: res.value };
  return res.value;
}

function sha256Hex(bytes) {
  return crypto.createHash("sha256").update(bytes).digest("hex");
}

function verifySig(pubkey, message, signature) {
  const key = crypto.createPublicKey({ key: Buffer.concat([ED25519_SPKI_PREFIX, pubkey.toBuffer()]), format: "der", type: "spki" });
  return crypto.verify(null, message, key, Buffer.from(signature));
}

// ---------- prepare ----------
let preparing = false;
async function prepare(body, ip) {
  if (!cfg.open) throw new HttpError(503, "Launches are paused", "paused");
  limit("prepare", ip, 6, 600_000);
  const name = text(body.name, 32, "Name");
  const symbol = text(body.symbol, 10, "Ticker");
  const uri = metadataUri(body.uri);
  const launcher = walletKey(body.launcher);
  if (preparing) throw new HttpError(429, "Another launch is being prepared; try again in a few seconds", "busy");
  preparing = true;
  try {
    const active = activeReservation();
    if (active) {
      const wait = Math.max(5, Math.ceil(((active.status === "prepared" ? active.expires_ms : Date.now() + 60_000) - Date.now()) / 1000));
      throw new HttpError(429, `Another coin is launching right now (coins go out one at a time, in order). Try again in about ${wait} s`, "busy");
    }
    const { seal, job, mainToken } = poolState();
    const slot = nextSlot(job, seal);
    const k = slot.slice_index;
    const mint = lib.mintKeypair(JSON.parse(slot.bitstrings), job.drand_randomness, slot.counter);
    if (mint.publicKey.toBase58() !== slot.mint) throw new Error(`slice ${k}: stored mint does not match the rule`);
    if (launcher.equals(sealer.publicKey)) throw new HttpError(400, "The launcher must be your own wallet");

    let quote = null;
    if (mainToken) {
      const resolved = await sdk.resolveQuoteMint(new PublicKey(mainToken));
      if (resolved.source !== "pumpCoin" || !resolved.pumpQuote) throw new HttpError(503, "The main token cannot be paired with right now", "quote_unavailable");
      quote = { mint: new PublicKey(mainToken), tokenProgram: resolved.quoteTokenProgram, pumpQuote: resolved.pumpQuote.accounts };
    }
    const instructions = await lib.launchInstructions({
      mint: mint.publicKey, name, symbol, uri, launcher, sealer: sealer.publicKey, memo: launchMemo(job, k, slot.counter), holderReward, quote,
    });
    const table = await lookupTable();
    const { blockhash, lastValidBlockHeight } = await connection.getLatestBlockhash("confirmed");
    const message = new TransactionMessage({ payerKey: launcher, recentBlockhash: blockhash, instructions }).compileToV0Message(table ? [table] : []);
    let messageBytes;
    try {
      messageBytes = Buffer.from(message.serialize());
    } catch (error) {
      if (error instanceof RangeError) throw new HttpError(503, "This launch does not fit one transaction yet (lookup table missing)", "too_large");
      throw error;
    }
    const size = 1 + 64 * message.header.numRequiredSignatures + messageBytes.length;
    if (size > PACKET_DATA_SIZE) throw new HttpError(503, "This launch does not fit one transaction yet (lookup table missing)", "too_large");
    const signers = message.staticAccountKeys.slice(0, message.header.numRequiredSignatures).map(String);
    const expectedSigners = [launcher, mint.publicKey, sealer.publicKey].map(String);
    if (signers[0] !== launcher.toBase58() || signers.length !== 3 || !expectedSigners.every((s) => signers.includes(s))) {
      throw new Error("unexpected signer set");
    }

    // Simulated with the launcher as payer before the wallet sees it: a failing launch is refused here.
    const unsigned = new VersionedTransaction(message);
    const before = await connection.getBalance(launcher, "confirmed");
    const sim = await connection.simulateTransaction(unsigned, {
      sigVerify: false, replaceRecentBlockhash: false, commitment: "confirmed", accounts: { encoding: "base64", addresses: [launcher.toBase58()] },
    });
    if (sim.value.err) {
      const logs = (sim.value.logs || []).join("\n");
      log("prepare: simulation failed", JSON.stringify(sim.value.err), logs.slice(-600));
      if (/insufficient lamports|InsufficientFunds|0x1\b/.test(logs) || JSON.stringify(sim.value.err).includes("InsufficientFundsForRent") || before < 10_000_000) {
        throw new HttpError(400, "Your wallet needs about 0.01 SOL to launch", "insufficient_funds");
      }
      throw new HttpError(502, "The launch would fail on chain right now; try again shortly", "simulation_failed");
    }
    const after = sim.value.accounts?.[0]?.lamports;
    const costLamports = after == null ? null : before - after;
    // Mint and sealer sign before the wallet sees it: wallets (Phantom mobile) rewrite a transaction nobody
    // else signed yet (extra guard / priority-fee instructions), and a rewritten message is refused at submit.
    // Without the launcher's signature as fee payer it cannot land, and it can only create this coin. A
    // launcher may still broadcast it without /launch/submit: settle() finds such landings on chain.
    unsigned.sign([mint, sealer]);

    const id = crypto.randomUUID();
    tx(() => {
      if (one("SELECT 1 FROM launch_requests WHERE status IN ('prepared', 'sending')")) throw new HttpError(429, "Another coin is launching right now; try again shortly", "busy");
      run(`INSERT INTO launch_requests (id, job_id, slice_index, mint, network, launcher, name, symbol, uri, blockhash, last_valid, message_hash, expires_ms,
             status, ip, created_utc, updated_utc) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'prepared', ?, ?, ?)`,
      id, job.job_id, k, slot.mint, cfg.network, launcher.toBase58(), name, symbol, uri, blockhash, lastValidBlockHeight, sha256Hex(messageBytes),
      Date.now() + cfg.reservationMs, ip, nowIso(), nowIso());
    });
    log("prepared", id, `slice ${k}`, slot.mint, launcher.toBase58(), `${size} bytes`, `${sim.value.unitsConsumed} CU`);
    return {
      launchId: id, mint: slot.mint, slice: k, transaction: Buffer.from(unsigned.serialize()).toString("base64"),
      costLamports, expiresInSeconds: Math.floor(cfg.reservationMs / 1000), network: cfg.network,
      pairedWith: mainToken, holderRewards: holderReward,
    };
  } finally {
    preparing = false;
  }
}

// ---------- submit ----------
async function submit(body) {
  const id = String(body.launchId || "");
  const request = one("SELECT * FROM launch_requests WHERE id = ?", id);
  if (!request) throw new HttpError(404, "Unknown launch");
  if (request.status === "sending" || request.status === "launched") return status(id);
  if (request.status !== "prepared" || request.expires_ms < Date.now()) throw new HttpError(410, "This launch expired; start again", "expired");

  let transaction;
  try {
    const bytes = Buffer.from(String(body.transaction || ""), "base64");
    if (!bytes.length || bytes.length > PACKET_DATA_SIZE) throw new Error("size");
    transaction = VersionedTransaction.deserialize(bytes);
  } catch {
    throw new HttpError(400, "Send the transaction your wallet signed");
  }
  const message = transaction.message;
  const messageBytes = Buffer.from(message.serialize());
  if (sha256Hex(messageBytes) !== request.message_hash) {
    throw new HttpError(400, "The signed transaction is not the one prepared for this launch (did the wallet change it?)", "message_changed");
  }
  const keys = message.staticAccountKeys;
  if (keys[0].toBase58() !== request.launcher || !verifySig(keys[0], messageBytes, transaction.signatures[0])) {
    throw new HttpError(400, "The launcher's signature is missing or invalid", "bad_signature");
  }

  // Only now, for exactly this message signed by its launcher: the mint and the sealer sign.
  const job = one("SELECT * FROM jobs WHERE job_id = ?", request.job_id);
  const slot = one("SELECT * FROM slots WHERE job_id = ? AND slice_index = ?", request.job_id, request.slice_index);
  const mint = lib.mintKeypair(JSON.parse(slot.bitstrings), job.drand_randomness, slot.counter);
  if (mint.publicKey.toBase58() !== request.mint) throw new Error("mint mismatch at submit");
  transaction.sign([mint, sealer]);
  for (let i = 0; i < message.header.numRequiredSignatures; i += 1) {
    if (!verifySig(keys[i], messageBytes, transaction.signatures[i])) throw new Error(`signature ${i} invalid after co-signing`);
  }
  const signature = bs58.encode(Buffer.from(transaction.signatures[0]));
  const signed = Buffer.from(transaction.serialize()).toString("base64");

  tx(() => {
    const changed = run("UPDATE launch_requests SET status = 'sending', signature = ?, signed_tx = ?, updated_utc = ? WHERE id = ? AND status = 'prepared'",
      signature, signed, nowIso(), id).changes;
    if (!changed) throw new HttpError(409, "This launch was already submitted", "already_submitted");
    const slotChanged = run("UPDATE slots SET status = 'reserved', name = ?, symbol = ?, uri = ? WHERE job_id = ? AND slice_index = ? AND status = 'ready'",
      request.name, request.symbol, request.uri, request.job_id, request.slice_index).changes;
    if (!slotChanged) throw new Error(`slice ${request.slice_index} is no longer ready`);
  });
  log("submitted", id, signature);
  broadcast(signed).catch((error) => log("broadcast error", id, String(error.message || error)));
  return status(id);
}

async function broadcast(signedBase64) {
  await connection.sendRawTransaction(Buffer.from(signedBase64, "base64"), { skipPreflight: true, maxRetries: 0 });
}

// ---------- settle: sending -> launched / expired ----------
let settling = false;
async function settle() {
  if (settling) return;
  settling = true;
  try {
    await settlePrepared();
    const rows = db.prepare("SELECT * FROM launch_requests WHERE status = 'sending'").all();
    if (!rows.length) return;
    const statuses = (await connection.getSignatureStatuses(rows.map((r) => r.signature), { searchTransactionHistory: true })).value;
    const height = await connection.getBlockHeight("confirmed");
    for (let i = 0; i < rows.length; i += 1) {
      const r = rows[i];
      const st = statuses[i];
      if (st && st.err) {
        tx(() => {
          run("UPDATE launch_requests SET status = 'failed', error = ?, updated_utc = ? WHERE id = ?", JSON.stringify(st.err), nowIso(), r.id);
          run("UPDATE slots SET status = 'ready' WHERE job_id = ? AND slice_index = ? AND status = 'reserved'", r.job_id, r.slice_index);
        });
        log("failed on chain", r.id, r.signature, JSON.stringify(st.err));
      } else if (st && st.confirmationStatus === "finalized") {
        await landed(r);
      } else if (!st && height > r.last_valid + 10) {
        // past its blockhash and never seen: it can no longer land
        tx(() => {
          run("UPDATE launch_requests SET status = 'expired', error = 'not landed before the blockhash expired', updated_utc = ? WHERE id = ?", nowIso(), r.id);
          run("UPDATE slots SET status = 'ready' WHERE job_id = ? AND slice_index = ? AND status = 'reserved'", r.job_id, r.slice_index);
        });
        log("expired unlanded", r.id, r.signature);
      } else if (!st || st.confirmationStatus === "processed") {
        broadcast(r.signed_tx).catch(() => {});
      }
    }
  } catch (error) {
    log("settle error", String(error.message || error));
  } finally {
    settling = false;
  }
}

async function settlePrepared() {
  const rows = db.prepare("SELECT * FROM launch_requests WHERE status = 'prepared'").all();
  if (!rows.length) return;
  const height = await connection.getBlockHeight("confirmed");
  for (const r of rows) {
    if (height <= r.last_valid + 10) continue;
    const sigs = await connection.getSignaturesForAddress(new PublicKey(r.mint), { limit: 20 }, "finalized");
    const create = sigs.filter((x) => !x.err).pop(); // oldest successful: the create
    if (create) {
      log("landed without submit", r.id, create.signature);
      await landed({ ...r, signature: create.signature });
    } else if (!(await connection.getAccountInfo(new PublicKey(r.mint), "confirmed"))) {
      run("UPDATE launch_requests SET status = 'expired', updated_utc = ? WHERE id = ? AND status = 'prepared'", nowIso(), r.id);
    }
  }
}

async function landed(r) {
  tx(() => {
    run("UPDATE slots SET status = 'launched', launch_sig = ?, launch_network = ?, launched_utc = ? WHERE job_id = ? AND slice_index = ?",
      r.signature, r.network, nowIso(), r.job_id, r.slice_index);
    run("UPDATE launch_requests SET status = 'launched', signature = ?, updated_utc = ? WHERE id = ?", r.signature, nowIso(), r.id);
  });
  log("launched", r.id, `slice ${r.slice_index}`, r.mint, r.signature);
  publish(r.job_id, r.slice_index);
}

function publish(jobId, k) {
  execFile(cfg.python, [path.join(ROOT, "site", "build.py"), jobId, String(k)], { cwd: ROOT, timeout: 120_000 }, (error, stdout, stderr) => {
    if (error) log("publish failed", jobId, k, String(stderr || error.message).slice(-400));
    else log("published", stdout.trim());
  });
}

function status(id) {
  const r = one("SELECT id, mint, slice_index, status, signature, error, name, symbol FROM launch_requests WHERE id = ?", id);
  if (!r) throw new HttpError(404, "Unknown launch");
  return { launchId: r.id, mint: r.mint, slice: r.slice_index, status: r.status, signature: r.signature, error: r.error, name: r.name, symbol: r.symbol };
}

// ---------- uploads (Pinata) ----------
const IMAGE_TYPES = {
  "image/png": (b) => b.subarray(0, 8).equals(Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a])),
  "image/jpeg": (b) => b[0] === 0xff && b[1] === 0xd8 && b[2] === 0xff,
  "image/gif": (b) => b.subarray(0, 4).toString("latin1") === "GIF8",
  "image/webp": (b) => b.subarray(0, 4).toString("latin1") === "RIFF" && b.subarray(8, 12).toString("latin1") === "WEBP",
};

async function pin(bytes, type, filename) {
  if (!pinataJwt) throw new HttpError(503, "Uploads are not configured", "no_storage");
  const form = new FormData();
  form.append("file", new Blob([bytes], { type }), filename);
  form.append("network", "public");
  form.append("name", filename);
  const res = await fetch("https://uploads.pinata.cloud/v3/files", { method: "POST", headers: { Authorization: `Bearer ${pinataJwt}` }, body: form });
  if (!res.ok) {
    log("pinata rejected", res.status);
    throw new HttpError(502, "The upload service rejected the file", "upload_failed");
  }
  const out = await res.json();
  const cid = String(out?.data?.cid || out?.cid || "");
  if (!/^[A-Za-z0-9]{20,100}$/.test(cid)) throw new HttpError(502, "The upload service gave no file id", "upload_failed");
  return `${cfg.gateway}${cid}`;
}

async function uploadImage(req, raw, ip) {
  limit("upload", ip, 10, 60_000);
  const type = String(req.headers["content-type"] || "").split(";")[0].trim().toLowerCase();
  const check = IMAGE_TYPES[type];
  if (!check) throw new HttpError(400, "Use a PNG, JPEG, GIF or WebP image");
  if (!raw.length) throw new HttpError(400, "Choose an image");
  if (!check(raw)) throw new HttpError(400, "The file is not the image type it claims");
  const ext = type.split("/")[1].replace("jpeg", "jpg");
  return { imageUrl: await pin(raw, type, `${sha256Hex(raw).slice(0, 16)}.${ext}`) };
}

function optionalHttps(value) {
  const s = typeof value === "string" ? value.trim().slice(0, 200) : "";
  if (!s) return "";
  try {
    const url = new URL(s);
    return url.protocol === "https:" ? url.href : "";
  } catch {
    return "";
  }
}

async function uploadMetadata(body, ip) {
  limit("upload", ip, 10, 60_000);
  const name = text(body.name, 32, "Name");
  const symbol = text(body.symbol, 10, "Ticker");
  const image = typeof body.image === "string" ? body.image.trim() : "";
  if (!image.startsWith(cfg.gateway)) throw new HttpError(400, "Upload an image first");
  const description = typeof body.description === "string" ? body.description.trim().slice(0, 1000) : "";
  const metadata = {
    name, symbol, description, image, showName: true, createdOn: PROJECT.siteUrl,
    ...Object.fromEntries(["twitter", "telegram", "website"].map((k) => [k, optionalHttps(body[k])]).filter(([, v]) => v)),
  };
  const uri = await pin(Buffer.from(JSON.stringify(metadata)), "application/json", `${sha256Hex(Buffer.from(symbol)).slice(0, 8)}-metadata.json`);
  return { uri, metadata };
}

// ---------- read endpoints ----------
function publicConfig() {
  let state = null;
  let reason = null;
  try {
    const { seal, job, mainToken } = poolState();
    const next = one("SELECT slice_index, status FROM slots WHERE job_id = ? AND status IN ('new', 'ready', 'reserved') ORDER BY slice_index LIMIT 1", job.job_id);
    const launched = one("SELECT COUNT(*) n FROM slots WHERE job_id = ? AND status = 'launched'", job.job_id).n;
    state = { pool: job.job_id, slices: seal.slices, launched, nextSlice: next ? next.slice_index : null, mainToken };
  } catch (error) {
    reason = error instanceof HttpError ? error.message : "Launches are not available yet";
  }
  const active = activeReservation();
  return {
    network: cfg.network, open: cfg.open && !reason, reason, holderRewards: holderReward, busy: Boolean(active),
    sealer: sealer.publicKey.toBase58(), ...state,
  };
}

function coinsDir() {
  return cfg.network === "mainnet" ? path.join(ROOT, "site", "coins") : path.join(PRIVATE, "site-test", "coins");
}

function coinList() {
  const rows = db.prepare(`SELECT s.job_id, s.slice_index, s.mint, s.name, s.symbol, s.uri, s.launch_sig, s.launched_utc FROM slots s
    WHERE s.status = 'launched' AND s.launch_network = ? ORDER BY s.launched_utc DESC LIMIT 200`).all(cfg.network);
  const seals = readSeals();
  // RULE.md 7/8: slice 0 of the main pool is the main token (buyback + burn); every other mainnet coin is Holder Rewards
  const feesOf = (r) => (seals[r.job_id]?.mainPool && r.slice_index === 0 ? "main-token" : cfg.network === "mainnet" ? "holder-rewards" : "devnet-test");
  return rows.map((r) => ({
    mint: r.mint, name: r.name, symbol: r.symbol, uri: r.uri, job: r.job_id, slice: r.slice_index, signature: r.launch_sig, launchedAt: r.launched_utc,
    fees: feesOf(r), proof: fs.existsSync(path.join(coinsDir(), r.mint, "proof.json")),
  }));
}

// The main token's buyback-and-burn log (written by launch/burn.cjs, one JSON object per line).
function burnList() {
  // one line per landed step: collect {lamports}, buy {lamports, venue}, burn {tokens, decimals}
  const file = path.join(PRIVATE, "burns.jsonl");
  const steps = [];
  if (fs.existsSync(file)) {
    for (const line of fs.readFileSync(file, "utf8").split("\n")) {
      try {
        const b = JSON.parse(line);
        if (b && b.network === cfg.network && b.signature && ["collect", "buy", "burn"].includes(b.step)) steps.push(b);
      } catch { /* blank or partial line */ }
    }
  }
  const int = (v) => (/^\d+$/.test(String(v)) ? BigInt(v) : 0n);
  const burns = steps.filter((b) => b.step === "burn").reverse()
    .map((b) => ({ at: b.at, tokens: String(int(b.tokens)), decimals: Number(b.decimals) || 6, signature: b.signature }));
  const totals = {
    collectedLamports: String(steps.filter((b) => b.step === "collect").reduce((t, b) => t + int(b.lamports), 0n)),
    spentLamports: String(steps.filter((b) => b.step === "buy").reduce((t, b) => t + int(b.lamports), 0n)),
    tokensBurned: String(steps.filter((b) => b.step === "burn").reduce((t, b) => t + int(b.tokens), 0n)),
    decimals: burns[0] ? burns[0].decimals : 6,
  };
  const recent = steps.slice(-60).reverse().map((b) => ({
    at: b.at, step: b.step, signature: b.signature,
    ...(b.step === "burn" ? { tokens: String(int(b.tokens)), decimals: Number(b.decimals) || 6 } : { lamports: String(int(b.lamports)) }),
  }));
  return { network: cfg.network, burns: burns.slice(0, 200), steps: recent, totals };
}

function serveCoinFile(res, mint, file) {
  if (!/^[1-9A-HJ-NP-Za-km-z]{32,44}$/.test(mint)) throw new HttpError(404, "Not found");
  const full = path.join(coinsDir(), mint, file);
  if (!fs.existsSync(full)) throw new HttpError(404, "Not found");
  const type = file.endsWith(".json") ? "application/json" : "text/html; charset=utf-8";
  res.writeHead(200, { "content-type": type, "cache-control": "public, max-age=60", "x-content-type-options": "nosniff" });
  res.end(fs.readFileSync(full));
}

// ---------- HTTP ----------
function clientIp(req) {
  return String(req.headers["x-real-ip"] || req.socket.remoteAddress || "unknown");
}

function readBody(req, max) {
  return new Promise((resolve, reject) => {
    const chunks = [];
    let size = 0;
    req.on("data", (c) => {
      size += c.length;
      if (size > max) {
        reject(new HttpError(413, "Too large"));
        req.destroy();
      } else chunks.push(c);
    });
    req.on("end", () => resolve(Buffer.concat(chunks)));
    req.on("error", reject);
  });
}

function cors(req, res) {
  const origin = req.headers.origin;
  if (origin && cfg.allowedOrigins.includes(origin)) {
    res.setHeader("access-control-allow-origin", origin);
    res.setHeader("vary", "origin");
    res.setHeader("access-control-allow-methods", "GET, POST, OPTIONS");
    res.setHeader("access-control-allow-headers", "content-type");
    res.setHeader("access-control-max-age", "600");
  }
}

function sendJson(res, status, body) {
  res.writeHead(status, { "content-type": "application/json", "cache-control": "no-store", "x-content-type-options": "nosniff" });
  res.end(JSON.stringify(body));
}

const server = http.createServer(async (req, res) => {
  cors(req, res);
  const url = new URL(req.url, "http://localhost");
  const p = url.pathname.replace(/^\/api(?=\/)/, "").replace(/\/+$/, "") || "/"; // the site calls /api/...
  const ip = clientIp(req);
  try {
    if (req.method === "OPTIONS") {
      res.writeHead(204);
      return res.end();
    }
    if (req.method === "GET") {
      if (p === "/health") return sendJson(res, 200, { ok: true });
      if (p === "/config") return sendJson(res, 200, publicConfig());
      if (p === "/coins") return sendJson(res, 200, { network: cfg.network, coins: coinList() });
      if (p === "/burns") return sendJson(res, 200, burnList());
      if (p === "/market") return sendJson(res, 200, await market({ coins: coinList(), mainToken: mainTokenMint() })
        .catch(() => { throw new HttpError(503, "Market data is temporarily unavailable", "market_unavailable"); }));
      let m = p.match(/^\/launch\/([0-9a-f-]{36})$/);
      if (m) return sendJson(res, 200, status(m[1]));
      m = p.match(/^\/coins\/([^/]+)\/proof\.json$/);
      if (m) return serveCoinFile(res, m[1], "proof.json");
      m = p.match(/^\/coins\/([^/]+)(?:\/index\.html)?$/);
      if (m) return serveCoinFile(res, m[1], "index.html");
      throw new HttpError(404, "Not found");
    }
    if (req.method !== "POST") throw new HttpError(405, "Method not allowed");
    if (p === "/upload/image") return sendJson(res, 200, await uploadImage(req, await readBody(req, 4 * 1024 * 1024), ip));
    const raw = await readBody(req, 16 * 1024);
    let body;
    try {
      body = JSON.parse(raw.toString("utf8") || "{}");
    } catch {
      throw new HttpError(400, "Send JSON");
    }
    if (p === "/upload/metadata") return sendJson(res, 200, await uploadMetadata(body, ip));
    if (p === "/launch/prepare") return sendJson(res, 200, await prepare(body, ip));
    if (p === "/launch/submit") return sendJson(res, 200, await submit(body));
    throw new HttpError(404, "Not found");
  } catch (error) {
    if (error instanceof HttpError) return sendJson(res, error.status, { error: error.message, code: error.code || null });
    log("error", req.method, p, String(error && error.stack ? error.stack : error).slice(0, 800));
    return sendJson(res, 500, { error: "Something went wrong on our side" });
  }
});

// The server signs with the mint and the sealer: it must be talking to the cluster it was configured for.
const GENESIS = { mainnet: "5eykt4UsFv8P8NJdTREpY1vzqKqZKvdpKuc147dw2N9d", devnet: "EtWTRABZaYq6iMfeYKouRu166VU2xqa1wcaWoxPkrZBG" };

if (require.main === module) {
  connection.getGenesisHash().then((genesis) => {
    if (genesis !== GENESIS[cfg.network]) {
      log(`refusing to start: RPC_URL is not ${cfg.network} (genesis ${genesis})`);
      process.exit(1);
    }
    setInterval(settle, 3000);
    server.listen(cfg.port, "127.0.0.1", () => log(`launchpad API on 127.0.0.1:${cfg.port}`, cfg.network, `pool ${cfg.poolJob || "-"}`, cfg.open ? "OPEN" : "paused"));
  }).catch((error) => {
    log(`refusing to start: cannot reach the RPC (${error.message})`);
    process.exit(1);
  });
}

module.exports = { server, prepare, submit, settle, status, launchMemo };
