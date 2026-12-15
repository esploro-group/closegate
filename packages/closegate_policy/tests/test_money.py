"""Money type — Decimal-only arithmetic, boundary rounding, currency-aware precision."""

from __future__ import annotations

from decimal import Decimal

import pytest
from closegate_policy.money import Money, register_currency, to_decimal

# --- to_decimal ----------------------------------------------------------------


def test_to_decimal_accepts_string():
    assert to_decimal("0.1") == Decimal("0.1")


def test_to_decimal_accepts_int():
    assert to_decimal(42) == Decimal(42)


def test_to_decimal_passthrough_decimal():
    d = Decimal("1.234")
    assert to_decimal(d) is d


def test_to_decimal_rejects_float():
    with pytest.raises(TypeError, match="float"):
        to_decimal(0.1)  # type: ignore[arg-type]


# --- Construction --------------------------------------------------------------


def test_money_from_string():
    m = Money("21196.16", "USD")
    assert m.amount == Decimal("21196.16")
    assert m.currency == "USD"


def test_money_from_int():
    m = Money(100, "USD")
    assert m.amount == Decimal(100)


def test_money_from_decimal():
    m = Money(Decimal("0.1"), "USD")
    assert m.amount == Decimal("0.1")


def test_money_normalizes_currency_to_upper():
    m = Money("1.00", "usd")
    assert m.currency == "USD"


def test_money_rejects_unknown_currency():
    with pytest.raises(KeyError, match="Unknown currency"):
        Money("1.00", "XYZ")


def test_money_from_minor():
    m = Money.from_minor(2119616, "USD")
    assert m.amount == Decimal("21196.16")


def test_money_from_minor_rejects_float():
    with pytest.raises(TypeError):
        Money.from_minor(2119616.0, "USD")  # type: ignore[arg-type]


def test_money_zero():
    assert Money.zero("USD").is_zero()


# --- Float poisoning protection ------------------------------------------------


def test_money_construction_does_not_use_float_internally():
    """Catching the most common bug: someone passes Decimal(0.1) thinking
    it's safe. With FloatOperation trap enabled, this should raise."""
    # Even constructing Decimal(0.1) explicitly raises with FloatOperation trap.
    import decimal

    with pytest.raises(decimal.FloatOperation):
        Decimal(0.1)


# --- Arithmetic preserves precision -------------------------------------------


def test_addition_preserves_precision():
    m = Money("0.1", "USD") + Money("0.2", "USD")
    # The classic float bug returns 0.30000000000000004; Decimal returns 0.3.
    assert m.amount == Decimal("0.3")


def test_addition_same_currency_required():
    with pytest.raises(ValueError, match="USD with EUR"):
        Money("1.00", "USD") + Money("1.00", "EUR")


def test_subtraction():
    assert (Money("10.00", "USD") - Money("3.00", "USD")).amount == Decimal("7.00")


def test_negation_and_abs():
    assert (-Money("5.00", "USD")).amount == Decimal("-5.00")
    assert abs(Money("-5.00", "USD")).amount == Decimal("5.00")


def test_multiplication_by_scalar():
    assert (Money("10.00", "USD") * 3).amount == Decimal("30.00")
    assert (Money("10.00", "USD") * "0.1").amount == Decimal("1.000")


def test_division_by_scalar():
    assert (Money("10.00", "USD") / 4).amount == Decimal("2.5")


def test_division_by_zero_raises():
    with pytest.raises(ZeroDivisionError):
        Money("10.00", "USD") / 0


# --- Comparison ----------------------------------------------------------------


def test_comparison_same_currency():
    assert Money("1.00", "USD") < Money("2.00", "USD")
    assert Money("2.00", "USD") > Money("1.00", "USD")
    assert Money("1.00", "USD") == Money("1.00", "USD")


def test_comparison_cross_currency_raises():
    with pytest.raises(ValueError):
        _ = Money("1.00", "USD") < Money("1.00", "EUR")


# --- Quantize (boundary rounding) ---------------------------------------------


def test_quantize_half_even_default():
    # Banker's rounding: 2.5 -> 2 (round to even), 3.5 -> 4.
    assert Money("2.5", "USD").quantize(0).amount == Decimal("2")
    assert Money("3.5", "USD").quantize(0).amount == Decimal("4")


def test_quantize_half_up_for_irs_reports():
    # IRS convention: 2.5 -> 3, 3.5 -> 4.
    assert Money("2.5", "USD").quantize(0, mode="half_up").amount == Decimal("3")
    assert Money("3.5", "USD").quantize(0, mode="half_up").amount == Decimal("4")


