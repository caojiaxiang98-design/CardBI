"""Closed complete-partition arithmetic data, never subset or source authority.

A trusted future producer must establish actual category presence, exact grain
membership/structural validity and population binding. Count reconciliation
cannot prove those facts, in particular presence of an omitted zero-count key.
"""

from dataclasses import dataclass
from enum import StrEnum

from cardbi.contracts.report_input import SafeCode, _count, _reject, _text


class PartitionKind(StrEnum):
    CARD_TYPE = "card_type"


@dataclass(frozen=True, slots=True, repr=False)
class PartitionCount:
    key: tuple[str, ...]
    success_count: int
    failed_count: int

    def __post_init__(self) -> None:
        if type(self) is not PartitionCount:
            _reject()
        if type(self.key) is not tuple:
            _reject(SafeCode.MUTABLE_VALUE)
        if len(self.key) != 1:
            _reject()
        _text(self.key[0], 128)
        try:
            self.key[0].encode("utf-8", errors="strict")
        except UnicodeError:
            _reject(SafeCode.INVALID_ID)
        _count(self.success_count)
        _count(self.failed_count)
        _count(self.success_count + self.failed_count)


@dataclass(frozen=True, slots=True, repr=False)
class AdditiveCountPartition:
    """All eligible CARD_TYPE parts, with component-wise reconciled base counts.

    None of these fields attests that a supplied key or count occurred in data.
    There is deliberately no arbitrary selected/base API or authorization flag.
    """

    kind: PartitionKind
    base_success_count: int
    base_failed_count: int
    parts: tuple[PartitionCount, ...]

    def __post_init__(self) -> None:
        if type(self) is not AdditiveCountPartition or type(self.kind) is not PartitionKind:
            _reject()
        if self.kind is not PartitionKind.CARD_TYPE:
            _reject()
        _count(self.base_success_count)
        _count(self.base_failed_count)
        _count(self.base_success_count + self.base_failed_count)
        if type(self.parts) is not tuple:
            _reject(SafeCode.MUTABLE_VALUE)
        for part in self.parts:
            if type(part) is not PartitionCount:
                _reject()
            part.__post_init__()
        keys = tuple(part.key[0].encode("utf-8") for part in self.parts)
        if len(set(keys)) != len(keys):
            _reject(SafeCode.DUPLICATE_INPUT)
        if keys != tuple(sorted(keys)):
            _reject()
        if (
            sum(part.success_count for part in self.parts) != self.base_success_count
            or sum(part.failed_count for part in self.parts) != self.base_failed_count
        ):
            _reject(SafeCode.RECONCILIATION_FAILED)
