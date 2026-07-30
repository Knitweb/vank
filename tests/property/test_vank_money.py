"""Property tests for vank.money — integer atom/decimal arithmetic for vank.dex."""

import pytest

from vank.money import (
    DEFAULT_DECIMALS,
    format_units,
    max_atoms_for_decimals,
    parse_units,
    quote_amount_atoms,
    validate_atoms,
    validate_decimals,
)


def test_default_decimals_matches_vfloat_scale():
    assert DEFAULT_DECIMALS == 18


def test_parse_units_round_trips_with_format_units():
    atoms = parse_units("1.5", 18)
    assert atoms == 1_500_000_000_000_000_000
    assert format_units(atoms, 18) == "1.500000000000000000"


def test_parse_units_accepts_dutch_comma():
    assert parse_units("1,5", 18) == parse_units("1.5", 18)


def test_parse_units_rejects_too_many_decimal_places():
    with pytest.raises(ValueError):
        parse_units("1.123", 2)


def test_parse_units_rejects_non_string():
    with pytest.raises(TypeError):
        parse_units(1.5, 18)  # floats are not a transaction format


def test_parse_units_enforces_max_atoms():
    with pytest.raises(ValueError):
        parse_units("100", 0, max_atoms=50)


def test_format_units_rejects_non_int():
    with pytest.raises(TypeError):
        format_units(1.5, 18)


def test_format_units_handles_negative():
    assert format_units(-150, 2) == "-1.50"


def test_validate_atoms_rejects_negative_and_bool():
    with pytest.raises(ValueError):
        validate_atoms(-1, field="x")
    with pytest.raises(TypeError):
        validate_atoms(True, field="x")


def test_validate_atoms_rejects_zero_unless_allowed():
    with pytest.raises(ValueError):
        validate_atoms(0, field="x")
    assert validate_atoms(0, field="x", allow_zero=True) == 0


def test_validate_decimals_bounds():
    with pytest.raises(ValueError):
        validate_decimals(-1)
    with pytest.raises(ValueError):
        validate_decimals(37)
    with pytest.raises(TypeError):
        validate_decimals(1.0)


def test_max_atoms_for_decimals_is_none_without_a_cap():
    """Unlike bt (always BT_MAX_MAJOR_UNITS), vank has no single asset that bounds
    every Asset, so no cap applies unless the caller supplies one."""
    assert max_atoms_for_decimals(18) is None
    assert max_atoms_for_decimals(18, major_unit_cap=1000) == 1000 * 10 ** 18


def test_quote_amount_atoms_rounds_up_on_a_non_divisible_fill():
    # 3 atoms of base at a price of 1 quote-atom per base-atom-scale/2 -> rounds up
    quote = quote_amount_atoms(price_atoms=1, quantity_atoms=3, base_decimals=1)  # scale=10
    assert quote == 1  # ceil(3/10) = 1, never 0 (seller not underpaid)


def test_quote_amount_atoms_exact_division():
    quote = quote_amount_atoms(price_atoms=2 * 10 ** 18, quantity_atoms=100, base_decimals=18)
    assert quote == 200