def test_quantize_to_currency_uses_iso_4217():
    # USD = 2 dp.
    assert Money("1.234567", "USD").quantize_to_currency().amount == Decimal("1.23")
    # JPY = 0 dp.
    assert Money("1234.567", "JPY").quantize_to_currency().amount == Decimal("1235")
    # KWD = 3 dp.
    assert Money("1.234567", "KWD").quantize_to_currency().amount == Decimal("1.235")


@pytest.mark.parametrize(
    ("code", "expected_exponent"),
    [
        # Three-decimal currencies (ISO 4217 List One, 2026-09-17)
        ("OMR", 3),
        ("TND", 3),
        ("LYD", 3),
        ("IQD", 3),
        # Zero-decimal currencies
        ("CLP", 0),
        ("ISK", 0),
        ("VND", 0),
        ("PYG", 0),
        ("UGX", 0),
        ("XAF", 0),
        ("XOF", 0),
        # Four-decimal funds codes
        ("CLF", 4),
        ("UYW", 4),
        # Two-decimal currencies
        ("NZD", 2),
        ("SEK", 2),
        ("NOK", 2),
        ("DKK", 2),
        ("ZAR", 2),
        ("PLN", 2),
        ("CZK", 2),
        ("ILS", 2),
        ("AED", 2),
        ("SAR", 2),
    ],
)
def test_added_iso_4217_currency_exponents(code: str, expected_exponent: int):
    from closegate_policy.currencies import lookup

    spec = lookup(code)
    assert spec.exponent == expected_exponent
    assert spec.kind == "fiat"


def test_quantize_to_currency_added_exponent_groups():
    # Three decimals (OMR): banker's rounding (half-even)
    assert Money("1.23456", "OMR").quantize_to_currency().amount == Decimal("1.235")
    # Zero decimals (CLP): 1234.5 -> 1234 (half-even)
    assert Money("1234.5", "CLP").quantize_to_currency().amount == Decimal("1234")
    # Four decimals (CLF): 1.23455 -> 1.2346 (half-even)
    assert Money("1.23455", "CLF").quantize_to_currency().amount == Decimal("1.2346")
    # Two decimals (NZD): 1.235 -> 1.24 (half-even)
    assert Money("1.235", "NZD").quantize_to_currency().amount == Decimal("1.24")


def test_quantize_to_currency_crypto_high_precision():
    # ETH = 18 dp; full-precision string round-trips intact.
    eth = Money("0.123456789012345678", "ETH").quantize_to_currency()
    assert eth.amount == Decimal("0.123456789012345678")


def test_quantize_invalid_mode_raises():
    with pytest.raises(ValueError, match="Unknown rounding mode"):
        Money("1.00", "USD").quantize(2, mode="up")  # type: ignore[arg-type]


# --- Serialization -------------------------------------------------------------


def test_to_minor_round_trips():
    m = Money("21196.16", "USD")
    assert m.to_minor() == 2119616
    assert Money.from_minor(2119616, "USD") == m


@pytest.mark.parametrize(
    ("amount", "currency", "expected"),
    [
        ("21196.16", "USD", 2119616),
        ("1.000", "USD", 100),
        ("1.234", "KWD", 1234),
        ("5", "JPY", 5),
    ],
)
def test_to_minor_exact_values(amount, currency, expected):
    money = Money(amount, currency)
    assert money.to_minor() == expected
    assert Money.from_minor(expected, currency) == money


@pytest.mark.parametrize(
    ("amount", "currency"),
    [("1.005", "USD"), ("10.5", "JPY")],
)
def test_to_minor_raises_on_sub_minor_unit_precision(amount, currency):
    with pytest.raises(ValueError, match="quantize_to_currency"):
        Money(amount, currency).to_minor()


def test_to_minor_after_quantize_to_currency():
    assert Money("1.005", "USD").quantize_to_currency().to_minor() == 100


def test_to_dict_uses_string_for_amount():
    m = Money("123.456789", "USDC")
    d = m.to_dict()
    assert d == {"amount": "123.456789", "currency": "USDC"}
    assert isinstance(d["amount"], str)


def test_from_dict_round_trips():
    m = Money("21196.16", "USD")
    assert Money.from_dict(m.to_dict()) == m


# --- Currency registration -----------------------------------------------------


def test_register_custom_currency():
    spec = register_currency("XYZ", 4, kind="fiat", name="Test Currency")
    assert spec.exponent == 4
    # Now Money accepts it.
    m = Money("1.2345", "XYZ")
    assert m.quantize_to_currency().amount == Decimal("1.2345")


def test_register_currency_idempotent():
    register_currency("ABC", 2, name="A")
    # Re-registering with same fields is fine.
    register_currency("ABC", 2, name="A")
    # Different exponent raises.
    with pytest.raises(ValueError, match="already registered"):
        register_currency("ABC", 4, name="A")
