// Shared pieces of a pool launch: the mint keypair from the rule, and the launch instructions.
//
// Public launch (every coin but the main token):
//   [compute budget] create_v2 (Holder Rewards, quote = the main token) + memo signed by the sealer
// Signers: the launcher (fee payer, signs first in their wallet), the mint and the sealer (both added
// by the server only after it checked the launcher signed exactly the prepared message).
"use strict";
const crypto = require("node:crypto");
const { ComputeBudgetProgram, Keypair, PublicKey, TransactionInstruction } = require("@solana/web3.js");
const { PUMP_SDK } = require("@pump-fun/pump-sdk");

const MEMO_PROGRAM_ID = new PublicKey("MemoSq4gqABAXKb96qnH8TysNcWxMyWCqXgDLGmfcHr");
// create_v2 alone measured ~130-160k CU on mainnet (Dec 2026); a token-quoted create needs more
// (pump SDK README). Generous: unused units are not charged without a priority fee.
const SOL_CREATE_UNITS = 300_000;
const TOKEN_QUOTE_CREATE_UNITS = 600_000;

// RULE.md: seed = SHA256(entropy_k || drand_R || n as 8 bytes big-endian), Ed25519 per RFC 8032.
function bitsToEntropy(bitstrings) {
  if (!Array.isArray(bitstrings) || bitstrings.length !== 16) throw new Error("a slice is 16 bitstrings");
  const bits = bitstrings.join("");
  if (!/^[01]{256}$/.test(bits)) throw new Error("a slice is 16 strings of 16 bits");
  const out = Buffer.alloc(32);
  for (let i = 0; i < 32; i += 1) out[i] = parseInt(bits.slice(i * 8, i * 8 + 8), 2);
  return out;
}

function mintKeypair(bitstrings, drandHex, counter) {
  const n = Buffer.alloc(8);
  n.writeBigUInt64BE(BigInt(counter));
  const seed = crypto.createHash("sha256").update(Buffer.concat([bitsToEntropy(bitstrings), Buffer.from(drandHex, "hex"), n])).digest();
  return Keypair.fromSeed(seed);
}

function memoInstruction(text, signer) {
  return new TransactionInstruction({
    programId: MEMO_PROGRAM_ID, keys: signer ? [{ pubkey: signer, isSigner: true, isWritable: false }] : [], data: Buffer.from(text, "utf8"),
  });
}

// quote: null for SOL, or { mint, tokenProgram, pumpQuote: accounts } for a pump coin (the main token).
async function launchInstructions({ mint, name, symbol, uri, launcher, sealer, memo, holderReward, quote }) {
  const create = await PUMP_SDK.createV2Instruction({
    mint, name, symbol, uri, creator: launcher, user: launcher, mayhemMode: false, holderReward: Boolean(holderReward),
    ...(quote ? { quoteMint: quote.mint, quoteTokenProgram: quote.tokenProgram, pumpQuote: quote.pumpQuote } : {}),
  });
  const units = quote ? TOKEN_QUOTE_CREATE_UNITS : SOL_CREATE_UNITS;
  return [ComputeBudgetProgram.setComputeUnitLimit({ units }), create, memoInstruction(memo, sealer)];
}

module.exports = { MEMO_PROGRAM_ID, bitsToEntropy, mintKeypair, memoInstruction, launchInstructions };
