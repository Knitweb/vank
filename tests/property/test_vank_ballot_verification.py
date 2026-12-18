"""Ballot signatures are always verified; personhood tickets are verified once a poll is gated."""
from __future__ import annotations

import os
from dataclasses import replace

import pytest

from knitweb.core import canonical, crypto
from knitweb.fabric.attest import attest
from knitweb.fabric.web import Web
from knitweb.personhood.gate import PersonhoodTicket
from knitweb_vank import (
    BALLOT_KIND,
    DELEGATION_KIND,
    Ballot,
    Delegation,
    Poll,
    RankedBallot,
    VbankKnitweb,
    VbankPoll,
    audit_result,
    certify_liquid_result,
    certify_ranked_result,
    collect_ballots,
    emit_delegation,
    emit_ranked_ballot,
    envelope,
    verify_result,
)

SCOPE = "nl-2027"
POLL = "p1"


def _poll(options: int = 2):
    priv, _ = crypto.generate_keypair()
    authority = VbankPoll(priv, SCOPE)
    return priv, authority, authority.define(
        Poll(scope=SCOPE, poll_id=POLL, options=options, opens_at=100, closes_at=200)).record


def _voter():
    priv, pub = crypto.generate_keypair()
    addr = crypto.address(pub)
    nullifier = os.urandom(16).hex()
    ticket = PersonhoodTicket(scope=SCOPE, scope_nullifier=nullifier, pairwise_did=f"did:pls:{addr}",
                              holder_pairwise=addr, not_before=0, not_after=10**12)
    return priv, addr, nullifier, ticket


def _cast(web, choice, *, voter=None, seq=0, cast_at=150):
    priv, addr, nullifier, ticket = voter or _voter()
    ballot = Ballot(scope=SCOPE, poll_id=POLL, choice=choice, voter=addr,
                    scope_nullifier=nullifier, seq=seq, cast_at=cast_at)
    cid, att = VbankKnitweb(SCOPE).weave(ballot, ticket, priv, web)
    return cid, att, ticket


def _bare(choice, nullifier=None, seq=0, actor="pls1x"):
    return {"kind": BALLOT_KIND, "scope": SCOPE, "poll_id": POLL, "choice": choice,
            "actor": actor, "scope_nullifier": nullifier or os.urandom(16).hex(), "seq": seq,
            "cast_at": 150}


def _signed_by(priv, record):
    record = dict(record, actor=crypto.address(crypto.public_from_private(priv)))
    return envelope(attest(record, priv, author_field="actor"))


# ------------------------------------------------------------- signatures (always)
def test_weave_keeps_record_cid_and_stores_signature():
    web = Web()
    cid, att, _ticket = _cast(web, 0)
    assert cid == canonical.cid(att.record)
    assert collect_ballots(web, SCOPE, POLL) == [envelope(att)]


def test_unsigned_ballots_are_not_counted():
    _priv, authority, poll = _poll()
    web = Web()
    _cast(web, 0)
    for _ in range(50):
        web.weave(_bare(1))
    ballots = collect_ballots(web, SCOPE, POLL)
    assert len(ballots) == 1
    res = authority.certify_result(poll, ballots)
    assert res.record["total_voters"] == 1 and res.record["results"] == [[0, 1]]
    assert audit_result(res, poll, ballots)
    # bare records handed straight to the result functions are skipped too
    direct = authority.certify_result(poll, ballots + [_bare(1) for _ in range(50)])
    assert direct.record == res.record
    assert verify_result(res.record, poll, ballots + [_bare(1)])


def test_altered_or_mis_signed_ballot_is_not_counted():
    _priv, authority, poll = _poll()
    _cid, att, _ticket = _cast(Web(), 0)
    altered = {"record": dict(att.record, choice=1), "attestation": envelope(att)["attestation"]}
    other_priv, _ = crypto.generate_keypair()
    other_key = {"record": att.record,
                 "attestation": _signed_by(other_priv, att.record)["attestation"]}
    res = authority.certify_result(poll, [altered, other_key])
    assert res.record["total_voters"] == 0


def test_unsigned_revote_cannot_replace_a_signed_vote():
    _priv, authority, poll = _poll()
    web = Web()
    _cid, att, _ticket = _cast(web, 0)
    web.weave(_bare(1, nullifier=att.record["scope_nullifier"], seq=10**9))
    res = authority.certify_result(poll, collect_ballots(web, SCOPE, POLL))
    assert res.record["results"] == [[0, 1]]


