"""Pure aggregate operands, not grain validation, coverage or authority evidence.

A future trusted producer must validate the real grains and population binding.
Aggregate range checks belong to the requested metric: an unused population-wide
sum may exceed that metric's range without invalidating an unrelated request.
"""

from dataclasses import dataclass
from decimal import Decimal

from cardbi.contracts.report_input import SafeCode, _currency, _reject


@dataclass(frozen=True, slots=True, repr=False)
class AdditiveMoneyTotals:
    currency: str
    attempt_amount: Decimal | None = None
    success_amount: Decimal | None = None

    def __post_init__(self) -> None:
        if type(self) is not AdditiveMoneyTotals:
            _reject()
        _currency(self.currency)
        for value in (self.attempt_amount, self.success_amount):
            if value is not None and (type(value) is not Decimal or not value.is_finite()):
                _reject(SafeCode.INVALID_MONEY)


@dataclass(frozen=True, slots=True, repr=False)
class AdditiveTotals:
    """Already eligible sums, with the full observed (pre-eligibility) currencies.

    None means an unprovided/unrequested component, never an observed zero.
    Counts/money are not calculated here. No subset/share or coverage proof is
    represented, and no source metrics can be reconstructed from these values.
    """

    observed_currencies: tuple[str, ...]
    success_count: int | None = None
    failed_count: int | None = None
    money: tuple[AdditiveMoneyTotals, ...] = ()

    def __post_init__(self) -> None:
        if type(self) is not AdditiveTotals:
            _reject()
        if type(self.observed_currencies) is not tuple or type(self.money) is not tuple:
            _reject(SafeCode.MUTABLE_VALUE)
        for currency in self.observed_currencies:
            _currency(currency)
        if self.observed_currencies != tuple(sorted(set(self.observed_currencies))):
            _reject(SafeCode.DUPLICATE_INPUT)
        if (self.success_count is None) != (self.failed_count is None):
            _reject(SafeCode.MISSING_EVIDENCE)
        for value in (self.success_count, self.failed_count):
            if value is not None and (type(value) is not int or value < 0):
                _reject(SafeCode.INVALID_COUNT)
        for item in self.money:
            if type(item) is not AdditiveMoneyTotals:
                _reject()
            item.__post_init__()
        currencies = tuple(item.currency for item in self.money)
        if currencies != tuple(sorted(set(currencies))):
            _reject(SafeCode.DUPLICATE_INPUT)
        if not set(currencies) <= set(self.observed_currencies):
            _reject(SafeCode.INPUT_MISMATCH)
        if not self.observed_currencies and any(
            value is not None and value != 0 for value in (self.success_count, self.failed_count)
        ):
            _reject(SafeCode.INPUT_MISMATCH)
