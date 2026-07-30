"""P2P limit-order matching for token swaps, settled via existing Knit/Fiber transfers.

Order matching is deterministic (price-time priority over integer amounts and
fixed-point ``vfloat`` prices, never plain floats — a swap price is a ratio that
must hash and compare identically across peers, exactly the reason ``vfloat``
exists for the PQ/float kernel). Because matching is deterministic, it does not
need full PoUW re-verification the way a worker's arbitrary computation would;
it only needs a signed orderbook log so any peer can audit that a trade was
matched fairly from the orders actually posted.

Scope, deliberately narrow (per the architecture-status "next horizon" note):
this module matches orders and returns ``Trade`` records. It holds no keys and
moves no value itself — the caller settles a matched trade with the existing
two-party ``Knit`` transfer (one ``Knit`` per leg), the same way ``vank.loan``
matches offers/requests but leaves cash movement to its own ledger postings.
A future iteration could add an AMM; this starts with simple limit-order
matching only, per the same reasoning ``vank.loan`` never became a pooled fund.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from enum import Enum

__all__ = [
    "Side",
    "LimitOrder",
    "Trade",
    "OrderBook",
]


class Side(Enum):
    BUY = "buy"    # buying `base` with `quote`
    SELL = "sell"  # selling `base` for `quote`


def _trade_id(buy_order: str, sell_order: str, amount: int, price: int, timestamp: float) -> str:
    """Content-derived trade id: any peer recomputing the same match gets the same id.

    Domain-separated SHA-256 over the matched fields, mirroring the digest convention
    already used for ``Registration``/``DesignAtom`` identity elsewhere in this codebase.
    """
    parts = f"vank:trade|{buy_order}|{sell_order}|{amount}|{price}|{timestamp}".encode()
    return hashlib.sha256(parts).hexdigest()


@dataclass
class LimitOrder:
    id: str
    owner: str            # PLS address / pubkey placing the order
    side: Side
    base: str              # token symbol being bought/sold
    quote: str              # token symbol the price is denominated in
    amount: int            # amount of `base`, in its smallest unit (matches Knit.amount)
    price: int             # vfloat-scaled (SCALE = 10**18): quote per 1 base
    created_at: float
    active: bool = True
    filled: int = 0

    def __post_init__(self) -> None:
        if self.amount <= 0:
            raise ValueError("amount must be positive")
        if self.price <= 0:
            raise ValueError("price must be positive")

    @property
    def remaining(self) -> int:
        return self.amount - self.filled


@dataclass
class Trade:
    id: str
    buy_order: str
    sell_order: str
    base: str
    quote: str
    amount: int          # base amount exchanged
    price: int            # vfloat-scaled price the trade executed at (maker's price)
    timestamp: float

    def as_log_dict(self) -> dict:
        """Canonical fields for a signed orderbook log entry.

        This module holds no keys, so it does not sign — the caller (who has the
        matched parties' ``AccountNode``s) is responsible for having both sides sign
        this dict (or an equivalent canonical encoding) as the audit record alongside
        the settling ``Knit``s.
        """
        return {
            "id": self.id,
            "buy_order": self.buy_order,
            "sell_order": self.sell_order,
            "base": self.base,
            "quote": self.quote,
            "amount": self.amount,
            "price": self.price,
            "timestamp": self.timestamp,
        }


class OrderBook:
    """One base/quote market: post limit orders, match by price-time priority.

    Not an AMM: an order only fills against a resting order at that resting order's
    own price (maker sets price, taker crosses it) — the same maker/taker shape as
    ``vank.loan.LoanMarket.match``, applied to a continuous book instead of a
    single best-match lookup.
    """

    def __init__(self, base: str, quote: str) -> None:
        if base == quote:
            raise ValueError("base and quote must differ")
        self.base = base
        self.quote = quote
        self._orders: list[LimitOrder] = []
        self._trades: list[Trade] = []

    def post_order(self, order: LimitOrder) -> None:
        if order.base != self.base or order.quote != self.quote:
            raise ValueError(
                f"order is for {order.base}/{order.quote}, book is {self.base}/{self.quote}"
            )
        self._orders.append(order)

    def open_orders(self, side: Side | None = None) -> list[LimitOrder]:
        return [
            o for o in self._orders
            if o.active and o.remaining > 0 and (side is None or o.side is side)
        ]

    def match(self, taker: LimitOrder, *, timestamp: float) -> list[Trade]:
        """Cross ``taker`` against resting orders on the opposite side, then rest it.

        A BUY taker crosses SELL orders priced at or below ``taker.price``, cheapest
        first. A SELL taker crosses BUY orders priced at or above ``taker.price``,
        priciest first. Ties break by order id — a total order every peer computes
        identically, since wall-clock insertion time is not shared across peers.
        ``taker`` is posted to the book afterward (fully filled orders are inactive
        but stay in the log for audit).
        """
        if taker.base != self.base or taker.quote != self.quote:
            raise ValueError(
                f"order is for {taker.base}/{taker.quote}, book is {self.base}/{self.quote}"
            )
        opposite = Side.SELL if taker.side is Side.BUY else Side.BUY
        book = self.open_orders(opposite)
        if taker.side is Side.BUY:
            candidates = sorted(
                (o for o in book if o.price <= taker.price), key=lambda o: (o.price, o.id)
            )
        else:
            candidates = sorted(
                (o for o in book if o.price >= taker.price), key=lambda o: (-o.price, o.id)
            )

        trades: list[Trade] = []
        for maker in candidates:
            if taker.remaining <= 0:
                break
            fill = min(taker.remaining, maker.remaining)
            if fill <= 0:
                continue
            maker.filled += fill
            taker.filled += fill
            buy_id = taker.id if taker.side is Side.BUY else maker.id
            sell_id = maker.id if taker.side is Side.BUY else taker.id
            trade = Trade(
                id=_trade_id(buy_id, sell_id, fill, maker.price, timestamp),
                buy_order=buy_id,
                sell_order=sell_id,
                base=self.base,
                quote=self.quote,
                amount=fill,
                price=maker.price,
                timestamp=timestamp,
            )
            trades.append(trade)
            self._trades.append(trade)
            if maker.remaining <= 0:
                maker.active = False

        if taker.remaining <= 0:
            taker.active = False
        self._orders.append(taker)
        return trades

    def trade_history(self) -> list[Trade]:
        return list(self._trades)
