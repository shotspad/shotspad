# Mint derivation rule, version 1

Every coin launched here gets its Solana mint address from random bits measured
on real IBM Quantum hardware, combined with a public drand beacon value, by the
rule below. The rule is fixed before the bits of any pool exist: it is published
in this repository before the first real IBM job runs, and it is never edited
afterwards. A change makes a new version (RULE-v2.md) that applies only to pools
submitted after it is published.

The coins are ordinary Solana tokens. The mint is an ordinary Ed25519 key and
holders use ordinary wallets. Nothing here makes a coin "quantum-proof" or
"quantum-safe"; what it gives is a mint address derived from IBM quantum
hardware output, verifiable by anyone, with every coin's creator fees paid to
its holders, except the main token's, which buy back and burn it (section 8).

## Parameters

| Name | Value |
|---|---|
| `N_QUBITS` | 16 |
| `SHOTS_PER_SLICE` | 16 |
| `SUFFIX` | `shot` (4 base58 characters, matched exactly, case-sensitive) |
| drand chain | quicknet, chain hash `52db9ba70e0cc0f6eaf7803dd07447a1f5477735fd3f661792ba94600c84e971`, genesis `1692803367`, period 3 s |
| `DRAND_DELAY` | 60 s |

## 1. Job

One IBM Quantum job applies a Hadamard gate to each of 16 qubits, measures all
of them, and runs N shots, where N is a multiple of 16. It runs on real
hardware only: results from simulators are never sealed or used for a mainnet coin.

Right after the job is submitted, its job ID is written to Solana in a memo
transaction (the **submit memo**). This shows the job existed, and the pool was
not picked from several jobs after the fact.

## 2. Slices

Slice `k` is shots `16k` to `16k + 15`: 16 bitstrings of 16 bits, each exactly
as returned by `result[0].data.meas.get_bitstrings()`. They are concatenated in
shot order (shot `16k` first) and the 256 bits are packed most-significant-bit
first into 32 bytes, `entropy_k`.

## 3. Pool seal

- `leaf_k = SHA-256(0x00 || entropy_k)`.
- The leaves are padded with 32 zero bytes up to the next power of two.
- Every node above them is `SHA-256(0x01 || left || right)`.
- The top node is the **pool root**.

Before any coin uses the pool, the root is written to Solana in a memo
transaction (the **seal memo**) and listed in `seals.json`. From then on the
bits behind every coin of the pool are fixed.

A coin's Merkle path is the list of sibling hashes from its leaf up to the root.
Bit `i` of `k` set means sibling `i` is on the left.

## 4. drand round

The pool's drand round `R` is the smallest quicknet round whose time
`1692803367 + (R - 1) * 3` is at or after the seal memo's block time plus 60
seconds. No one chooses `R`: it follows from the seal transaction, and it is
published by drand only after the root is fixed. So when the root is sealed,
nobody can know any mint of the pool, and that includes the launchpad and IBM.

`drand_R` is the round's 32-byte `randomness` value: the SHA-256 of its BLS
signature, as served by `https://api.drand.sh/<chain hash>/public/<R>`.

## 5. Seed

`seed = SHA-256(entropy_k || drand_R || n)`, where `n` is an 8-byte big-endian
counter. It is the smallest `n`, counting from 0, for which the base58 address
of the key from `seed` ends in `SUFFIX`. The match is exact and case-sensitive.

## 6. Mint

The mint keypair is the Ed25519 keypair from `seed` (RFC 8032, the same
derivation as Solana's `Keypair::from_seed`). Its base58 public key is the mint
address.

## 7. Use

- Each coin uses one slice, and no slice is ever used twice.
- Slices are used in increasing order of `k`, so the launchpad has no choice
  over which bits a coin gets.
- Every coin except the main token (section 8) is created on pump.fun with
  `is_holder_reward = true`. The program then makes the coin's creator the
  per-mint `holder-rewards` program address, so creator fees go to holders and
  never to the launcher or the launchpad. The verifier checks this on chain.
- Each of those coins is paired with the main token: its bonding curve is
  quoted in the main token, so buying it takes the main token, and its creator
  fees reach its holders in the main token. The pairing does not change the mint.
- The launch transaction carries a memo with the job ID, `k`, `R`, `n` and the
  pool root (the **launch memo**), in the same transaction as pump.fun's
  `create_v2` for the mint.
- The submit memo, the seal memo and every launch transaction of a pool are
  signed by one wallet, the **sealer** named in `seals.json`. Its history is the
  public record of which slices were used, and in which order.
- A coin's slice and Merkle path are published only after its create
  transaction is confirmed. Unused slices stay private, because each one is a
  future mint's private key.

## 8. Main token

- The main token is slice 0 of the first pool sealed on mainnet: the first coin
  ever launched from it, paired with SOL.
- It is not a Holder Rewards coin. Its pump.fun creator is the **burner**, a
  wallet named in `seals.json` before the main token launches. An automated
  worker collects the burner's creator fees, buys the main token with them and
  burns what it bought. Each collection, buy and burn is a public transaction
  listed on the site; the burner sends funds nowhere else except network fees.
- The verifier checks that the main token's creator is the burner named in
  `seals.json`.

This section was added on 2026-12-03, before any real pool job ran.

## Credits

Rule steps 1 to 3 and 6 follow the QUBIT launchpad rule
(https://github.com/humdonsolana/QUBIT, `launchpad/RULE.md`, MIT / Apache-2.0).
This version adds the drand round, the submit memo, the slice order and the
Holder Rewards requirement.
