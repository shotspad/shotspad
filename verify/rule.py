"""Derivation rule v1 (RULE.md), Python standard library only.

Everything a verifier needs: RFC 8032 Ed25519 key generation (verbatim), base58,
slice entropy, the seed, the pool Merkle tree, the drand round rule and Solana
program addresses. Nothing to install, nothing to trust but this file.
"""

from __future__ import annotations

import hashlib

SUFFIX = "shot"  # RULE.md: exact, case-sensitive
N_QUBITS = 16
SHOTS_PER_SLICE = 16
ENTROPY_BITS = 256
B58_ALPHABET = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"

DRAND_CHAIN_HASH = "52db9ba70e0cc0f6eaf7803dd07447a1f5477735fd3f661792ba94600c84e971"  # quicknet
DRAND_GENESIS = 1692803367
DRAND_PERIOD = 3
DRAND_DELAY = 60

PUMP_PROGRAM_ID = "6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P"

# ---------------------------------------------------------------------------
# RFC 8032 section 6 "Ed25519 Python Illustration" -- verbatim, keygen subset.
# https://www.rfc-editor.org/rfc/rfc8032#section-6
# ---------------------------------------------------------------------------

def sha512(s):
    return hashlib.sha512(s).digest()

# Base field Z_p
p = 2**255 - 19

def modp_inv(x):
    return pow(x, p-2, p)

# Curve constant
d = -121665 * modp_inv(121666) % p

# Points are represented as tuples (X, Y, Z, T) of extended
# coordinates, with x = X/Z, y = Y/Z, x*y = T/Z

def point_add(P, Q):
    A, B = (P[1]-P[0]) * (Q[1]-Q[0]) % p, (P[1]+P[0]) * (Q[1]+Q[0]) % p;
    C, D = 2 * P[3] * Q[3] * d % p, 2 * P[2] * Q[2] % p;
    E, F, G, H = B-A, D-C, D+C, B+A;
    return (E*F, G*H, F*G, E*H);

# Computes Q = s * Q
def point_mul(s, P):
    Q = (0, 1, 1, 0)  # Neutral element
    while s > 0:
        if s & 1:
            Q = point_add(Q, P)
        P = point_add(P, P)
        s >>= 1
    return Q

