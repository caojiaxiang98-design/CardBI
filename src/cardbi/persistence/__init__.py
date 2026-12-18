"""Safe SQLAlchemy Core persistence boundary for CardBI input commits."""

from cardbi.persistence.errors import (
    PersistenceErrorCode,
    RetryDecision,
    SafePersistenceError,
    classify_mysql_error,
    raise_safe_persistence_error,
)
from cardbi.persistence.models import (
    AttemptStatus,
    CommitDisposition,
    InputCommitCommand,
    InputCommitResult,
)
from cardbi.persistence.repository import (
    CommitEvidence,
    CommitStage,
    InjectedCommitFailure,
    MySqlInputCommitRepository,
    PersistenceIntegrityError,
)
from cardbi.persistence.schema import metadata
from cardbi.persistence.service import InputCommitService

__all__ = [
    "AttemptStatus",
    "CommitDisposition",
    "CommitEvidence",
    "CommitStage",
    "InjectedCommitFailure",
    "InputCommitCommand",
    "InputCommitResult",
    "InputCommitService",
    "MySqlInputCommitRepository",
    "PersistenceIntegrityError",
    "PersistenceErrorCode",
    "RetryDecision",
    "SafePersistenceError",
    "classify_mysql_error",
    "metadata",
    "raise_safe_persistence_error",
]
