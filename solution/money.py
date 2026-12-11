"""Integer-cent (「分」) money helpers.

Every Chinese ticket in this kit's target set carries the same rule: **金额一律以「分」
存整数，不得出现浮点** (amounts are stored as integer cents, never as floats).  This module
is the only sanctioned way to touch money:

* parsing: ``parse_cents("1234.56") -> 123456`` with strict grammar and no ``float``;
* arithmetic: ``add``/``sub``/``mul_by_int``/``allocate``/``percent_of`` all in ``int``;
* guards: :func:`assert_no_float` / :func:`require_cents` raise on any float touching
  the money path, so a stray ``0.1 + 0.2`` cannot silently become ``3000.0000000000005``.

Why not ``decimal.Decimal``?  ``Decimal`` is correct for *parsing* (it is used exactly for
that here) and for fractional intermediate math, but the storage contract is ``BIGINT``
cents.  Keeping the domain type ``int`` removes an entire class of bugs where a
``Decimal`` leaks into JSON and gets rendered as a string by one serialiser and a number
by another.  ``Decimal`` is used only inside :func:`parse_cents` and :func:`format_cents`.

Run the module self-check with::

    python -m doctest money.py
"""

from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Final, Iterable, Sequence

__all__ = [
    "Cents",
    "MoneyTypeError",
    "parse_cents",
    "format_cents",
    "require_cents",
    "assert_no_float",
    "add",
    "sub",
    "sum_cents",
    "mul_by_int",
    "percent_of",
    "allocate",
    "diff_cents",
    "ZERO",
    "MAX_CENTS",
]

# ``Cents`` is just ``int``; the alias documents intent in signatures.
Cents = int

#: ``BIGINT`` upper bound used by PostgreSQL ``BIGINT``; anything above is a bug upstream.
MAX_CENTS: Final[int] = 9_223_372_036_854_775_807
ZERO: Final[int] = 0

#: Accepted textual forms: optional sign, digits, optional ``.`` + 1-2 decimals.
#: Thousands separators are rejected on purpose - silently "fixing" ``1,234.56`` hides
#: locale bugs rather than surfacing them.
_PARSE_RE: Final[re.Pattern[str]] = re.compile(r"^[+-]?\d+(?:\.\d{1,2})?$")


class MoneyTypeError(TypeError):
    """Raised when a float, string or other non-integer value reaches the money path."""


def parse_cents(value: str | int | Decimal) -> int:
    """Parse a human-entered amount into integer cents without ever using ``float``.

    Parameters
    ----------
    value:
        ``"1234.56"``, ``"-0.01"``, ``"7"`` (treated as 7 cents, *not* 7 yuan), ``123456``
        or a :class:`decimal.Decimal`.  ``float`` is **rejected** with
        :class:`MoneyTypeError` - callers that genuinely hold a float must decide the
        rounding policy themselves and pass cents.

    Returns
    -------
    int
        Amount in cents, e.g. ``parse_cents("1234.56") == 123456``.

    Raises
    ------
    MoneyTypeError
        If ``value`` is a ``float``/``bool`` or a non-finite ``Decimal``.
    ValueError
        If the string does not match the accepted grammar or exceeds ``BIGINT`` range.

    Examples
    --------
    >>> parse_cents("1234.56")
    123456
    >>> parse_cents("-0.01")
    -1
    >>> parse_cents(Decimal("0.1") + Decimal("0.2"))
    30
    >>> parse_cents(12.34)
    Traceback (most recent call last):
    ...
    money.MoneyTypeError: refuse float in money path: 12.34
    """
    if isinstance(value, bool):  # bool is an int subclass; sneaking one in is always a bug
        raise MoneyTypeError(f"refuse bool in money path: {value!r}")
    if isinstance(value, float):
        raise MoneyTypeError(f"refuse float in money path: {value!r}")
    if isinstance(value, int):
        _check_range(value)
        return value
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise MoneyTypeError(f"refuse non-finite Decimal in money path: {value!r}")
        cents = int((value * 100).to_integral_value(rounding=ROUND_HALF_UP))
        _check_range(cents)
        return cents
    if isinstance(value, str):
        text = value.strip()
        if not text:
            raise ValueError("empty string is not a valid amount")
        if not _PARSE_RE.match(text):
            raise ValueError(
                f"invalid amount {value!r}: expected optional sign, digits and at most two "
                "decimals such as '1234.56'"
            )
        try:
            # An integer literal (no ``.``) is already a cent amount; a literal with
            # decimals is a yuan amount that must be scaled by 100.  This asymmetry is
            # deliberate and documented: the wire format is always ``*_fen`` integers, so
            # ``"7"`` meaning "7 yuan" would silently inflate an amount by 100x.
            scaled = Decimal(text) if "." not in text else Decimal(text) * 100
            cents = int(scaled.to_integral_value(rounding=ROUND_HALF_UP))
        except InvalidOperation as exc:  # pragma: no cover - grammar already guarantees this
            raise ValueError(f"invalid amount {value!r}") from exc
        _check_range(cents)
        return cents
    raise MoneyTypeError(f"unsupported money type {type(value).__name__}: {value!r}")


