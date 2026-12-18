"""Server-authenticated actor and data-scope contracts."""

from dataclasses import dataclass
from enum import StrEnum

from cardbi.contracts.report_input import SafeCode, SnapshotContractError, _text, _tuple_of
from cardbi.contracts.report_models import AuthorizedReadScope, ReportViewModel


class ApplicationRole(StrEnum):
    LEADERSHIP_VIEWER = "leadership_viewer"
    ANALYST = "analyst"
    ADMINISTRATOR = "administrator"


@dataclass(frozen=True, slots=True, repr=False)
class Principal:
    actor_ref: str
    role: ApplicationRole
    institution_ids: tuple[str, ...]

    def __post_init__(self) -> None:
        _text(self.actor_ref, 128)
        if not isinstance(self.role, ApplicationRole):
            raise SnapshotContractError(SafeCode.UNAUTHORIZED)
        _tuple_of(self.institution_ids, str, nonempty=True)
        for value in self.institution_ids:
            _text(value, 128)
        object.__setattr__(self, "institution_ids", tuple(sorted(set(self.institution_ids))))

    def detail_scope(self) -> AuthorizedReadScope:
        return AuthorizedReadScope(
            self.institution_ids,
            self.role in (ApplicationRole.ANALYST, ApplicationRole.ADMINISTRATOR),
            self.actor_ref,
        )


def authorize_model(principal: Principal, model: ReportViewModel) -> None:
    principal.__post_init__()
    model.__post_init__()
    requested = set(model.request.filters.institution_ids)
    if not requested or not requested <= set(principal.institution_ids):
        raise SnapshotContractError(SafeCode.UNAUTHORIZED)


__all__ = ["ApplicationRole", "Principal", "authorize_model"]
