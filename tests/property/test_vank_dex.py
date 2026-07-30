"""Property tests for vank.dex — ported bt orderbook algorithm: batch clearing,
price-time priority, partial/min-quantity fills, wash-trade prevention, expiry,
and trust-gated matching. Determinism (any peer recomputing the match agrees)
and attestation/ownership guards are covered alongside.

vank.dex holds no keys and settles nothing itself; settlement via Knit/Fiber is
the caller's responsibility and is out of scope here.
"""

import pytest

from knitweb.core import crypto
from knitweb.fabric.attest import attest

from vank.dex import Asset, LimitOrder, OrderBook, Pair, Side, Trade, TrustAttestation, TrustBook

SCALE = 10 ** 18  # matches knitweb_vank.vfloat.SCALE
_T0 = 1_700_000_000
_EXP = _T0 + 3600

PAR = Asset(symbol="PAR", chain="knitweb")
PLS = Asset(symbol="PLS", chain="knitweb")
PAIR = Pair(base=PAR, quote=PLS)

# One real keypair per named test identity, reused across a test.
_KEYS = {name: crypto.generate_keypair() for name in ("alice", "bob", "carol")}


def _addr(name):
    priv, pub = _KEYS[name]
    return crypto.address(pub)


def _order(
    owner_name, side, price_atoms, quantity_atoms, *, nonce,
    pair=PAIR, created_at=_T0, expires_at=_EXP,
    min_quantity_atoms=0, trust_min=0,
):
    priv, _ = _KEYS[owner_name]
    order = LimitOrder(
        owner=_addr(owner_name), pair=pair, side=side,
        price_atoms=price_atoms, quantity_atoms=quantity_atoms,
        expires_at=expires_at, nonce=nonce, created_at=created_at,
        min_quantity_atoms=min_quantity_atoms, trust_min=trust_min,
    )
    attestation = attest(order.as_record(), priv, author_field="owner")
    return order, attestation


# ── Asset / Pair ───────────────────────────────────────────────────────────────

def test_asset_requires_symbol_and_chain():
    with pytest.raises(ValueError):
        Asset(symbol="", chain="knitweb")
    with pytest.raises(ValueError):
        Asset(symbol="PAR", chain="")


def test_pair_rejects_identical_assets():
    with pytest.raises(ValueError):
        Pair(base=PAR, quote=PAR)


def test_pair_symbol_is_base_slash_quote():
    assert PAIR.symbol == "PAR/PLS"


# ── LimitOrder validation ───────────────────────────────────────────────────────

def test_limit_order_rejects_nonpositive_price_or_quantity():
    with pytest.raises(ValueError):
        _order("alice", Side.SELL, price_atoms=0, quantity_atoms=10, nonce="n1")
    with pytest.raises(ValueError):
        _order("alice", Side.SELL, price_atoms=SCALE, quantity_atoms=0, nonce="n2")


def test_limit_order_requires_a_nonce():
    with pytest.raises(ValueError):
        LimitOrder(
            owner=_addr("alice"), pair=PAIR, side=Side.SELL,
            price_atoms=SCALE, quantity_atoms=10,
            expires_at=_EXP, nonce="", created_at=_T0,
        )


def test_limit_order_rejects_expiry_not_after_created_at():
    with pytest.raises(ValueError):
        _order("alice", Side.SELL, SCALE, 10, nonce="n1", created_at=_T0, expires_at=_T0)


def test_limit_order_rejects_trust_min_out_of_bounds():
    with pytest.raises(ValueError):
        _order("alice", Side.SELL, SCALE, 10, nonce="n1", trust_min=101)
    with pytest.raises(ValueError):
        _order("alice", Side.SELL, SCALE, 10, nonce="n1", trust_min=-1)


def test_limit_order_rejects_min_quantity_above_quantity():
    with pytest.raises(ValueError):
        _order("alice", Side.SELL, SCALE, 10, nonce="n1", min_quantity_atoms=11)


def test_order_id_is_content_derived_and_stable():
    order_a, _ = _order("alice", Side.SELL, SCALE, 10, nonce="same")
    order_b, _ = _order("alice", Side.SELL, SCALE, 10, nonce="same")
    assert order_a.order_id == order_b.order_id  # identical content -> identical id


def test_order_id_changes_with_nonce():
    order_a, _ = _order("alice", Side.SELL, SCALE, 10, nonce="n1")
    order_b, _ = _order("alice", Side.SELL, SCALE, 10, nonce="n2")
    assert order_a.order_id != order_b.order_id


# ── Attestation / ownership guards ─────────────────────────────────────────────

def test_add_rejects_a_forged_record():
    book = OrderBook(PAIR)
    order, attestation = _order("alice", Side.SELL, SCALE, 10, nonce="n1")
    tampered = LimitOrder(
        owner=order.owner, pair=order.pair, side=order.side,
        price_atoms=order.price_atoms, quantity_atoms=999,  # changed post-signing
        expires_at=order.expires_at, nonce=order.nonce, created_at=order.created_at,
    )
    with pytest.raises(ValueError):
        book.add(tampered, attestation)


