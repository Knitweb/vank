"""P2P limit-order matching for token swaps, settled via existing Knit/Fiber transfers.

This is a port of the archived ``Knitweb/bt`` orderbook's actual algorithm and
data model (``src/bt/{models,orderbook,trust,money}.py``) — that repo's DEX code
was shelved, never absorbed into anything live (its own "absorbed into the pulse
ledger" description turned out to describe a rationale doc, not a code
migration; see the bt-orderbook-vank-dex backlog note). Ported here rather than
depended on, because taking a runtime dependency on an archived repo with no
package index would just move the packaging problem, not solve it.

What's ported as-is: the ``Asset``/``Pair`` model, ``Order``'s full field set
(expiry, nonce, min-fill, trust gating, settlement kind), content-derived
order/trade ids, ``TrustBook``'s explainable signed trust scoring, and the
periodic whole-book ``match()``/``_next_match()`` matching algorithm (any two
crossing resting orders anywhere in the book can match — not only a single
incoming taker), with its self-trade exclusion and trust-gating built in.

What's adapted rather than copied: signing uses this codebase's own
:class:`~knitweb.fabric.attest.Attestation` (already used by ``knitweb_vank``
for ballots) instead of bt's bespoke ``SignedOrder``/``Keypair`` types; ids use
:func:`knitweb.core.canonical.cid` instead of bt's own ``record_id`` hex
format; bt's 8-decimal ``BT_DECIMALS``/``BT_MAX_MAJOR_UNITS`` (specific to BT's
own asset) become an 18-decimal default matching this codebase's existing
``vfloat`` fixed-point scale, with no hardcoded business cap (see
``vank.money``).

Matching is deterministic and needs no PoUW re-verification (it's pure integer
arithmetic over already-signed orders) — it only needs the resulting ``Trade``
log signed by both matched parties so any peer can audit that a trade was
matched fairly from the orders actually posted. This module holds no keys and
moves no value itself: the caller settles a matched trade with the existing
two-party ``Knit`` transfer (one ``Knit`` per leg), the same separation
``vank.loan`` keeps between matching and ledger posting.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

from knitweb.core import canonical, crypto
from knitweb.fabric.attest import Attestation

from vank.money import (
    DEFAULT_DECIMALS,
    max_atoms_for_decimals,
    quote_amount_atoms,
    validate_atoms,
    validate_decimals,
)

__all__ = [
    "Side",
    "Asset",
    "Pair",
    "LimitOrder",
    "BookEntry",
    "Trade",
    "TRUST_KINDS",
    "TrustAttestation",
    "TrustBook",
    "OrderBook",
]


class Side(Enum):
    BUY = "buy"    # buying `base` with `quote`
    SELL = "sell"  # selling `base` for `quote`


@dataclass(frozen=True)
class Asset:
    """A token on a specific chain — the unit ``LimitOrder``/``Trade`` amounts are in."""

    symbol: str
    chain: str
    address: str = ""
    decimals: int = DEFAULT_DECIMALS

    def __post_init__(self) -> None:
        if not self.symbol or not self.chain:
            raise ValueError("asset symbol and chain are required")
        validate_decimals(self.decimals)

    def as_record(self) -> dict:
        return {
            "symbol": self.symbol, "chain": self.chain,
            "address": self.address, "decimals": self.decimals,
        }


@dataclass(frozen=True)
class Pair:
    base: Asset
    quote: Asset

    def __post_init__(self) -> None:
        if self.base == self.quote:
            raise ValueError("pair assets must differ")

    @property
    def symbol(self) -> str:
        return f"{self.base.symbol}/{self.quote.symbol}"

    def as_record(self) -> dict:
        return {"base": self.base.as_record(), "quote": self.quote.as_record()}


@dataclass(frozen=True)
class LimitOrder:
    """An immutable, signed order claim. Fill-state lives on ``BookEntry``, not here."""

    owner: str            # PLS address placing the order (must sign its own record)
    pair: Pair
    side: Side
    price_atoms: int       # quote atoms per 1 base atom
    quantity_atoms: int    # amount of `base`, in its smallest unit
    expires_at: int        # epoch seconds; must be > created_at
    nonce: str             # disambiguates otherwise-identical orders' content id
    created_at: int        # epoch seconds — canonical.encode() rejects floats
    min_quantity_atoms: int = 0   # smallest acceptable partial fill
    trust_min: int = 0             # counterparty's required TrustBook score (0-100)
    settlement: str = "atomic-swap"

    def __post_init__(self) -> None:
        if not crypto.is_valid_address(self.owner):
            raise ValueError("owner must be a valid PLS address")
        if not isinstance(self.side, Side):
            raise TypeError("side must be a Side")
        if not self.nonce:
            raise ValueError("nonce is required")
        for name, value in (("expires_at", self.expires_at), ("created_at", self.created_at)):
            if not isinstance(value, int) or isinstance(value, bool):
                raise TypeError(f"{name} must be an int (epoch seconds)")
        if self.expires_at <= self.created_at:
            raise ValueError("expires_at must be after created_at")
        if not 0 <= self.trust_min <= 100:
            raise ValueError("trust_min must be between 0 and 100")
        validate_atoms(
            self.price_atoms, field="price_atoms",
            max_atoms=max_atoms_for_decimals(self.pair.quote.decimals),
        )
        validate_atoms(
            self.quantity_atoms, field="quantity_atoms",
            max_atoms=max_atoms_for_decimals(self.pair.base.decimals),
        )
        validate_atoms(
            self.min_quantity_atoms, field="min_quantity_atoms",
            max_atoms=max_atoms_for_decimals(self.pair.base.decimals), allow_zero=True,
        )
        if self.min_quantity_atoms > self.quantity_atoms:
            raise ValueError("min_quantity_atoms must be between zero and quantity_atoms")
        # Also rejects a price/quantity pair whose quote-side value would overflow.
        quote_amount_atoms(
            self.price_atoms, self.quantity_atoms, self.pair.base.decimals,
            max_price_atoms=max_atoms_for_decimals(self.pair.quote.decimals),
            max_quantity_atoms=max_atoms_for_decimals(self.pair.base.decimals),
            max_quote_atoms=max_atoms_for_decimals(self.pair.quote.decimals),
        )

    def as_record(self) -> dict:
        """Canonical fields this order's owner signs — this module's Sybil/forgery seam."""
        return {
            "owner": self.owner,
            "pair": self.pair.as_record(),
            "side": self.side.value,
            "price_atoms": self.price_atoms,
            "quantity_atoms": self.quantity_atoms,
            "expires_at": self.expires_at,
            "nonce": self.nonce,
            "created_at": self.created_at,
            "min_quantity_atoms": self.min_quantity_atoms,
            "trust_min": self.trust_min,
            "settlement": self.settlement,
        }

    @property
    def order_id(self) -> str:
        """Content id — two peers building the same order agree on its id without asking."""
        return canonical.cid(self.as_record())


@dataclass
class BookEntry:
    """A resting order plus its own mutable fill-state (the order itself stays immutable)."""

    order: LimitOrder
    attestation: Attestation
    remaining_atoms: int

    @property
    def order_id(self) -> str:
        return self.order.order_id

    @property
    def owner(self) -> str:
        return self.order.owner


@dataclass(frozen=True)
class Trade:
    pair: Pair
    price_atoms: int          # atoms of quote per 1 atom of base — the maker's price
    quantity_atoms: int        # base amount exchanged
    buy_order_id: str
    sell_order_id: str
    buy_owner: str
    sell_owner: str
    created_at: int             # epoch seconds — canonical.encode() rejects floats

    @property
    def quote_quantity_atoms(self) -> int:
        return quote_amount_atoms(
            self.price_atoms, self.quantity_atoms, self.pair.base.decimals,
            max_price_atoms=max_atoms_for_decimals(self.pair.quote.decimals),
            max_quantity_atoms=max_atoms_for_decimals(self.pair.base.decimals),
            max_quote_atoms=max_atoms_for_decimals(self.pair.quote.decimals),
        )

    def as_record(self) -> dict:
        return {
            "pair": self.pair.as_record(),
            "price_atoms": self.price_atoms,
            "quantity_atoms": self.quantity_atoms,
            "buy_order_id": self.buy_order_id,
            "sell_order_id": self.sell_order_id,
            "buy_owner": self.buy_owner,
            "sell_owner": self.sell_owner,
            "created_at": self.created_at,
        }

    @property
    def trade_id(self) -> str:
        return canonical.cid(self.as_record())

    def as_log_dict(self) -> dict:
        """Canonical fields for a signed orderbook log entry.

        This module holds no keys, so it does not sign — the caller (who has the
        matched parties' ``AccountNode``s) is responsible for having both sides sign
        this dict as the audit record alongside the settling ``Knit``s.
        """
        d = self.as_record()
        d["trade_id"] = self.trade_id
        d["quote_quantity_atoms"] = self.quote_quantity_atoms
        return d


TRUST_KINDS = frozenset({
    "reserve_evidence", "settlement_history", "identity_check",
    "business_check", "dispute", "uptime",
})


@dataclass(frozen=True)
class TrustAttestation:
    """One signed, explainable piece of trust evidence about ``subject``."""

    issuer: str
    subject: str
    kind: str
    score_delta: int   # -100..100
    issued_at: int
    expires_at: int
    evidence: str
    note: str = ""

    def __post_init__(self) -> None:
        if self.kind not in TRUST_KINDS:
            raise ValueError(f"unknown trust attestation kind: {self.kind}")
        if not crypto.is_valid_address(self.issuer) or not crypto.is_valid_address(self.subject):
            raise ValueError("issuer and subject must be valid PLS addresses")
        if not -100 <= self.score_delta <= 100:
            raise ValueError("score_delta must be between -100 and 100")
        if self.expires_at <= self.issued_at:
            raise ValueError("expires_at must be after issued_at")
        if not self.evidence:
            raise ValueError("evidence is required")

    def as_record(self) -> dict:
        return {
            "issuer": self.issuer, "subject": self.subject, "kind": self.kind,
            "score_delta": self.score_delta, "issued_at": self.issued_at,
            "expires_at": self.expires_at, "evidence": self.evidence, "note": self.note,
        }

    @property
    def attestation_id(self) -> str:
        return canonical.cid(self.as_record())


class TrustBook:
    """Signed trust evidence, scored 0-100 per subject, with a human-readable rationale."""

    def __init__(self) -> None:
        self._entries: dict[str, tuple[TrustAttestation, Attestation]] = {}

    def add(self, trust: TrustAttestation, attestation: Attestation, now: int | None = None) -> str:
        if now is not None and trust.expires_at <= now:
            raise ValueError("trust attestation is expired")
        if attestation.record != trust.as_record():
            raise ValueError("attestation does not match this trust attestation's own fields")
        if not attestation.verify(author_field="issuer"):
            raise ValueError("attestation signature does not verify for this issuer")
        self._entries[trust.attestation_id] = (trust, attestation)
        return trust.attestation_id

    def active_for(self, subject: str, now: int | None = None) -> list[TrustAttestation]:
        values = [
            t for t, _ in self._entries.values()
            if t.subject == subject and (now is None or t.expires_at > now)
        ]
        return sorted(values, key=lambda t: (t.issued_at, t.attestation_id))

    def score(self, subject: str, now: int | None = None) -> int:
        total = sum(t.score_delta for t in self.active_for(subject, now))
        return max(0, min(100, total))

    def explain(self, subject: str, now: int | None = None) -> str:
        active = self.active_for(subject, now)
        score = self.score(subject, now)
        if not active:
            return "No trust evidence is known for this peer yet."
        positives = [t for t in active if t.score_delta > 0]
        negatives = [t for t in active if t.score_delta < 0]
        parts = [f"Trust score is {score}/100 based on {len(active)} signed evidence record(s)."]
        if positives:
            labels = ", ".join(sorted({t.kind.replace("_", " ") for t in positives}))
            parts.append(f"Positive evidence: {labels}.")
        if negatives:
            labels = ", ".join(sorted({t.kind.replace("_", " ") for t in negatives}))
            parts.append(f"Risk evidence: {labels}.")
        strongest = max(active, key=lambda t: abs(t.score_delta))
        parts.append(f"Most important note: {strongest.note}")
        return " ".join(parts)


class OrderBook:
    """One base/quote market: rest signed orders, then periodically clear the whole book.

    Not a per-taker crossing engine: ``add()`` only rests an order; ``match()`` scans
    the *entire* resting book for the highest-priority crossing pair, executes it, and
    repeats until no crossing pair remains — a batch clearing pass, not a stream of
    single-taker fills. Any two resting orders can match each other, from whichever
    peers posted them and in whatever order they arrived.
    """

    def __init__(self, pair: Pair) -> None:
        self.pair = pair
        self._entries: dict[str, BookEntry] = {}
        self._trades: list[Trade] = []

    def add(self, order: LimitOrder, attestation: Attestation, now: int | None = None) -> str:
        if order.pair != self.pair:
            raise ValueError(f"order is for {order.pair.symbol}, book is {self.pair.symbol}")
        if now is not None and order.expires_at <= now:
            raise ValueError("order is expired")
        self._verify_order(order, attestation)
        if order.order_id not in self._entries:
            self._entries[order.order_id] = BookEntry(order, attestation, order.quantity_atoms)
        return order.order_id

    @staticmethod
    def _verify_order(order: LimitOrder, attestation: Attestation) -> None:
        """Refuse an order that isn't provably signed by its own claimed owner."""
        if attestation.record != order.as_record():
            raise ValueError("attestation does not match this order's own fields")
        if not attestation.verify(author_field="owner"):
            raise ValueError("attestation signature does not verify for this order's owner")

    def open_orders(self, side: Side | None = None, now: int | None = None) -> list[BookEntry]:
        entries = []
        for entry in self._entries.values():
            order = entry.order
            if entry.remaining_atoms <= 0:
                continue
            if entry.remaining_atoms < order.min_quantity_atoms:
                continue
            if now is not None and order.expires_at <= now:
                continue
            if side is not None and order.side is not side:
                continue
            entries.append(entry)
        return entries

    def match(self, now: int | None = None, trust_book: TrustBook | None = None) -> list[Trade]:
        """Clear every crossing pair in the book, highest-priority pair first.

        Price-time priority: cheapest sell / priciest buy, ties by order id — a total
        order every peer computes identically. A resting order never matches another
        resting order from the same ``owner`` (wash-trade prevention), and a match is
        skipped unless both sides' ``trust_min`` is met by the counterparty's
        ``trust_book`` score (when ``trust_book`` is given; orders that require trust
        cannot match at all without one).
        """
        trades: list[Trade] = []
        while True:
            buys = sorted(
                self.open_orders(Side.BUY, now),
                key=lambda e: (-e.order.price_atoms, e.order.created_at, e.order_id),
            )
            sells = sorted(
                self.open_orders(Side.SELL, now),
                key=lambda e: (e.order.price_atoms, e.order.created_at, e.order_id),
            )
            matched = self._next_match(buys, sells, trust_book)
            if matched is None:
                break
            buy, sell = matched
            # _next_match already filters out any pair failing this, so it can never
            # trigger here — documents the invariant rather than re-enforcing it.
            assert buy.order.price_atoms >= sell.order.price_atoms

            quantity_atoms = min(buy.remaining_atoms, sell.remaining_atoms)
            resting = (
                buy.order if (buy.order.created_at, buy.order_id) <= (sell.order.created_at, sell.order_id)
                else sell.order
            )
            trade = Trade(
                pair=self.pair,
                price_atoms=resting.price_atoms,
                quantity_atoms=quantity_atoms,
                buy_order_id=buy.order_id,
                sell_order_id=sell.order_id,
                buy_owner=buy.order.owner,
                sell_owner=sell.order.owner,
                created_at=max(buy.order.created_at, sell.order.created_at),
            )
            buy.remaining_atoms -= quantity_atoms
            sell.remaining_atoms -= quantity_atoms
            trades.append(trade)
            self._trades.append(trade)
        return trades

    def _next_match(
        self, buys: list[BookEntry], sells: list[BookEntry], trust_book: TrustBook | None,
    ) -> tuple[BookEntry, BookEntry] | None:
        for buy in buys:
            for sell in sells:
                if buy.owner == sell.owner:
                    continue  # wash-trade prevention: one owner can't cross their own orders
                if buy.order.price_atoms < sell.order.price_atoms:
                    continue
                quantity_atoms = min(buy.remaining_atoms, sell.remaining_atoms)
                if quantity_atoms < buy.order.min_quantity_atoms or quantity_atoms < sell.order.min_quantity_atoms:
                    continue
                if self._trust_allows(buy, sell, trust_book):
                    return buy, sell
        return None

    @staticmethod
    def _trust_allows(buy: BookEntry, sell: BookEntry, trust_book: TrustBook | None) -> bool:
        if trust_book is None:
            return buy.order.trust_min == 0 and sell.order.trust_min == 0
        return (
            trust_book.score(sell.owner) >= buy.order.trust_min
            and trust_book.score(buy.owner) >= sell.order.trust_min
        )

    def trade_history(self) -> list[Trade]:
        return list(self._trades)
