"""Property tests for vank.dex — limit-order matching, price-time priority, determinism.

vank.dex holds no keys and settles nothing itself; these tests check the matching
engine's own invariants: determinism (any peer recomputing the same match gets the
same trades), price-time priority, partial fills, attestation/ownership guards, and
wash-trade prevention. Settlement via Knit/Fiber is the caller's responsibility and
is out of scope here.
"""

import pytest

from knitweb.core import crypto
from knitweb.fabric.attest import attest

from vank.dex import LimitOrder, OrderBook, Side, Trade

_T0 = 1_700_000_000
SCALE = 10 ** 18  # matches knitweb_vank.vfloat.SCALE

# One real keypair per named test identity — reused across a test so "alice"
# always resolves to the same address, the same way two orders from the same
# real person would share a signing key.
_KEYS = {name: crypto.generate_keypair() for name in ("alice", "bob", "carol")}


def _addr(name):
    priv, pub = _KEYS[name]
    return crypto.address(pub)


def _order(id, owner_name, side, amount, price, base="PAR", quote="PLS", created_at=_T0):
    """Build a signed (order, attestation) pair for ``owner_name``."""
    priv, _ = _KEYS[owner_name]
    order = LimitOrder(
        id=id, owner=_addr(owner_name), side=side, base=base, quote=quote,
        amount=amount, price=price, created_at=created_at,
    )
    attestation = attest(order.as_record(), priv, author_field="owner")
    return order, attestation


# ── Basic matching ────────────────────────────────────────────────────────────

def test_buy_crosses_a_cheaper_resting_sell():
    book = OrderBook("PAR", "PLS")
    book.post_order(*_order("s1", "alice", Side.SELL, amount=100, price=2 * SCALE))
    buy, buy_att = _order("b1", "bob", Side.BUY, amount=100, price=3 * SCALE)  # willing to pay more
    trades = book.match(buy, buy_att, timestamp=_T0)
    assert len(trades) == 1
    t = trades[0]
    assert t.amount == 100
    assert t.price == 2 * SCALE  # maker's (resting) price wins, not the taker's
    assert t.buy_order == "b1" and t.sell_order == "s1"


def test_no_match_when_no_crossing_price():
    book = OrderBook("PAR", "PLS")
    book.post_order(*_order("s1", "alice", Side.SELL, amount=100, price=5 * SCALE))
    buy, buy_att = _order("b1", "bob", Side.BUY, amount=100, price=3 * SCALE)  # won't pay enough
    trades = book.match(buy, buy_att, timestamp=_T0)
    assert trades == []
    assert buy in book.open_orders(Side.BUY)  # rests on the book unfilled


def test_sell_crosses_a_higher_resting_buy():
    book = OrderBook("PAR", "PLS")
    book.post_order(*_order("b1", "bob", Side.BUY, amount=50, price=4 * SCALE))
    sell, sell_att = _order("s1", "alice", Side.SELL, amount=50, price=3 * SCALE)  # accepts less
    trades = book.match(sell, sell_att, timestamp=_T0)
    assert len(trades) == 1
    assert trades[0].price == 4 * SCALE  # maker's price


# ── Price-time priority ───────────────────────────────────────────────────────

def test_cheapest_sell_fills_first_for_a_buy_taker():
    book = OrderBook("PAR", "PLS")
    book.post_order(*_order("s_expensive", "alice", Side.SELL, amount=100, price=3 * SCALE))
    book.post_order(*_order("s_cheap", "carol", Side.SELL, amount=100, price=2 * SCALE))
    buy, buy_att = _order("b1", "bob", Side.BUY, amount=100, price=3 * SCALE)
    trades = book.match(buy, buy_att, timestamp=_T0)
    assert len(trades) == 1
    assert trades[0].sell_order == "s_cheap"


def test_priciest_buy_fills_first_for_a_sell_taker():
    book = OrderBook("PAR", "PLS")
    book.post_order(*_order("b_low", "alice", Side.BUY, amount=100, price=2 * SCALE))
    book.post_order(*_order("b_high", "carol", Side.BUY, amount=100, price=3 * SCALE))
    sell, sell_att = _order("s1", "bob", Side.SELL, amount=100, price=2 * SCALE)
    trades = book.match(sell, sell_att, timestamp=_T0)
    assert len(trades) == 1
    assert trades[0].buy_order == "b_high"


