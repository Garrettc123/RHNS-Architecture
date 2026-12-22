"""RFC 9162 Merkle tree: roots, inclusion and consistency proofs, exhaustively for small trees."""
import hashlib

import pytest

from audit.merkle import (
    EMPTY_ROOT,
    consistency_proof,
    inclusion_proof,
    leaf_hash,
    merkle_root,
    node_hash,
    verify_consistency,
    verify_inclusion,
)

MAX_N = 33


def leaves(n):
    return [leaf_hash(hashlib.sha256(str(i).encode()).hexdigest()) for i in range(n)]


def reference_root(items):
    """The RFC's recursive definition, kept deliberately naive."""
    if not items:
        return hashlib.sha256(b"").digest()
    if len(items) == 1:
        return items[0]
    k = 1
    while k * 2 < len(items):
        k *= 2
    return node_hash(reference_root(items[:k]), reference_root(items[k:]))


def test_leaf_and_node_hashes_use_domain_separation():
    entry = "ab" * 32
    assert leaf_hash(entry) == hashlib.sha256(b"\x00" + bytes.fromhex(entry)).digest()
    assert node_hash(b"a", b"b") == hashlib.sha256(b"\x01ab").digest()
    with pytest.raises(ValueError):
        leaf_hash("ab")


def test_root_matches_recursive_definition():
    assert merkle_root([]) == EMPTY_ROOT
    for n in range(1, MAX_N + 1):
        assert merkle_root(leaves(n)) == reference_root(leaves(n)), n


def test_every_inclusion_proof_verifies_and_tampering_fails():
    for n in range(1, MAX_N + 1):
        items = leaves(n)
        root = merkle_root(items)
        for index in range(n):
            proof = inclusion_proof(index, items)
            assert verify_inclusion(items[index], index, n, proof, root), (n, index)
            assert not verify_inclusion(items[(index + 1) % n], index, n, proof, root) or n == 1
            if proof:
                bad = list(proof)
                bad[0] = hashlib.sha256(bad[0]).digest()
                assert not verify_inclusion(items[index], index, n, bad, root)
                assert not verify_inclusion(items[index], index, n, proof[:-1], root)
            # A proof only binds to the (size, root) pair a signed checkpoint states.
            assert not verify_inclusion(items[index], index, n + 1, proof, merkle_root(leaves(n + 1)))
    with pytest.raises(ValueError):
        inclusion_proof(3, leaves(3))


def test_every_consistency_proof_verifies_and_rewrites_fail():
    for n in range(1, MAX_N + 1):
        items = leaves(n)
        new_root = merkle_root(items)
        for m in range(0, n + 1):
            old_root = merkle_root(items[:m])
            proof = consistency_proof(m, items)
            assert verify_consistency(m, n, old_root, new_root, proof), (m, n)
            if 0 < m < n:
                forged_old = merkle_root(leaves(m + 100)[100:])  # a different history of size m
                assert not verify_consistency(m, n, forged_old, new_root, proof), (m, n)
                assert not verify_consistency(m, n, old_root, new_root, proof[:-1]), (m, n)
                assert not verify_consistency(m, n, old_root, hashlib.sha256(new_root).digest(), proof)
    assert not verify_consistency(5, 4, EMPTY_ROOT, EMPTY_ROOT, [])
    assert not verify_consistency(3, 3, merkle_root(leaves(3)), merkle_root(leaves(4)[1:]), [])


def test_rewritten_history_is_not_consistent_with_an_old_checkpoint():
    honest = leaves(10)
    old_root = merkle_root(honest[:6])
    rewritten = honest[:3] + leaves(20)[15:18] + honest[6:]
    proof = consistency_proof(6, rewritten)
    assert not verify_consistency(6, 10, old_root, merkle_root(rewritten), proof)