def format_cents(cents: int) -> str:
    """Render integer cents back as a fixed two-decimal string.

    ``format_cents(123456) == "1234.56"``.  Negative amounts keep the sign on the whole
    part, so ``-1`` renders as ``"-0.01"``.

    Examples
    --------
    >>> format_cents(123456)
    '1234.56'
    >>> format_cents(-1)
    '-0.01'
    """
    require_cents(cents, field="cents")
    sign = "-" if cents < 0 else ""
    whole, frac = divmod(abs(int(cents)), 100)
    return f"{sign}{whole}.{frac:02d}"


def _check_range(cents: int) -> None:
    """Reject amounts that would not fit the ``BIGINT`` cents column."""
    if not -MAX_CENTS <= cents <= MAX_CENTS:
        raise ValueError(f"amount {cents} exceeds BIGINT cents range")


def require_cents(value: object, *, field: str = "amount") -> int:
    """Assert that ``value`` is a plain ``int`` (not ``bool``) and return it.

    Every router and model that receives an amount routes it through here, which is what
    makes the "no float ever touches money" acceptance criterion testable rather than
    aspirational.

    Examples
    --------
    >>> require_cents(1234)
    1234
    >>> require_cents(1.5)
    Traceback (most recent call last):
    ...
    money.MoneyTypeError: field 'amount' must be integer cents (int), got float: 1.5
    """
    if isinstance(value, bool) or not isinstance(value, int):
        raise MoneyTypeError(
            f"field {field!r} must be integer cents (int), got {type(value).__name__}: {value!r}"
        )
    _check_range(value)
    return value


def assert_no_float(*values: object) -> None:
    """Raise :class:`MoneyTypeError` if any argument is (or contains) a ``float``.

    Container support: ``list``/``tuple``/``set``/``dict`` values (and dict keys) are
    scanned recursively, which lets tests assert ``assert_no_float(payload)`` on a whole
    response body.

    Examples
    --------
    >>> assert_no_float(1, "2", {"a": [3, 4]})
    >>> assert_no_float({"amount": 1.0})
    Traceback (most recent call last):
    ...
    money.MoneyTypeError: refuse float in money path: 1.0
    """
    for value in values:
        if isinstance(value, float):
            raise MoneyTypeError(f"refuse float in money path: {value!r}")
        if isinstance(value, bool):
            continue
        if isinstance(value, dict):
            assert_no_float(*value.keys())
            assert_no_float(*value.values())
        elif isinstance(value, (list, tuple, set, frozenset)):
            assert_no_float(*value)


# --------------------------------------------------------------------------------------
# Integer-only arithmetic
# --------------------------------------------------------------------------------------
def add(a: int, b: int) -> int:
    """Add two cent amounts, refusing non-integer input.

    Examples
    --------
    >>> add(10, 20)
    30
    """
    return require_cents(a) + require_cents(b)