def test_equal_price_ties_break_by_order_id_deterministically():
    book = OrderBook("PAR", "PLS")
    book.post_order(*_order("s_zzz", "alice", Side.SELL, amount=50, price=2 * SCALE))
    book.post_order(*_order("s_aaa", "carol", Side.SELL, amount=50, price=2 * SCALE))
    buy, buy_att = _order("b1", "bob", Side.BUY, amount=50, price=2 * SCALE)
    trades = book.match(buy, buy_att, timestamp=_T0)
    assert trades[0].sell_order == "s_aaa"  # lexicographically-smaller id wins the tie


# ── Partial fills ──────────────────────────────────────────────────────────────

def test_partial_fill_across_multiple_makers():
    book = OrderBook("PAR", "PLS")
    book.post_order(*_order("s1", "alice", Side.SELL, amount=30, price=2 * SCALE))
    book.post_order(*_order("s2", "carol", Side.SELL, amount=30, price=2 * SCALE))
    buy, buy_att = _order("b1", "bob", Side.BUY, amount=50, price=2 * SCALE)
    trades = book.match(buy, buy_att, timestamp=_T0)
    assert sum(t.amount for t in trades) == 50
    assert len(trades) == 2
    # 20 of s2 remains resting
    remaining_sells = book.open_orders(Side.SELL)
    assert len(remaining_sells) == 1
    assert remaining_sells[0].remaining == 10


def test_fully_filled_maker_leaves_the_book():
    book = OrderBook("PAR", "PLS")
    book.post_order(*_order("s1", "alice", Side.SELL, amount=50, price=2 * SCALE))
    buy, buy_att = _order("b1", "bob", Side.BUY, amount=50, price=2 * SCALE)
    book.match(buy, buy_att, timestamp=_T0)
    assert book.open_orders(Side.SELL) == []


def test_partially_filled_taker_rests_for_the_remainder():
    book = OrderBook("PAR", "PLS")
    book.post_order(*_order("s1", "alice", Side.SELL, amount=20, price=2 * SCALE))
    buy, buy_att = _order("b1", "bob", Side.BUY, amount=50, price=2 * SCALE)
    trades = book.match(buy, buy_att, timestamp=_T0)
    assert sum(t.amount for t in trades) == 20
    resting_buys = book.open_orders(Side.BUY)
    assert len(resting_buys) == 1 and resting_buys[0].remaining == 30


# ── Determinism (any peer recomputing the match agrees) ───────────────────────

def test_trade_id_is_deterministic_from_matched_fields():
    book_a = OrderBook("PAR", "PLS")
    book_a.post_order(*_order("s1", "alice", Side.SELL, amount=100, price=2 * SCALE))
    buy_a, buy_a_att = _order("b1", "bob", Side.BUY, amount=100, price=2 * SCALE)
    trades_a = book_a.match(buy_a, buy_a_att, timestamp=_T0)

    book_b = OrderBook("PAR", "PLS")  # a second, independent "peer" recomputing the same match
    book_b.post_order(*_order("s1", "alice", Side.SELL, amount=100, price=2 * SCALE))
    buy_b, buy_b_att = _order("b1", "bob", Side.BUY, amount=100, price=2 * SCALE)
    trades_b = book_b.match(buy_b, buy_b_att, timestamp=_T0)

    assert trades_a[0].id == trades_b[0].id


def test_trade_log_dict_is_stable_and_complete():
    book = OrderBook("PAR", "PLS")
    book.post_order(*_order("s1", "alice", Side.SELL, amount=100, price=2 * SCALE))
    buy, buy_att = _order("b1", "bob", Side.BUY, amount=100, price=2 * SCALE)
    trades = book.match(buy, buy_att, timestamp=_T0)
    d = trades[0].as_log_dict()
    assert d == {
        "id": trades[0].id, "buy_order": "b1", "sell_order": "s1",
        "base": "PAR", "quote": "PLS", "amount": 100, "price": 2 * SCALE, "timestamp": _T0,
    }


# ── Wash-trade prevention ──────────────────────────────────────────────────────

