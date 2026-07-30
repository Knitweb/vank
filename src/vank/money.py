"""Integer atom/decimal helpers for multi-asset amounts in vank.dex.

Ported from the archived Knitweb/bt orderbook's ``money.py`` (its DEX code was
shelved, never absorbed into anything live — see the bt-orderbook-vank-dex
backlog note). The arithmetic is bt's; the default scale is not: bt's own
8-decimal ``BT_DECIMALS``/``BT_MAX_MAJOR_UNITS`` were specific to BT's own
asset, which vank has no equivalent of. This instead defaults to 18 decimals,
matching the ``vfloat`` fixed-point scale (``SCALE = 10**18``) this codebase
already uses for prices elsewhere (``feynman.py``, ``vank.dex`` prices), and
drops bt's hardcoded major-unit business cap rather than inventing an
arbitrary one — callers that need a ceiling pass their own ``max_atoms``.
"""

from __future__ import annotations

import re

__all__ = [
    "DEFAULT_DECIMALS",
    "MAX_DECIMALS",
    "validate_decimals",
    "max_atoms_for_decimals",
    "parse_units",
    "format_units",
    "validate_atoms",
    "quote_amount_atoms",
]

DEFAULT_DECIMALS = 18  # matches vfloat's SCALE = 10**18, not bt's BT_DECIMALS = 8
MAX_DECIMALS = 36

_AMOUNT_RE = re.compile(r"^(?P<int>\d+)(?P<frac>[.,]\d+)?$")


def validate_decimals(decimals: int) -> int:
    if isinstance(decimals, bool) or not isinstance(decimals, int):
        raise TypeError("decimals must be an integer")
    if not 0 <= decimals <= MAX_DECIMALS:
        raise ValueError(f"decimals must be between 0 and {MAX_DECIMALS}")
    return decimals


def max_atoms_for_decimals(decimals: int, major_unit_cap: int | None = None) -> int | None:
    """Optional sanity ceiling for an asset's own decimal scale.

    Unlike bt (which always applies its own ``BT_MAX_MAJOR_UNITS``), vank has no
    single asset whose supply bounds every ``Asset``, so this returns ``None``
    (no cap) unless the caller supplies ``major_unit_cap`` explicitly.
    """
    validate_decimals(decimals)
    if major_unit_cap is None:
        return None
    return major_unit_cap * 10**decimals


def parse_units(value: str, decimals: int = DEFAULT_DECIMALS, max_atoms: int | None = None) -> int:
    """Parse a human decimal value into integer atoms.

    Both `1.23` and Dutch-style `1,23` are accepted. Rejects floats: binary
    floating point is not a transaction format (same reasoning as
    ``knitweb.core.canonical`` forbidding floats entirely).
    """
    if not isinstance(value, str):
        raise TypeError("money values must be parsed from strings")
    validate_decimals(decimals)
    text = value.strip().replace("_", "")
    match = _AMOUNT_RE.match(text)
    if not match:
        raise ValueError(f"invalid money value: {value!r}")
    whole = int(match.group("int"))
    frac_text = (match.group("frac") or "")[1:]
    if len(frac_text) > decimals:
        raise ValueError(f"too many decimal places for {decimals}-decimal asset")
    atoms = whole * 10**decimals + int(frac_text.ljust(decimals, "0") or "0")
    if max_atoms is not None and atoms > max_atoms:
        raise ValueError(f"value exceeds max atoms {max_atoms}")
    return atoms


def format_units(atoms: int, decimals: int = DEFAULT_DECIMALS) -> str:
    if isinstance(atoms, bool) or not isinstance(atoms, int):
        raise TypeError("atoms must be an integer")
    validate_decimals(decimals)
    sign = "-" if atoms < 0 else ""
    atoms = abs(atoms)
    scale = 10**decimals
    whole, frac = divmod(atoms, scale)
    return f"{sign}{whole}.{frac:0{decimals}d}"


def validate_atoms(value: int, *, field: str, max_atoms: int | None = None, allow_zero: bool = False) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{field} must be an integer atom value")
    if value < 0 or (value == 0 and not allow_zero):
        raise ValueError(f"{field} must be positive")
    if max_atoms is not None and value > max_atoms:
        raise ValueError(f"{field} exceeds max atoms {max_atoms}")
    return value


def quote_amount_atoms(
    price_atoms: int,
    quantity_atoms: int,
    base_decimals: int = DEFAULT_DECIMALS,
    *,
    max_price_atoms: int | None = None,
    max_quantity_atoms: int | None = None,
    max_quote_atoms: int | None = None,
) -> int:
    """quote atoms = price_atoms * quantity_atoms / 10**base_decimals, rounded up.

    Rounding up on a non-divisible fill means the seller is never underpaid by
    a fractional atom — same rule bt applies.
    """
    validate_atoms(price_atoms, field="price_atoms", max_atoms=max_price_atoms)
    validate_atoms(quantity_atoms, field="quantity_atoms", max_atoms=max_quantity_atoms)
    scale = 10 ** validate_decimals(base_decimals)
    quote_atoms = (price_atoms * quantity_atoms + scale - 1) // scale
    if max_quote_atoms is not None:
        validate_atoms(quote_atoms, field="quote_atoms", max_atoms=max_quote_atoms)
    return quote_atoms
