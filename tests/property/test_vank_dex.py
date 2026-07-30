"""Property tests for vank.dex — limit-order matching, price-time priority, determinism.

vank.dex holds no keys and settles nothing itself; these tests check the matching
engine's own invariants: determinism (any peer recomputing the same match gets the
same trades), price-time priority, partial fills, and input validation. Settlement
via Knit/Fiber is the caller's responsibility and is out of scope here.
"""

import pytest

from vank.dex import LimitOrder, OrderBook, Side, Trade

_T0 = 1_700_000_000.0
SCALE = 10 ** 18  # matches knitweb_vank.vfloat.SCALE


def _order(id, owner, side, amount, price, base="PAR", quote="PLS", created_at=_T0):
    return LimitOrder(
        id=id, owner=owner, side=side, base=base, quote=quote,
        amount=amount, price=price, created_at=created_at,
    )


# ── Basic matching ────────────────────────────────────────────────────────────

def test_buy_crosses_a_cheaper_resting_sell():
    book = OrderBook("PAR", "PLS")
    sell = _order("s1", "alice", Side.SELL, amount=100, price=2 * SCALE)
    book.post_order(sell)
    buy = _order("b1", "bob", Side.BUY, amount=100, price=3 * SCALE)  # willing to pay more
    trades = book.match(buy, timestamp=_T0)
    assert len(trades) == 1
    t = trades[0]
    assert t.amount == 100
    assert t.price == 2 * SCALE  # maker's (resting) price wins, not the taker's
    assert t.buy_order == "b1" and t.sell_order == "s1"


def test_no_match_when_no_crossing_price():
    book = OrderBook("PAR", "PLS")
    book.post_order(_order("s1", "alice", Side.SELL, amount=100, price=5 * SCALE))
    buy = _order("b1", "bob", Side.BUY, amount=100, price=3 * SCALE)  # won't pay enough
    trades = book.match(buy, timestamp=_T0)
    assert trades == []
    assert buy in book.open_orders(Side.BUY)  # rests on the book unfilled


def test_sell_crosses_a_higher_resting_buy():
    book = OrderBook("PAR", "PLS")
    book.post_order(_order("b1", "bob", Side.BUY, amount=50, price=4 * SCALE))
    sell = _order("s1", "alice", Side.SELL, amount=50, price=3 * SCALE)  # accepts less
    trades = book.match(sell, timestamp=_T0)
    assert len(trades) == 1
    assert trades[0].price == 4 * SCALE  # maker's price


# ── Price-time priority ───────────────────────────────────────────────────────

def test_cheapest_sell_fills_first_for_a_buy_taker():
    book = OrderBook("PAR", "PLS")
    book.post_order(_order("s_expensive", "alice", Side.SELL, amount=100, price=3 * SCALE))
    book.post_order(_order("s_cheap", "carol", Side.SELL, amount=100, price=2 * SCALE))
    buy = _order("b1", "bob", Side.BUY, amount=100, price=3 * SCALE)
    trades = book.match(buy, timestamp=_T0)
    assert len(trades) == 1
    assert trades[0].sell_order == "s_cheap"


def test_priciest_buy_fills_first_for_a_sell_taker():
    book = OrderBook("PAR", "PLS")
    book.post_order(_order("b_low", "alice", Side.BUY, amount=100, price=2 * SCALE))
    book.post_order(_order("b_high", "carol", Side.BUY, amount=100, price=3 * SCALE))
    sell = _order("s1", "bob", Side.SELL, amount=100, price=2 * SCALE)
    trades = book.match(sell, timestamp=_T0)
    assert len(trades) == 1
    assert trades[0].buy_order == "b_high"


def test_equal_price_ties_break_by_order_id_deterministically():
    book = OrderBook("PAR", "PLS")
    book.post_order(_order("s_zzz", "alice", Side.SELL, amount=50, price=2 * SCALE))
    book.post_order(_order("s_aaa", "carol", Side.SELL, amount=50, price=2 * SCALE))
    buy = _order("b1", "bob", Side.BUY, amount=50, price=2 * SCALE)
    trades = book.match(buy, timestamp=_T0)
    assert trades[0].sell_order == "s_aaa"  # lexicographically-smaller id wins the tie