# Square root of -1
modp_sqrt_m1 = pow(2, (p-1) // 4, p)

# Compute corresponding x-coordinate, with low bit corresponding to
# sign, or return None on failure
def recover_x(y, sign):
    if y >= p:
        return None
    x2 = (y*y-1) * modp_inv(d*y*y+1)
    if x2 == 0:
        if sign:
            return None
        else:
            return 0

    # Compute square root of x2
    x = pow(x2, (p+3) // 8, p)
    if (x*x - x2) % p != 0:
        x = x * modp_sqrt_m1 % p
    if (x*x - x2) % p != 0:
        return None

    if (x & 1) != sign:
        x = p - x
    return x

# Base point
g_y = 4 * modp_inv(5) % p
g_x = recover_x(g_y, 0)
G = (g_x, g_y, 1, g_x * g_y % p)

def point_compress(P):
    zinv = modp_inv(P[2])
    x = P[0] * zinv % p
    y = P[1] * zinv % p
    return int.to_bytes(y | ((x & 1) << 255), 32, "little")

def secret_expand(secret):
    if len(secret) != 32:
        raise Exception("Bad size of private key")
    h = sha512(secret)
    a = int.from_bytes(h[:32], "little")
    a &= (1 << 254) - 8
    a |= (1 << 254)
    return (a, h[32:])

def secret_to_public(secret):
    (a, dummy) = secret_expand(secret)
    return point_compress(point_mul(a, G))

# ---------------------------------------------------------------------------
# End of RFC 8032 code.
# ---------------------------------------------------------------------------




def b58encode(data: bytes) -> str:
    """Base58 with the Bitcoin/Solana alphabet, no checksum."""
    n = int.from_bytes(data, "big")
    out = ""
    while n:
        n, r = divmod(n, 58)
        out = B58_ALPHABET[r] + out
    return "1" * (len(data) - len(data.lstrip(b"\0"))) + out


def b58decode(s: str) -> bytes:
    n = 0
    for char in s:
        digit = B58_ALPHABET.find(char)
        if digit < 0:
            raise ValueError(f"{char!r} is not a base58 character")
        n = n * 58 + digit
    return bytes(len(s) - len(s.lstrip("1"))) + n.to_bytes((n.bit_length() + 7) // 8, "big")


# --- Rule step 2: slices -----------------------------------------------------

def check_bitstrings(bitstrings: list[str], count: int = SHOTS_PER_SLICE) -> None:
    if len(bitstrings) != count or any(len(b) != N_QUBITS or set(b) - {"0", "1"} for b in bitstrings):
        raise ValueError(f"a slice is {count} bitstrings of {N_QUBITS} bits")


def bits_to_entropy(bitstrings: list[str]) -> bytes:
    """The slice's 16 x 16 bits concatenated in shot order, packed MSB-first into 32 bytes."""
    check_bitstrings(bitstrings)
    return int("".join(bitstrings), 2).to_bytes(ENTROPY_BITS // 8, "big")


def slices(bitstrings: list[str]) -> list[list[str]]:
    """All slices of a job's shots, in order. The shot count must be a multiple of 16."""
    if not bitstrings or len(bitstrings) % SHOTS_PER_SLICE:
        raise ValueError("the shot count must be a positive multiple of 16")
    return [bitstrings[i:i + SHOTS_PER_SLICE] for i in range(0, len(bitstrings), SHOTS_PER_SLICE)]


# --- Rule step 3: pool seal ----------------------------------------------------

def leaf_hash(entropy: bytes) -> bytes:
    return hashlib.sha256(b"\x00" + entropy).digest()


def node_hash(left: bytes, right: bytes) -> bytes:
    return hashlib.sha256(b"\x01" + left + right).digest()


def _levels(leaves: list[bytes]) -> list[list[bytes]]:
    if not leaves:
        raise ValueError("a pool needs at least one slice")
    level = leaves + [bytes(32)] * ((1 << (len(leaves) - 1).bit_length()) - len(leaves))
    levels = [level]
    while len(level) > 1:
        level = [node_hash(level[i], level[i + 1]) for i in range(0, len(level), 2)]
        levels.append(level)
    return levels


def merkle_root(leaves: list[bytes]) -> bytes:
    """Leaves padded with 32 zero bytes up to a power of two, then hashed in pairs to the top."""
    return _levels(leaves)[-1][0]


def merkle_path(leaves: list[bytes], index: int) -> list[bytes]:
    """Sibling hashes from leaf `index` up to the root."""
    if not 0 <= index < len(leaves):
        raise IndexError(index)
    return [level[(index >> i) ^ 1] for i, level in enumerate(_levels(leaves)[:-1])]


def root_from_path(leaf: bytes, index: int, path: list[bytes]) -> bytes:
    """Walk from a leaf to the root. Bit i of the slice number set means sibling i is on the left."""
    node = leaf
    for i, sibling in enumerate(path):
        node = node_hash(sibling, node) if index >> i & 1 else node_hash(node, sibling)
    return node


# --- Rule step 4: drand round ---------------------------------------------------

def drand_round_time(round_: int) -> int:
    return DRAND_GENESIS + (round_ - 1) * DRAND_PERIOD


def drand_round_for_seal(seal_block_time: int) -> int:
    """The smallest quicknet round whose time is at or after the seal's block time + 60 s."""
    target = seal_block_time + DRAND_DELAY
    round_ = max(1, -(-(target - DRAND_GENESIS) // DRAND_PERIOD) + 1)
    while drand_round_time(round_) < target:
        round_ += 1
    while round_ > 1 and drand_round_time(round_ - 1) >= target:
        round_ -= 1
    return round_


def drand_randomness_ok(signature_hex: str, randomness_hex: str) -> bool:
    """quicknet publishes randomness = SHA-256(signature). (The BLS signature itself is not checked here.)"""
    return hashlib.sha256(bytes.fromhex(signature_hex)).hexdigest() == randomness_hex.lower()


# --- Rule steps 5 and 6: seed and mint -------------------------------------------

def seed(entropy: bytes, drand: bytes, n: int) -> bytes:
    """SHA-256(entropy_k || drand_R || n), n as 8 bytes big-endian."""
    if len(entropy) != 32 or len(drand) != 32:
        raise ValueError("entropy and drand randomness are 32 bytes each")
    return hashlib.sha256(entropy + drand + n.to_bytes(8, "big")).digest()


def address(seed_: bytes) -> str:
    return b58encode(secret_to_public(seed_))


def has_suffix(addr: str) -> bool:
    return addr.endswith(SUFFIX)


# --- Solana program addresses (for the on-chain Holder Rewards check) -----------

def is_on_curve(point: bytes) -> bool:
    """Solana's test for a program address: does dalek decompress these 32 bytes (sign bit ignored, y mod p)?"""
    if len(point) != 32:
        return False
    y = int.from_bytes(point, "little") & ((1 << 255) - 1)
    return recover_x(y % p, 0) is not None


def find_program_address(seeds: list[bytes], program_id: str) -> str:
    program = b58decode(program_id)
    for bump in range(255, 0, -1):
        candidate = hashlib.sha256(b"".join(seeds) + bytes([bump]) + program + b"ProgramDerivedAddress").digest()
        if not is_on_curve(candidate):
            return b58encode(candidate)
    raise ValueError("no bump gives an address off the curve")


def holder_rewards_pda(mint: str) -> str:
    return find_program_address([b"holder-rewards", b58decode(mint)], PUMP_PROGRAM_ID)


def bonding_curve_pda(mint: str) -> str:
    return find_program_address([b"bonding-curve", b58decode(mint)], PUMP_PROGRAM_ID)


# --- Fast fixed-base key generation for the full counter search (verifier --full) ---------
# Same math as secret_to_public above, with G's multiples precomputed per byte: table[i][j] = j * 256^i * G,
# so a * G is 32 point additions. Tests compare it with the RFC 8032 code; the verifier also re-derives
# every hit and the claimed mint with the RFC code.

_TABLE = None


def _table():
    global _TABLE
    if _TABLE is None:
        rows, base = [], G
        for _ in range(32):
            row, acc = [(0, 1, 1, 0)], (0, 1, 1, 0)
            for _ in range(255):
                acc = point_add(acc, base)
                row.append(acc)
            rows.append(row)
            base = point_add(acc, base)  # 256 * base
        _TABLE = rows
    return _TABLE


def fast_secret_to_public(secret: bytes) -> bytes:
    a, _ = secret_expand(secret)
    table, Q = _table(), (0, 1, 1, 0)
    for i, byte in enumerate(a.to_bytes(32, "little")):
        if byte:
            Q = point_add(Q, table[i][byte])
    return point_compress(Q)


def first_suffix_hit(entropy: bytes, drand: bytes, start: int, stop: int) -> int | None:
    """Smallest n in [start, stop) whose address ends in SUFFIX, by the fast path, or None."""
    prefix = entropy + drand
    for n in range(start, stop):
        if b58encode(fast_secret_to_public(hashlib.sha256(prefix + n.to_bytes(8, "big")).digest())).endswith(SUFFIX):
            return n
    return None