def test_attest_refuses_to_sign_under_someone_elses_address():
    order, _ = _order("alice", Side.SELL, SCALE, 10, nonce="n1")
    with pytest.raises(ValueError):
        attest(order.as_record(), _KEYS["bob"][0], author_field="owner")


def test_add_rejects_an_expired_order():
    book = OrderBook(PAIR)
    order, attestation = _order("alice", Side.SELL, SCALE, 10, nonce="n1", created_at=_T0, expires_at=_T0 + 10)
    with pytest.raises(ValueError):
        book.add(order, attestation, now=_T0 + 20)


def test_add_rejects_wrong_market():
    book = OrderBook(PAIR)
    other_pair = Pair(base=PAR, quote=Asset(symbol="USD", chain="knitweb"))
    order, attestation = _order("alice", Side.SELL, SCALE, 10, nonce="n1", pair=other_pair)
    with pytest.raises(ValueError):
        book.add(order, attestation)


def test_add_is_idempotent_on_order_id():
    book = OrderBook(PAIR)
    order, attestation = _order("alice", Side.SELL, SCALE, 10, nonce="n1")
    book.add(order, attestation)
    book.add(order, attestation)  # re-adding the same order id is a no-op, not a duplicate
    assert len(book.open_orders(Side.SELL)) == 1


# ── Basic batch matching ────────────────────────────────────────────────────────

def test_buy_and_sell_cross_on_match():
    # alice rests before bob's crossing buy arrives, so her price is the one honored.
    book = OrderBook(PAIR)
    book.add(*_order("alice", Side.SELL, 2 * SCALE, 100, nonce="s1", created_at=_T0))
    book.add(*_order("bob", Side.BUY, 3 * SCALE, 100, nonce="b1", created_at=_T0 + 1))  # willing to pay more
    trades = book.match()
    assert len(trades) == 1
    assert trades[0].price_atoms == 2 * SCALE  # earlier-resting order's price wins
    assert trades[0].quantity_atoms == 100


def test_no_match_when_no_crossing_price():
    book = OrderBook(PAIR)
    book.add(*_order("alice", Side.SELL, 5 * SCALE, 100, nonce="s1"))
    book.add(*_order("bob", Side.BUY, 3 * SCALE, 100, nonce="b1"))
    assert book.match() == []
    assert len(book.open_orders(Side.BUY)) == 1  # rests unfilled


def test_cheapest_sell_matches_first():
    # Both sells rest before bob's buy arrives, so "the earlier order's price is
    # honored" and "the cheapest crossing sell is chosen" agree: carol's.
    book = OrderBook(PAIR)
    book.add(*_order("alice", Side.SELL, 3 * SCALE, 100, nonce="s_exp", created_at=_T0))
    book.add(*_order("carol", Side.SELL, 2 * SCALE, 100, nonce="s_cheap", created_at=_T0))
    book.add(*_order("bob", Side.BUY, 3 * SCALE, 100, nonce="b1", created_at=_T0 + 1))
    trades = book.match()
    assert len(trades) == 1
    assert trades[0].price_atoms == 2 * SCALE
    assert trades[0].sell_owner == _addr("carol")


def test_partial_fill_across_multiple_makers():
    book = OrderBook(PAIR)
    book.add(*_order("alice", Side.SELL, 2 * SCALE, 30, nonce="s1"))
    book.add(*_order("carol", Side.SELL, 2 * SCALE, 30, nonce="s2"))
    book.add(*_order("bob", Side.BUY, 2 * SCALE, 50, nonce="b1"))
    trades = book.match()
    assert sum(t.quantity_atoms for t in trades) == 50
    remaining = book.open_orders(Side.SELL)
    assert len(remaining) == 1
    assert remaining[0].remaining_atoms == 10


# ── Wash-trade prevention ───────────────────────────────────────────────────────

def test_owner_cannot_cross_their_own_resting_order():
    book = OrderBook(PAIR)
    book.add(*_order("alice", Side.SELL, 2 * SCALE, 100, nonce="s1"))
    book.add(*_order("alice", Side.BUY, 2 * SCALE, 100, nonce="b1"))  # same owner
    assert book.match() == []
    assert book.open_orders(Side.SELL)[0].remaining_atoms == 100
    assert book.open_orders(Side.BUY)[0].remaining_atoms == 100


def test_wash_trade_skip_falls_through_to_a_real_counterparty():
    book = OrderBook(PAIR)
    book.add(*_order("alice", Side.SELL, 2 * SCALE, 100, nonce="s_self"))  # would wash-trade
    book.add(*_order("carol", Side.SELL, 2 * SCALE, 100, nonce="s_real"))  # genuine counterparty
    book.add(*_order("alice", Side.BUY, 2 * SCALE, 100, nonce="b1"))
    trades = book.match()
    assert len(trades) == 1
    assert trades[0].sell_owner == _addr("carol")
    assert book.open_orders(Side.SELL)[0].order.owner == _addr("alice")  # alice's own sell untouched


