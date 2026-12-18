"""Signed envelopes for vank voting records — only verified ballots are counted.

A ballot (or delegation) record is content-addressed, so its CID stays a pure content hash.
The holder's signature lives next to it in an *envelope*, the same shape
:func:`knitweb.fabric.attest.node_is_attested` reads::

    {"record": {...}, "attestation": {"author": <pub hex>, "sig": <sig hex>, "author_field": "actor"}}

Every result function (:func:`~knitweb_vank.poll.certify_result`, ranked and liquid results, and
their ``verify_*`` / ``audit_*`` twins) passes its input through :func:`signed_records`. It
keeps a record only if the signature is valid and the record's ``actor`` is the signing key's
address. A bare record or an invalid envelope is skipped, never counted.

**Ticket gating.** When the personhood tickets issued for a poll are supplied, the poll is
ticket-gated: a record also needs a ticket with the same scope and ``scope_nullifier`` whose
``holder_pairwise`` is the record's signed ``actor``, and whose validity window contains the
record's ``cast_at`` (when it has one). This binds each nullifier to the person it was issued
to, so another key cannot vote or re-vote on it. Without tickets, only signatures are checked.
"""

from __future__ import annotations

from typing import Iterable, List, Optional

from knitweb.core import canonical
from knitweb.fabric.attest import Attestation, verify_record

__all__ = ["envelope", "signed_record", "signed_records", "unwrap", "collect_signed"]

_AUTHOR_FIELD = "actor"


def envelope(att: Attestation) -> dict:
    """The wire/fabric form of a signed record (see the module docstring)."""
    return {
        "record": att.record,
        "attestation": {"author": att.author_pub, "sig": att.sig, "author_field": _AUTHOR_FIELD},
    }


def unwrap(item) -> dict:
    """The record inside an envelope or :class:`Attestation`; any other value is returned as is."""
    if isinstance(item, Attestation):
        return item.record
    if isinstance(item, dict) and isinstance(item.get("record"), dict) and "attestation" in item:
        return item["record"]
    return item


def signed_record(item) -> Optional[dict]:
    """The record if ``item`` is a validly signed envelope or Attestation, else ``None``."""
    if isinstance(item, Attestation):
        record, author, sig = item.record, item.author_pub, item.sig
    elif isinstance(item, dict) and isinstance(item.get("attestation"), dict):
        att = item["attestation"]
        if att.get("author_field", _AUTHOR_FIELD) != _AUTHOR_FIELD:
            return None
        record, author, sig = item.get("record"), att.get("author"), att.get("sig")
    else:
        return None
    if not isinstance(author, str) or not isinstance(sig, str):
        return None
    if not verify_record(record, author, sig, author_field=_AUTHOR_FIELD):
        return None
    return record


def _ticket_field(ticket, name: str):
    return ticket.get(name) if isinstance(ticket, dict) else getattr(ticket, name, None)


def _admitted_by_ticket(record: dict, tickets: list) -> bool:
    cast_at = record.get("cast_at")
    for ticket in tickets:
        if (
            _ticket_field(ticket, "scope") == record.get("scope")
            and _ticket_field(ticket, "scope_nullifier") == record.get("scope_nullifier")
            and _ticket_field(ticket, "holder_pairwise") == record.get(_AUTHOR_FIELD)
        ):
            if cast_at is None:
                return True
            not_before = _ticket_field(ticket, "not_before")
            not_after = _ticket_field(ticket, "not_after")
            if (
                isinstance(cast_at, int)
                and isinstance(not_before, int)
                and isinstance(not_after, int)
                and not_before <= cast_at < not_after
            ):
                return True
    return False


def signed_records(items: Iterable, tickets: Optional[Iterable] = None) -> List[dict]:
    """Records of the validly signed ``items``; bare or invalid items are skipped.

    ``tickets`` are the personhood tickets issued for the poll (``PersonhoodTicket`` objects or
    dicts with the same fields). When any are given, the poll is ticket-gated (module docstring).
    """
    gate = list(tickets) if tickets is not None else []
    out: List[dict] = []
    for item in items:
        record = signed_record(item)
        if record is None:
            continue
        if gate and not _admitted_by_ticket(record, gate):
            continue
        out.append(record)
    return out


def collect_signed(web, kind: str, scope: str, poll_id: str) -> List[dict]:
    """Validly signed envelopes of ``kind`` for ``(scope, poll_id)`` in a woven Web.

    Bare records are ignored. One envelope per record CID, in record-CID order.
    """
    found: dict = {}
    for item in web.nodes.values():
        record = signed_record(item)
        if (
            record is not None
            and record.get("kind") == kind
            and record.get("scope") == scope
            and record.get("poll_id") == poll_id
        ):
            found.setdefault(canonical.cid(record), item)
    return [found[cid] for cid in sorted(found)]