def sub(a: int, b: int) -> int:
    """Subtract ``b`` from ``a`` in cents."""
    return require_cents(a) - require_cents(b)


def sum_cents(values: Iterable[int]) -> int:
    """Sum an iterable of cent amounts (``sum()`` would accept floats silently)."""
    total = 0
    for value in values:
        total = add(total, value)
    return total


def mul_by_int(cents: int, multiplier: int) -> int:
    """Multiply a cent amount by an **integer** quantity (e.g. 3 periods of 9999 分)."""
    require_cents(cents)
    if isinstance(multiplier, bool) or not isinstance(multiplier, int):
        raise MoneyTypeError(f"multiplier must be int, got {type(multiplier).__name__}")
    product = cents * multiplier
    _check_range(product)
    return product


def percent_of(cents: int, numerator: int, denominator: int = 100) -> int:
    """Return ``cents * numerator / denominator`` rounded half-up, using integers only.

    Uses Python's exact ``int`` arithmetic plus a half-up tie-break, which is what finance
    reviewers in these tickets expect.  ``Decimal`` is deliberately **not** used so the
    rounding policy is visible in one place.

    Examples
    --------
    >>> percent_of(10000, 10)
    1000
    >>> percent_of(1, 50)          # half cent rounds away from zero
    1
    >>> percent_of(3, 1, 3)        # exactly one cent
    1
    """
    require_cents(cents)
    if denominator == 0:
        raise ZeroDivisionError("denominator must be non-zero")
    for name, val in (("numerator", numerator), ("denominator", denominator)):
        if isinstance(val, bool) or not isinstance(val, int):
            raise MoneyTypeError(f"{name} must be int, got {type(val).__name__}")
    sign = -1 if (cents < 0) ^ (numerator * denominator < 0) else 1
    product = abs(cents) * abs(numerator)
    divisor = abs(denominator)
    quotient, remainder = divmod(product, divisor)
    if remainder * 2 >= divisor:
        quotient += 1
    return sign * quotient


def diff_cents(a: int, b: int) -> int:
    """Return ``a - b`` in cents (convenience alias with validation)."""
    return sub(a, b)


def allocate(total: int, weights: Sequence[int]) -> list[int]:
    """Split ``total`` cents across ``weights`` with **zero lost cents**.

    The largest-remainder method is used so the parts always sum back to ``total`` - a
    property the payment-plan tickets (期次合计校验) depend on: if the parts did not sum to
    the contract amount the API would report ``CRM_PAYMENT_SUM_MISMATCH``.

    Parameters
    ----------
    total:
        Amount in cents to distribute (may be negative).
    weights:
        Non-empty sequence of non-negative integer weights.

    Returns
    -------
    list[int]
        Allocations in the same order as ``weights``, summing to ``total``.

    Examples
    --------
    >>> allocate(100, [1, 1, 1])
    [34, 33, 33]
    >>> sum(allocate(100000, [1, 1, 1, 1]))
    100000
    """
    require_cents(total)
    if not weights:
        raise ValueError("weights must not be empty")
    for w in weights:
        if isinstance(w, bool) or not isinstance(w, int):
            raise MoneyTypeError(f"weight must be int, got {type(w).__name__}")
        if w < 0:
            raise ValueError("weights must be non-negative")
    weight_sum = sum(weights)
    if weight_sum == 0:
        raise ValueError("at least one weight must be positive")

    sign = -1 if total < 0 else 1
    magnitude = abs(total)
    base: list[int] = []
    remainders: list[tuple[int, int]] = []
    for idx, w in enumerate(weights):
        quotient, remainder = divmod(magnitude * w, weight_sum)
        base.append(quotient)
        remainders.append((remainder, idx))
    leftover = magnitude - sum(base)
    # Hand the residual cents to the largest fractional remainders; ties go to the
    # earliest period which keeps 期次号 deterministic.
    for _, idx in sorted(remainders, key=lambda pair: (-pair[0], pair[1]))[:leftover]:
        base[idx] += 1
    return [sign * part for part in base]
