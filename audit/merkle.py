"""RFC 9162 (Certificate Transparency v2) Merkle tree over audit entry hashes.

Leaves are the existing SHA-256 entry hashes of the hash-chained audit ledger,
hashed again with the RFC 9162 leaf prefix. This adds two things the hash chain
alone cannot give a third party:

* inclusion proofs: show one entry is in a checkpointed ledger with log(n)
  hashes, without disclosing any other entry (other tenants' records stay
  private);
* consistency proofs: show a newer checkpoint extends an older one (the ledger
  was only appended to) without access to the ledger at all.

All functions are pure and dependency-free.
"""
from __future__ import annotations

import hashlib
from typing import Sequence

EMPTY_ROOT = hashlib.sha256(b"").digest()


def leaf_hash(entry_hash_hex: str) -> bytes:
    data = bytes.fromhex(entry_hash_hex)
    if len(data) != 32:
        raise ValueError("audit entry hashes must be 32 bytes")
    return hashlib.sha256(b"\x00" + data).digest()


def node_hash(left: bytes, right: bytes) -> bytes:
    return hashlib.sha256(b"\x01" + left + right).digest()


def _split(n: int) -> int:
    """Largest power of two strictly smaller than n (n >= 2)."""
    k = 1
    while k << 1 < n:
        k <<= 1
    return k


def merkle_root(leaves: Sequence[bytes]) -> bytes:
    """MTH(D[n]) over already leaf-hashed values."""
    n = len(leaves)
    if n == 0:
        return EMPTY_ROOT
    level = list(leaves)
    # Bottom-up pairing reproduces the RFC's left-balanced recursive split:
    # an unpaired last node is promoted unchanged to the next level.
    while len(level) > 1:
        paired = [node_hash(level[i], level[i + 1]) for i in range(0, len(level) - 1, 2)]
        if len(level) % 2:
            paired.append(level[-1])
        level = paired
    return level[0]


def inclusion_proof(index: int, leaves: Sequence[bytes]) -> list[bytes]:
    """PATH(m, D[n]) from RFC 9162 section 2.1.3.1."""
    n = len(leaves)
    if not 0 <= index < n:
        raise ValueError("leaf index out of range")
    proof: list[bytes] = []
    lo, hi, m = 0, n, index
    stack = []
    while hi - lo > 1:
        k = _split(hi - lo)
        if m < k:
            stack.append(merkle_root(leaves[lo + k:hi]))
            hi = lo + k
        else:
            stack.append(merkle_root(leaves[lo:lo + k]))
            lo, m = lo + k, m - k
    # Collected top-down; the proof lists siblings bottom-up.
    proof.extend(reversed(stack))
    return proof


def verify_inclusion(leaf: bytes, index: int, size: int,
                     proof: Sequence[bytes], root: bytes) -> bool:
    """RFC 9162 section 2.1.3.2."""
    if not 0 <= index < size:
        return False
    fn, sn, r = index, size - 1, leaf
    for p in proof:
        if sn == 0:
            return False
        if fn & 1 or fn == sn:
            r = node_hash(p, r)
            if not fn & 1:
                while not fn & 1 and fn != 0:
                    fn >>= 1
                    sn >>= 1
        else:
            r = node_hash(r, p)
        fn >>= 1
        sn >>= 1
    return sn == 0 and r == root


def consistency_proof(old_size: int, leaves: Sequence[bytes]) -> list[bytes]:
    """PROOF(m, D[n]) from RFC 9162 section 2.1.4.1."""
    n = len(leaves)
    if not 0 <= old_size <= n:
        raise ValueError("old size out of range")
    if old_size == 0 or old_size == n:
        return []
    proof: list[bytes] = []

    def subproof(m: int, lo: int, hi: int, complete: bool) -> None:
        if m == hi - lo:
            if not complete:
                proof.append(merkle_root(leaves[lo:hi]))
            return
        k = _split(hi - lo)
        if m <= k:
            subproof(m, lo, lo + k, complete)
            proof.append(merkle_root(leaves[lo + k:hi]))
        else:
            subproof(m - k, lo + k, hi, False)
            proof.append(merkle_root(leaves[lo:lo + k]))

    subproof(old_size, 0, n, True)
    return proof


def verify_consistency(old_size: int, new_size: int, old_root: bytes,
                       new_root: bytes, proof: Sequence[bytes]) -> bool:
    """RFC 9162 section 2.1.4.2, with the trivial cases handled explicitly."""
    if not 0 <= old_size <= new_size:
        return False
    if old_size == 0:
        return not proof  # the empty tree is a prefix of every tree
    if old_size == new_size:
        return not proof and old_root == new_root
    if not proof:
        return False
    path = list(proof)
    if old_size & (old_size - 1) == 0:  # exact power of two
        path.insert(0, old_root)
    fn, sn = old_size - 1, new_size - 1
    while fn & 1:
        fn >>= 1
        sn >>= 1
    fr = sr = path[0]
    for c in path[1:]:
        if sn == 0:
            return False
        if fn & 1 or fn == sn:
            fr = node_hash(c, fr)
            sr = node_hash(c, sr)
            if not fn & 1:
                while not fn & 1 and fn != 0:
                    fn >>= 1
                    sn >>= 1
        else:
            sr = node_hash(sr, c)
        fn >>= 1
        sn >>= 1
    return sn == 0 and fr == old_root and sr == new_root