def test_owner_cannot_cross_their_own_resting_order():
    book = OrderBook("PAR", "PLS")
    book.post_order(*_order("s1", "alice", Side.SELL, amount=100, price=2 * SCALE))
    buy, buy_att = _order("b1", "alice", Side.BUY, amount=100, price=2 * SCALE)  # same owner
    trades = book.match(buy, buy_att, timestamp=_T0)
    assert trades == []  # no self-trade
    assert book.open_orders(Side.SELL)[0].remaining == 100  # alice's sell untouched
    assert buy in book.open_orders(Side.BUY)  # alice's buy rests instead


def test_wash_trade_skip_falls_through_to_a_real_counterparty():
    book = OrderBook("PAR", "PLS")
    book.post_order(*_order("s_self", "alice", Side.SELL, amount=100, price=2 * SCALE))  # would wash-trade
    book.post_order(*_order("s_real", "carol", Side.SELL, amount=100, price=2 * SCALE))  # genuine counterparty
    buy, buy_att = _order("b1", "alice", Side.BUY, amount=100, price=2 * SCALE)
    trades = book.match(buy, buy_att, timestamp=_T0)
    assert len(trades) == 1
    assert trades[0].sell_order == "s_real"  # matched carol, skipped alice's own sell
    assert book.open_orders(Side.SELL)[0].id == "s_self"  # alice's sell still resting, untouched


# ── Attestation / ownership guards ─────────────────────────────────────────────

def test_post_order_rejects_a_forged_record():
    book = OrderBook("PAR", "PLS")
    order, attestation = _order("s1", "alice", Side.SELL, amount=100, price=2 * SCALE)
    tampered = LimitOrder(
        id=order.id, owner=order.owner, side=order.side, base=order.base, quote=order.quote,
        amount=999, price=order.price, created_at=order.created_at,  # amount changed post-signing
    )
    with pytest.raises(ValueError):
        book.post_order(tampered, attestation)


def test_attest_refuses_to_sign_a_record_under_someone_elses_address():
    """attest() itself is the first guard: bob's key can't attest alice's order record
    (the record's ``owner`` field doesn't match bob's derived address) — the property
    ``_verify_order`` ultimately depends on."""
    order, _ = _order("s1", "alice", Side.SELL, amount=100, price=2 * SCALE)
    with pytest.raises(ValueError):
        attest(order.as_record(), _KEYS["bob"][0], author_field="owner")


def test_match_rejects_an_unattested_taker():
    book = OrderBook("PAR", "PLS")
    book.post_order(*_order("s1", "alice", Side.SELL, amount=100, price=2 * SCALE))
    buy, _ = _order("b1", "bob", Side.BUY, amount=100, price=2 * SCALE)
    _, wrong_attestation = _order("other", "carol", Side.BUY, amount=1, price=SCALE)
    with pytest.raises(ValueError):
        book.match(buy, wrong_attestation, timestamp=_T0)


# ── Validation guards ──────────────────────────────────────────────────────────

def test_order_book_rejects_same_base_and_quote():
    with pytest.raises(ValueError):
        OrderBook("PAR", "PAR")


def test_post_order_rejects_wrong_market():
    book = OrderBook("PAR", "PLS")
    order, attestation = _order("s1", "alice", Side.SELL, amount=10, price=SCALE, base="PAR", quote="USD")
    with pytest.raises(ValueError):
        book.post_order(order, attestation)


def test_match_rejects_wrong_market():
    book = OrderBook("PAR", "PLS")
    order, attestation = _order("b1", "bob", Side.BUY, amount=10, price=SCALE, base="PAR", quote="USD")
    with pytest.raises(ValueError):
        book.match(order, attestation, timestamp=_T0)


def test_limit_order_rejects_nonpositive_amount_or_price():
    with pytest.raises(ValueError):
        _order("x", "alice", Side.SELL, amount=0, price=SCALE)
    with pytest.raises(ValueError):
        _order("x", "alice", Side.SELL, amount=10, price=0)
    with pytest.raises(ValueError):
        _order("x", "alice", Side.SELL, amount=-5, price=SCALE)


def test_limit_order_rejects_non_int_created_at():
    with pytest.raises(TypeError):
        LimitOrder(
            id="x", owner=_addr("alice"), side=Side.SELL, base="PAR", quote="PLS",
            amount=10, price=SCALE, created_at=1_700_000_000.0,
        )
