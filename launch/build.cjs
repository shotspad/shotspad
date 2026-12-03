// Build, sign, simulate and (only when asked) send a pump.fun create_v2 for one pool mint.
//
// Reads one JSON request on stdin (it carries the mint seed: never pass it on the command line, never log it):
//   { network, rpcUrl, seedHex, mint, name, symbol, uri, memo, holderReward, creator?: string,
//     launcherSecret?: number[64], payerPubkey?: string, send: boolean }
// creator: the coin's pump.fun creator (fee recipient). Defaults to the payer; the main token names the
// burner (RULE.md 8). Ignored by pump.fun for Holder Rewards coins (the holder-rewards address is creator).
// Writes one JSON result on stdout. Simulation is signed by the mint keypair only, so nothing broadcastable ever
// leaves this process before a send is approved. Sending needs launcherSecret, and on mainnet also
// QP_ALLOW_MAINNET=1 and approvedCostLamports at least the cost simulated in this same run.
"use strict";
const {
  ComputeBudgetProgram, Connection, Keypair, PublicKey, TransactionInstruction, TransactionMessage,
  VersionedTransaction,
} = require("@solana/web3.js");
const { OnlinePumpSdk, PUMP_SDK, bondingCurvePda, holderRewardsPda } = require("@pump-fun/pump-sdk");

// The cluster a send goes to is checked, not assumed from its label (a "devnet" run with a mainnet RPC
// would otherwise skip the mainnet guards).
const GENESIS = { mainnet: "5eykt4UsFv8P8NJdTREpY1vzqKqZKvdpKuc147dw2N9d", devnet: "EtWTRABZaYq6iMfeYKouRu166VU2xqa1wcaWoxPkrZBG" };
async function requireCluster(connection, network) {
  const genesis = await connection.getGenesisHash();
  if (genesis !== GENESIS[network]) throw new Error(`the RPC is not ${network} (genesis ${genesis})`);
}

const MEMO_PROGRAM_ID = new PublicKey("MemoSq4gqABAXKb96qnH8TysNcWxMyWCqXgDLGmfcHr");
const COMPUTE_UNITS = 300_000; // create_v2 measured ~130-160k CU in mainnet simulation (Dec 2026)
const CREATOR_OFFSET = 49;
const QUOTE_OFFSET = 83;
const HOLDER_REWARD_OFFSET = 124;

async function readStdin() {
  const chunks = [];
  for await (const chunk of process.stdin) chunks.push(chunk);
  return JSON.parse(Buffer.concat(chunks).toString("utf8"));
}

async function main() {
  const req = await readStdin();
  const connection = new Connection(req.rpcUrl, "confirmed");
  await requireCluster(connection, req.network);
  const mintKeypair = Keypair.fromSeed(Buffer.from(req.seedHex, "hex"));
  if (mintKeypair.publicKey.toBase58() !== req.mint) throw new Error("seed does not give the expected mint");
  const launcher = req.send && req.launcherSecret ? Keypair.fromSecretKey(Uint8Array.from(req.launcherSecret)) : null;
  if (req.send && !launcher) throw new Error("sending needs the launcher wallet");
  const payer = launcher ? launcher.publicKey : new PublicKey(req.payerPubkey);
  if (req.send && req.network === "mainnet" && process.env.QP_ALLOW_MAINNET !== "1") {
    throw new Error("mainnet send refused: QP_ALLOW_MAINNET is not set");
  }

  const global = await new OnlinePumpSdk(connection).fetchGlobal();
  if (req.holderReward && !global.isHolderRewardEnabled) {
    throw new Error(`Holder Rewards is disabled on ${req.network} (Global.isHolderRewardEnabled = false)`);
  }
  if (req.creator && req.holderReward) throw new Error("a Holder Rewards coin takes no creator");
  const creator = req.creator ? new PublicKey(req.creator) : payer;
  const create = await PUMP_SDK.createV2Instruction({
    mint: mintKeypair.publicKey, name: req.name, symbol: req.symbol, uri: req.uri,
    creator, user: payer, mayhemMode: false, holderReward: Boolean(req.holderReward),
  });
  const memo = new TransactionInstruction({ programId: MEMO_PROGRAM_ID, keys: [], data: Buffer.from(req.memo, "utf8") });
  const instructions = [ComputeBudgetProgram.setComputeUnitLimit({ units: COMPUTE_UNITS }), create, memo];

  const { blockhash, lastValidBlockHeight } = await connection.getLatestBlockhash("confirmed");
  const message = new TransactionMessage({ payerKey: payer, recentBlockhash: blockhash, instructions }).compileToV0Message();
  const tx = new VersionedTransaction(message);
  tx.sign([mintKeypair]); // the payer signs only after the simulation, and only when sending

  const curve = bondingCurvePda(mintKeypair.publicKey);
  const before = await connection.getBalance(payer, "confirmed");
  const fee = (await connection.getFeeForMessage(message, "confirmed")).value;
  const sim = await connection.simulateTransaction(tx, {
    sigVerify: false, replaceRecentBlockhash: false, commitment: "confirmed",
    accounts: { encoding: "base64", addresses: [payer.toBase58(), curve.toBase58()] },
  });
  const [payerAfter, curveAfter] = sim.value.accounts || [];
  let curveCheck = null;
  if (curveAfter) {
    const data = Buffer.from(curveAfter.data[0], "base64");
    curveCheck = {
      creator: new PublicKey(data.subarray(CREATOR_OFFSET, CREATOR_OFFSET + 32)).toBase58(),
      quoteMint: new PublicKey(data.subarray(QUOTE_OFFSET, QUOTE_OFFSET + 32)).toBase58(),
      isHolderReward: data[HOLDER_REWARD_OFFSET] === 1,
      holderRewardsPda: holderRewardsPda(mintKeypair.publicKey).toBase58(),
    };
  }
  const result = {
    network: req.network, mint: req.mint, payer: payer.toBase58(), holderRewardRequested: Boolean(req.holderReward),
    simulation: { err: sim.value.err, unitsConsumed: sim.value.unitsConsumed, logs: sim.value.logs },
    feeLamports: fee,
    // payer balance after the simulated transaction: fee + rent of every account the create opens
    costLamports: payerAfter ? before - payerAfter.lamports : null,
    payerBalanceLamports: before,
    curve: curveCheck,
    txBytes: tx.serialize().length,
  };
  if (req.send && !sim.value.err) {
    if (req.network === "mainnet" && !(Number.isInteger(req.approvedCostLamports) && result.costLamports !== null
        && result.costLamports <= req.approvedCostLamports)) {
      throw new Error(`mainnet send refused: simulated cost ${result.costLamports} exceeds the approved ${req.approvedCostLamports}`);
    }
    tx.sign([launcher, mintKeypair]);
    const signature = await connection.sendRawTransaction(tx.serialize(), { skipPreflight: true, maxRetries: 5 });
    const status = await connection.confirmTransaction({ signature, blockhash, lastValidBlockHeight }, "finalized");
    result.signature = signature;
    result.sendErr = status.value.err;
  }
  process.stdout.write(JSON.stringify(result));
}

main().catch((error) => {
  process.stdout.write(JSON.stringify({ fatal: String(error && error.message ? error.message : error) }));
  process.exit(1);
});