# ── Partial fills ──────────────────────────────────────────────────────────────

def test_partial_fill_across_multiple_makers():
    book = OrderBook("PAR", "PLS")
    book.post_order(_order("s1", "alice", Side.SELL, amount=30, price=2 * SCALE))
    book.post_order(_order("s2", "carol", Side.SELL, amount=30, price=2 * SCALE))
    buy = _order("b1", "bob", Side.BUY, amount=50, price=2 * SCALE)
    trades = book.match(buy, timestamp=_T0)
    assert sum(t.amount for t in trades) == 50
    assert len(trades) == 2
    # 20 of s2 remains resting
    remaining_sells = book.open_orders(Side.SELL)
    assert len(remaining_sells) == 1
    assert remaining_sells[0].remaining == 10


def test_fully_filled_maker_leaves_the_book():
    book = OrderBook("PAR", "PLS")
    book.post_order(_order("s1", "alice", Side.SELL, amount=50, price=2 * SCALE))
    buy = _order("b1", "bob", Side.BUY, amount=50, price=2 * SCALE)
    book.match(buy, timestamp=_T0)
    assert book.open_orders(Side.SELL) == []


def test_partially_filled_taker_rests_for_the_remainder():
    book = OrderBook("PAR", "PLS")
    book.post_order(_order("s1", "alice", Side.SELL, amount=20, price=2 * SCALE))
    buy = _order("b1", "bob", Side.BUY, amount=50, price=2 * SCALE)
    trades = book.match(buy, timestamp=_T0)
    assert sum(t.amount for t in trades) == 20
    resting_buys = book.open_orders(Side.BUY)
    assert len(resting_buys) == 1 and resting_buys[0].remaining == 30


# ── Determinism (any peer recomputing the match agrees) ───────────────────────

def test_trade_id_is_deterministic_from_matched_fields():
    book_a = OrderBook("PAR", "PLS")
    book_a.post_order(_order("s1", "alice", Side.SELL, amount=100, price=2 * SCALE))
    trades_a = book_a.match(_order("b1", "bob", Side.BUY, amount=100, price=2 * SCALE), timestamp=_T0)

    book_b = OrderBook("PAR", "PLS")  # a second, independent "peer" recomputing the same match
    book_b.post_order(_order("s1", "alice", Side.SELL, amount=100, price=2 * SCALE))
    trades_b = book_b.match(_order("b1", "bob", Side.BUY, amount=100, price=2 * SCALE), timestamp=_T0)

    assert trades_a[0].id == trades_b[0].id


def test_trade_log_dict_is_stable_and_complete():
    book = OrderBook("PAR", "PLS")
    book.post_order(_order("s1", "alice", Side.SELL, amount=100, price=2 * SCALE))
    trades = book.match(_order("b1", "bob", Side.BUY, amount=100, price=2 * SCALE), timestamp=_T0)
    d = trades[0].as_log_dict()
    assert d == {
        "id": trades[0].id, "buy_order": "b1", "sell_order": "s1",
        "base": "PAR", "quote": "PLS", "amount": 100, "price": 2 * SCALE, "timestamp": _T0,
    }


# ── Validation guards ──────────────────────────────────────────────────────────

def test_order_book_rejects_same_base_and_quote():
    with pytest.raises(ValueError):
        OrderBook("PAR", "PAR")


def test_post_order_rejects_wrong_market():
    book = OrderBook("PAR", "PLS")
    with pytest.raises(ValueError):
        book.post_order(_order("s1", "alice", Side.SELL, amount=10, price=SCALE, base="PAR", quote="USD"))


def test_match_rejects_wrong_market():
    book = OrderBook("PAR", "PLS")
    with pytest.raises(ValueError):
        book.match(
            _order("b1", "bob", Side.BUY, amount=10, price=SCALE, base="PAR", quote="USD"),
            timestamp=_T0,
        )


def test_limit_order_rejects_nonpositive_amount_or_price():
    with pytest.raises(ValueError):
        _order("x", "alice", Side.SELL, amount=0, price=SCALE)
    with pytest.raises(ValueError):
        _order("x", "alice", Side.SELL, amount=10, price=0)
    with pytest.raises(ValueError):
        _order("x", "alice", Side.SELL, amount=-5, price=SCALE)
