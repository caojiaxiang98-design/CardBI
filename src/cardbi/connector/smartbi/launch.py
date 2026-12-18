"""Identity recorded while a source child is contained and cannot execute."""

from collections.abc import Callable
from dataclasses import dataclass
import re


@dataclass(frozen=True, slots=True)
class LaunchIdentity:
    token: str
    process_id: int

    def __post_init__(self) -> None:
        if type(self.token) is not str or re.fullmatch(r"[0-9a-f]{32}", self.token) is None:
            raise ValueError("canonical launch identity required")
        if type(self.process_id) is not int or not 0 < self.process_id < 2**32:
            raise ValueError("positive process identity required")


LaunchRecorder = Callable[[LaunchIdentity], None]


class LaunchUnresolvedError(RuntimeError):
    def __init__(self) -> None:
        super().__init__("smartbi.launch_unresolved")