# ------------------------------------------------------------- tickets (gated polls)
def test_gated_poll_binds_nullifier_to_ticket_holder():
    _priv, authority, poll = _poll()
    web = Web()
    _cid, att, ticket = _cast(web, 0)
    other_priv, _ = crypto.generate_keypair()
    web.weave(_signed_by(other_priv, dict(att.record, choice=1, seq=10**9)))
    ballots = collect_ballots(web, SCOPE, POLL)
    assert len(ballots) == 2                    # both are validly signed ...
    gated = authority.certify_result(poll, ballots, tickets=[ticket])
    assert gated.record["results"] == [[0, 1]]  # ... but only the ticket holder counts
    assert audit_result(gated, poll, ballots, tickets=[ticket])
    assert not verify_result(gated.record, poll, ballots)  # auditor must use the same tickets


def test_gated_poll_counts_only_issued_tickets():
    _priv, authority, poll = _poll()
    web = Web()
    _cid, _att, issued = _cast(web, 0)
    _cast(web, 1)                               # self-built ticket, never issued for this poll
    ballots = collect_ballots(web, SCOPE, POLL)
    assert authority.certify_result(poll, ballots).record["total_voters"] == 2  # not gated
    gated = authority.certify_result(poll, ballots, tickets=[issued])
    assert gated.record["total_voters"] == 1 and gated.record["results"] == [[0, 1]]


def test_gated_poll_respects_ticket_window():
    _priv, authority, poll = _poll()
    web = Web()
    priv, addr, nullifier, ticket = _voter()
    short = replace(ticket, not_before=0, not_after=120)
    _cast(web, 0, voter=(priv, addr, nullifier, short), cast_at=150)
    res = authority.certify_result(poll, collect_ballots(web, SCOPE, POLL), tickets=[short])
    assert res.record["total_voters"] == 0


def test_tickets_may_be_plain_dicts():
    _priv, authority, poll = _poll()
    web = Web()
    _cid, _att, ticket = _cast(web, 1)
    as_dict = {"scope": ticket.scope, "scope_nullifier": ticket.scope_nullifier,
               "holder_pairwise": ticket.holder_pairwise, "not_before": ticket.not_before,
               "not_after": ticket.not_after}
    res = authority.certify_result(poll, collect_ballots(web, SCOPE, POLL), tickets=[as_dict])
    assert res.record["results"] == [[1, 1]]


# ------------------------------------------------------------- ranked and liquid results
def test_ranked_result_counts_only_signed_ballots():
    priv, _authority, poll = _poll(options=3)
    vpriv, addr, nullifier, ticket = _voter()
    att = emit_ranked_ballot(RankedBallot(scope=SCOPE, poll_id=POLL, ranking=(2, 0), voter=addr,
                                          scope_nullifier=nullifier, cast_at=150), ticket, vpriv)
    bare = {"kind": "vbank-ranked-ballot", "scope": SCOPE, "poll_id": POLL, "ranking": [1],
            "actor": "pls1x", "scope_nullifier": os.urandom(16).hex(), "seq": 0, "cast_at": 150}
    res = certify_ranked_result(poll, [envelope(att), bare, bare], priv)
    assert res.record["voters"] == 1 and res.record["winner"] == 2


def test_liquid_result_counts_only_signed_delegations_and_ballots():
    priv, _authority, poll = _poll(options=2)
    web = Web()
    _cid, att, ticket = _cast(web, 1)
    dpriv, daddr, dnull, dticket = _voter()
    deleg = emit_delegation(Delegation(scope=SCOPE, poll_id=POLL, delegator=daddr,
                                       delegator_nullifier=dnull,
                                       delegate_nullifier=att.record["scope_nullifier"]),
                            dticket, dpriv)
    bare_deleg = {"kind": DELEGATION_KIND, "scope": SCOPE, "poll_id": POLL, "actor": "pls1x",
                  "scope_nullifier": os.urandom(16).hex(),
                  "delegate_nullifier": att.record["scope_nullifier"], "seq": 0}
    ballots = collect_ballots(web, SCOPE, POLL) + [_bare(0), _bare(0)]
    res = certify_liquid_result(poll, ballots, [envelope(deleg), bare_deleg, bare_deleg], priv)
    assert res.record["results"] == [[1, 2]]
    assert res.record["direct_voters"] == 1 and res.record["delegations"] == 1
    # gated: a delegation without an issued ticket no longer counts
    gated = certify_liquid_result(poll, ballots, [envelope(deleg)], priv, tickets=[ticket])
    assert gated.record["results"] == [[1, 1]] and gated.record["delegations"] == 0


@pytest.mark.parametrize("item", [None, 7, "x", {}, {"record": {}, "attestation": "nope"}])
def test_malformed_items_are_skipped_not_fatal(item):
    _priv, authority, poll = _poll()
    assert authority.certify_result(poll, [item]).record["total_voters"] == 0
