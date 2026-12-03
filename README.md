# shotspad

A small open-source launchpad for Solana memecoins on pump.fun. Every coin's mint
address is derived from IBM quantum hardware output by a rule published before the
bits exist, so anyone can check it with a standard-library Python script. Every coin
launches in pump.fun's Holder Rewards mode, paired with the main token: its creator
fees go to its holders, never to a wallet. The main token's creator fees buy it back and burn it.

The mint is an ordinary Ed25519 key and holders use ordinary wallets. The quantum part
is where the randomness for the address came from, nothing more.

- The rule: [RULE.md](RULE.md)
- Status: pipeline built and tested offline; nothing has run on IBM hardware and nothing has been sent on mainnet.
- Reviewers: [docs/AUDITORS.md](docs/AUDITORS.md)

## Layout

```
quantum/   run the IBM job -> private pool + pool root
derive/    slice k + drand round -> seed -> ground keypair with the suffix
seal/      memo transactions: job ID at submit, pool root before first use
launch/    pump.fun create_v2 with our mint keypair, proof memo, Holder Rewards
verify/    verify_token.py, Python standard library only
site/      static proof page per coin
private/   gitignored, never committed: unused slices are future mint keys
```

## Tests

```bash
python3 -m unittest discover -s tests -v
```

## Credits

Modeled on [QUBIT](https://github.com/humdonsolana/QUBIT) by humdonsolana (MIT /
Apache-2.0). Code adapted from it keeps its copyright notice; see [NOTICE](NOTICE).