# ── Expiry / min-quantity guards ────────────────────────────────────────────────

def test_match_ignores_expired_orders():
    book = OrderBook(PAIR)
    book.add(*_order("alice", Side.SELL, 2 * SCALE, 100, nonce="s1", created_at=_T0, expires_at=_T0 + 10))
    book.add(*_order("bob", Side.BUY, 2 * SCALE, 100, nonce="b1", created_at=_T0, expires_at=_EXP))
    trades = book.match(now=_T0 + 20)  # alice's sell has expired by now
    assert trades == []


def test_min_quantity_blocks_a_too_small_fill():
    book = OrderBook(PAIR)
    book.add(*_order("alice", Side.SELL, 2 * SCALE, 100, nonce="s1", min_quantity_atoms=60))
    book.add(*_order("bob", Side.BUY, 2 * SCALE, 50, nonce="b1"))  # would only fill 50 < 60
    assert book.match() == []


# ── Trust-gated matching ────────────────────────────────────────────────────────

def test_trust_min_without_a_trust_book_blocks_the_match():
    book = OrderBook(PAIR)
    book.add(*_order("alice", Side.SELL, 2 * SCALE, 100, nonce="s1", trust_min=50))
    book.add(*_order("bob", Side.BUY, 2 * SCALE, 100, nonce="b1"))
    assert book.match() == []  # no trust_book supplied, but alice requires trust_min=50


def test_trust_min_satisfied_by_a_scored_trust_book_allows_the_match():
    book = OrderBook(PAIR)
    book.add(*_order("alice", Side.SELL, 2 * SCALE, 100, nonce="s1", trust_min=50))
    book.add(*_order("bob", Side.BUY, 2 * SCALE, 100, nonce="b1"))

    trust_book = TrustBook()
    evidence = TrustAttestation(
        issuer=_addr("carol"), subject=_addr("bob"), kind="settlement_history",
        score_delta=80, issued_at=_T0, expires_at=_EXP, evidence="12 clean settlements",
    )
    trust_book.add(evidence, attest(evidence.as_record(), _KEYS["carol"][0], author_field="issuer"))

    trades = book.match(trust_book=trust_book)
    assert len(trades) == 1  # bob's score (80) >= alice's trust_min (50)


def test_trust_book_score_clamped_and_explainable():
    trust_book = TrustBook()
    good = TrustAttestation(
        issuer=_addr("carol"), subject=_addr("bob"), kind="uptime",
        score_delta=90, issued_at=_T0, expires_at=_EXP, evidence="99.9% uptime", note="reliable relay",
    )
    bad = TrustAttestation(
        issuer=_addr("alice"), subject=_addr("bob"), kind="dispute",
        score_delta=-40, issued_at=_T0, expires_at=_EXP, evidence="one late settlement", note="single dispute",
    )
    trust_book.add(good, attest(good.as_record(), _KEYS["carol"][0], author_field="issuer"))
    trust_book.add(bad, attest(bad.as_record(), _KEYS["alice"][0], author_field="issuer"))
    assert trust_book.score(_addr("bob")) == 50  # 90 - 40, within 0-100
    explanation = trust_book.explain(_addr("bob"))
    assert "50/100" in explanation
    assert "2 signed evidence" in explanation


def test_trust_book_rejects_an_expired_attestation():
    trust_book = TrustBook()
    evidence = TrustAttestation(
        issuer=_addr("carol"), subject=_addr("bob"), kind="uptime",
        score_delta=50, issued_at=_T0, expires_at=_T0 + 10, evidence="uptime check",
    )
    with pytest.raises(ValueError):
        trust_book.add(
            evidence, attest(evidence.as_record(), _KEYS["carol"][0], author_field="issuer"),
            now=_T0 + 20,
        )


# ── Determinism (any peer recomputing the match agrees) ───────────────────────

def test_match_is_deterministic_across_independent_peers():
    def _build():
        b = OrderBook(PAIR)
        b.add(*_order("alice", Side.SELL, 2 * SCALE, 100, nonce="s1"))
        b.add(*_order("bob", Side.BUY, 2 * SCALE, 100, nonce="b1"))
        return b.match()

    trades_a, trades_b = _build(), _build()
    assert trades_a[0].trade_id == trades_b[0].trade_id


def test_trade_log_dict_is_stable_and_complete():
    book = OrderBook(PAIR)
    book.add(*_order("alice", Side.SELL, 2 * SCALE, 100, nonce="s1"))
    book.add(*_order("bob", Side.BUY, 2 * SCALE, 100, nonce="b1"))
    trades = book.match()
    d = trades[0].as_log_dict()
    assert d["buy_owner"] == _addr("bob") and d["sell_owner"] == _addr("alice")
    assert d["quantity_atoms"] == 100 and d["price_atoms"] == 2 * SCALE
    assert "trade_id" in d and "quote_quantity_atoms" in d
