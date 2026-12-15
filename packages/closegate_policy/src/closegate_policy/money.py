"""Decimal-only Money + Currency types for closegate.

Rules (codified in tests + lint):

1. **No floats.** Construct Decimals only from `str` or `int` — never from `float`.
   `Decimal("0.1") != Decimal(0.1)`. The pytest conftest enables the
   `decimal.FloatOperation` trap so any accidental float coercion raises.

2. **Boundary-only rounding.** Round at presentation, persistence, or external
   handoff — never mid-calculation. Use `Money.quantize(mode)` at the boundary.

3. **Per-currency precision** comes from the currency registry (ISO 4217 + crypto):
   USD=2, JPY=0, KWD=3, BTC=8, ETH=18. Use `Money.quantize_to_currency(mode)` to
   round to the currency's natural precision.

4. **Default rounding mode** is `ROUND_HALF_EVEN` (banker's, GAAP-aligned,
   unbiased over large N). For IRS-facing reports use `ROUND_HALF_UP`.

5. **Wire format** is JSON string — never JSON number. Pydantic serializes
   `Decimal` as string by default; keep it that way.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import (
    ROUND_HALF_DOWN,
    ROUND_HALF_EVEN,
    ROUND_HALF_UP,
    Decimal,
    InvalidOperation,
    localcontext,
)
from typing import Literal

from closegate_policy.currencies import CurrencySpec, lookup, register_currency

__all__ = [
    "Money",
    "CurrencySpec",
    "RoundingMode",
    "ROUND_HALF_EVEN",
    "ROUND_HALF_UP",
    "ROUND_HALF_DOWN",
    "to_decimal",
    "lookup",
    "register_currency",
]


RoundingMode = Literal["half_even", "half_up", "half_down"]
_MODE_MAP = {
    "half_even": ROUND_HALF_EVEN,
    "half_up": ROUND_HALF_UP,
    "half_down": ROUND_HALF_DOWN,
}


def to_decimal(value: str | int | Decimal) -> Decimal:
    """Safely construct a Decimal from str/int/Decimal — never float.

    Raises TypeError on float input (catches the most common bug).
    """
    if isinstance(value, float):
        raise TypeError(
            f"Refusing to construct Decimal from float ({value!r}). "
            f"Pass a string like '0.1' instead — float is already inexact."
        )
    if isinstance(value, Decimal):
        return value
    try:
        return Decimal(value)
    except (InvalidOperation, TypeError) as exc:
        raise ValueError(f"Cannot convert {value!r} to Decimal: {exc}") from exc


@dataclass(frozen=True)
class Money:
    """A precise monetary amount with explicit currency.

    Construct from string (preferred) or int. Never from float.

        Money("21196.16", "USD")
        Money.from_minor(2119616, "USD")     # 21196.16 USD as cents
        Money(Decimal("123.456789"), "ETH")

    Arithmetic preserves full Decimal precision; round only at boundaries
    using `quantize` or `quantize_to_currency`.
    """

    amount: Decimal
    currency: str

    def __post_init__(self) -> None:
        if not isinstance(self.amount, Decimal):
            object.__setattr__(self, "amount", to_decimal(self.amount))
        # Validate currency is known. Lookup raises if not.
        lookup(self.currency)
        # Normalize currency code to upper.
        if self.currency != self.currency.upper():
            object.__setattr__(self, "currency", self.currency.upper())

    # --- Construction helpers -----------------------------------------------

    @classmethod
    def from_minor(cls, minor: int, currency: str) -> Money:
        """Construct from minor-unit integer (e.g. cents for USD)."""
        if not isinstance(minor, int):
            raise TypeError(f"Money.from_minor requires int, got {type(minor).__name__}")
        spec = lookup(currency)
        scale = Decimal(10) ** spec.exponent
        return cls(Decimal(minor) / scale, currency)

    @classmethod
    def zero(cls, currency: str) -> Money:
        return cls(Decimal(0), currency)

    # --- Arithmetic ----------------------------------------------------------

    def _check_same_currency(self, other: Money, op: str) -> None:
        if self.currency != other.currency:
            raise ValueError(
                f"Cannot {op} {self.currency} with {other.currency}; convert first via FX."
            )

    def __add__(self, other: Money) -> Money:
        self._check_same_currency(other, "add")
        return Money(self.amount + other.amount, self.currency)

    def __sub__(self, other: Money) -> Money:
        self._check_same_currency(other, "subtract")
        return Money(self.amount - other.amount, self.currency)

    def __neg__(self) -> Money:
        return Money(-self.amount, self.currency)

    def __abs__(self) -> Money:
        return Money(abs(self.amount), self.currency)

    def __mul__(self, scalar: Decimal | int | str) -> Money:
        scalar = to_decimal(scalar)
        return Money(self.amount * scalar, self.currency)

    def __truediv__(self, scalar: Decimal | int | str) -> Money:
        scalar = to_decimal(scalar)
        if scalar == 0:
            raise ZeroDivisionError("Cannot divide Money by zero")
        return Money(self.amount / scalar, self.currency)

    # --- Comparison (same-currency only) -------------------------------------

    def __lt__(self, other: Money) -> bool:
        self._check_same_currency(other, "compare")
        return self.amount < other.amount

    def __le__(self, other: Money) -> bool:
        self._check_same_currency(other, "compare")
        return self.amount <= other.amount

    def __gt__(self, other: Money) -> bool:
        self._check_same_currency(other, "compare")
        return self.amount > other.amount

    def __ge__(self, other: Money) -> bool:
        self._check_same_currency(other, "compare")
        return self.amount >= other.amount

    # --- Predicates ----------------------------------------------------------

    def is_zero(self) -> bool:
        return self.amount == 0

    def is_negative(self) -> bool:
        return self.amount < 0

    def is_positive(self) -> bool:
        return self.amount > 0

    # --- Rounding (boundary-only) -------------------------------------------

    def quantize(self, places: int, *, mode: RoundingMode = "half_even") -> Money:
        """Round to a specific number of decimal places using the named mode.

        Use this only at boundaries (presentation, persistence, external
        handoff). Internal arithmetic stays at full precision.
        """
        if mode not in _MODE_MAP:
            raise ValueError(f"Unknown rounding mode {mode!r}; must be one of {sorted(_MODE_MAP)}")
        if places < 0:
            raise ValueError(f"places must be >= 0, got {places}")
        exp = Decimal(10) ** -places
        with localcontext() as ctx:
            ctx.prec = 50  # safety: well above any real-world need
            quantized = self.amount.quantize(exp, rounding=_MODE_MAP[mode])
        return Money(quantized, self.currency)

    def quantize_to_currency(self, *, mode: RoundingMode = "half_even") -> Money:
        """Round to the currency's natural precision (USD=2, JPY=0, BTC=8, ETH=18)."""
        spec = lookup(self.currency)
        return self.quantize(spec.exponent, mode=mode)

    # --- Serialization ------------------------------------------------------

    def to_minor(self) -> int:
        """Return the value in minor units as int (e.g. cents for USD).

        Raises if the amount has more precision than the currency
        supports; call quantize_to_currency() first to round explicitly.
        """
        spec = lookup(self.currency)
        scaled = self.amount * (Decimal(10) ** spec.exponent)
        if scaled != scaled.to_integral_value():
            raise ValueError(
                f"{self.amount} {self.currency} has more precision than "
                f"{self.currency} supports; call quantize_to_currency() first"
            )
        return int(scaled)

    def to_dict(self) -> dict[str, str]:
        """JSON-safe representation: {'amount': '21196.16', 'currency': 'USD'}.

        Amount is always a string to round-trip safely (JSON numbers are floats).
        """
        return {"amount": str(self.amount), "currency": self.currency}

    @classmethod
    def from_dict(cls, data: dict) -> Money:
        return cls(to_decimal(data["amount"]), data["currency"])

    def __str__(self) -> str:
        return f"{self.amount} {self.currency}"

    def __repr__(self) -> str:
        return f"Money({self.amount!r}, {self.currency!r})"

    def __hash__(self) -> int:
        return hash((self.amount, self.currency))

    def format_for_locale(self, locale: str = "en_US") -> str:
        """Render this Money as a localized currency string (M5b).

        Wraps :func:`babel.numbers.format_currency`. Goes through Decimal
        end-to-end so per-currency precision (USD=2, JPY=0, INR with
        Indian-numeric grouping) is honored without float coercion.

        Locale identifiers follow CLDR (``en_US``, ``en_GB``, ``de_DE``,
        ``fr_FR``, ``ja_JP``, ``en_IN``, ``hi_IN``, ...). Adopters use
        this at the presentation boundary; the wire format stays a
        Decimal string.
        """
        from babel.numbers import format_currency

        # babel accepts Decimal directly.
        return format_currency(self.amount, self.currency, locale=locale)
