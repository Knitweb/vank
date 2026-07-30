"""End-to-end: a real WorldRegistry registration binds a wallet, which then gates a
PoUW committee selection — proving the Chapter-3 "identity + wallets + PoUW" proposal
actually composes, not just each piece in isolation.

This lives in vank's suite (not pulse's) because it is the one place already allowed
to depend on both packages — vank depends on pulse, never the reverse, matching the
existing PQ/feynman.py precedent for how the two sides share data across the seam.
"""

from knitweb.ledger.node import AccountNode
from knitweb.pouw.committee import select_committee
from knitweb_vank.registry import WorldRegistry, register_national

SEED = b"job-commit-root||epoch-beacon"


def test_registered_wallets_form_the_eligible_pool_unregistered_ones_dont():
    registry = WorldRegistry(year=2026)

    # Three real people register once each (only digests are ever stored).
    alice_reg = register_national("nl", "national-id-alice", timestamp=1)
    bob_reg = register_national("nl", "national-id-bob", timestamp=1)
    carol_reg = register_national("nl", "national-id-carol", timestamp=1)
    for reg in (alice_reg, bob_reg, carol_reg):
        assert registry.register(reg)

    # Each person's wallet binds to their own registration's subject digest.
    alice = AccountNode(bound_subject=alice_reg.subject)
    bob = AccountNode(bound_subject=bob_reg.subject)
    carol = AccountNode(bound_subject=carol_reg.subject)
    mallory = AccountNode()  # never registered — an anonymous address in the same pool

    pool = [alice.address, bob.address, carol.address, mallory.address]
    subject_of = {
        n.address: n.bound_subject
        for n in (alice, bob, carol, mallory)
        if n.bound_subject
    }
    # Every subject actually resolves in the registry (proves the digests round-trip,
    # not just that they're non-empty strings).
    assert set(subject_of.values()) <= set(registry.subjects("nl"))

    committee = select_committee(SEED, pool, k=10, subject_of=subject_of, require_subject=True)

    assert mallory.address not in committee
    assert set(committee) == {alice.address, bob.address, carol.address}


def test_without_require_subject_mallory_can_still_sit_on_a_non_gated_job():
    registry = WorldRegistry(year=2026)
    alice_reg = register_national("nl", "national-id-alice", timestamp=1)
    registry.register(alice_reg)

    alice = AccountNode(bound_subject=alice_reg.subject)
    mallory = AccountNode()
    pool = [alice.address, mallory.address]

    # A non-personhood-gated job class (e.g. synaptic-compile) ignores subject_of entirely.
    committee = select_committee(SEED, pool, k=2)
    assert set(committee) == {alice.address, mallory.address}
