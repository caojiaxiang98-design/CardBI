"""Held-file local validation preparation, with no durable commit or source access.

The trusted wrapper borrows source artifacts through the injected reader. The
held helper checks bytes and whole-unit quality. Both return candidates only;
neither mints commit evidence or performs source collection.
"""

from collections.abc import Callable
from contextlib import AbstractContextManager
import hashlib
import json
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from typing import Never, Protocol

from cardbi.connector.smartbi.encoding import (
    CanonicalCsvEvidence,
    CsvConversionError,
    CsvConversionLimits,
    canonicalize_smartbi_csv,
)
from cardbi.connector.smartbi.output import ReservedOutput
from cardbi.contracts import BatchIdentity
from cardbi.ingestion.card_order2.deduplication import classify_rows
from cardbi.ingestion.card_order2.parsing import parse_card_order2_row
from cardbi.ingestion.card_order2.schema import (
    CARD_ORDER2_COLUMNS,
    CARD_ORDER2_COLUMN_INDEX,
    CARD_ORDER2_DEDUP_VERSION,
    CARD_ORDER2_PARSER_VERSION,
)
from cardbi.ingestion.card_order2.validation import (
    CardOrder2BatchRejected,
    read_card_order2_csv,
    validate_raw_batch_hard_gates,
)
from cardbi.local_validation.contracts import (
    LocalAttempt,
    LocalAttemptState,
    LocalErrorCode,
    LocalPolicy,
    LocalSourceEvidence,
)
from cardbi.local_validation.local_source_artifacts import LocalSourceError
from cardbi.local_validation.validation_contracts import (
    LocalValidationCandidate as LocalValidationCandidate,
)
from cardbi.persistence.mapping import map_card_order2_analytical_row


class LocalValidationError(ValueError):
    """Closed, source-free error surface; underlying exceptions are suppressed."""

    def __init__(self, code: LocalErrorCode) -> None:
        self.code = code
        super().__init__(code.value)

    def __repr__(self) -> str:
        return f"LocalValidationError(code={self.code.value!r})"


def _reject(code: LocalErrorCode) -> Never:
    raise LocalValidationError(code) from None


def _validate_source_state(evidence: LocalSourceEvidence) -> None:
    # Failure states dominate complete files, a late response, and exit code 0.
    if evidence.timed_out or evidence.state is LocalAttemptState.TIMED_OUT:
        _reject(LocalErrorCode.TIMEOUT)
    if evidence.cancel_requested or evidence.state is LocalAttemptState.CANCELLED:
        _reject(LocalErrorCode.CANCELLED)
    cleanup = evidence.cleanup
    if (
        cleanup.attempt_id != evidence.attempt_id
        or cleanup.active_process_count != 0
        or not cleanup.containment_verified
        or cleanup.checked_at_utc < evidence.finished_at_utc
    ):
        _reject(LocalErrorCode.CLEANUP_UNKNOWN)
    # Remote-effect uncertainty is retained on the evidence. It is not proof of
    # failed local containment or of remote cancellation; retry authority is
    # separate. Timeout/cancel/failure still rejects the unit unconditionally.
    if evidence.safe_error is not None:
        _reject(evidence.safe_error)
    if (
        evidence.state is not LocalAttemptState.EXTRACTED
        or evidence.exit_code != 0
        or evidence.finished_at_utc < evidence.started_at_utc
    ):
        _reject(LocalErrorCode.SOURCE_FAILED)


def _validate_evidence(evidence: LocalSourceEvidence, held: CanonicalCsvEvidence) -> int:
    _validate_source_state(evidence)
    if (
        evidence.reuse_key.parser_version != CARD_ORDER2_PARSER_VERSION
        or evidence.reuse_key.dedup_version != CARD_ORDER2_DEDUP_VERSION
        or held.columns != CARD_ORDER2_COLUMNS
    ):
        _reject(LocalErrorCode.SCHEMA_DRIFT)
    if (
        evidence.response_sha256 is None
        or evidence.authoritative_count is None
        or evidence.raw_sha256 is None
        or evidence.raw_size_bytes is None
        or evidence.raw_sha256 != held.source_sha256
        or evidence.raw_size_bytes != held.source_file_size
        or evidence.authoritative_count != held.parsed_rows
    ):
        _reject(LocalErrorCode.SOURCE_INCOMPLETE)
    if max(held.source_file_size, held.canonical_file_size) > LocalPolicy().max_source_bytes:
        _reject(LocalErrorCode.LIMIT_EXCEEDED)
    return evidence.authoritative_count


def _digest(domain: str, value: object) -> str:
    payload = json.dumps(
        [domain, value], ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


class _HeldSourceArtifact(Protocol):
    """Only the frozen public Task4 handoff used by validation."""

    @property
    def reserved_output(self) -> ReservedOutput: ...

    @property
    def response_bytes(self) -> bytes: ...

    def assert_identity(self) -> None: ...


class _SourceArtifactReader(Protocol):
    def hold(
        self, attempt: LocalAttempt, evidence: LocalSourceEvidence
    ) -> AbstractContextManager[_HeldSourceArtifact]: ...


class LocalSourceValidator:
    """Server-assembled offline validation, with trusted attempt/artifact authority.

    The reader owns artifact authentication, retention decisions and borrowed
    handles. Native success/count/expiry semantics are established by Task4;
    neither a caller DTO nor this wrapper substitutes for that authority.
    Dependencies and the already-provisioned private root are never browser inputs.
    """

    def __init__(
        self,
        *,
        trusted_attempt_loader: Callable[[str], LocalAttempt],
        artifact_store: _SourceArtifactReader,
        private_work_root: Path,
    ) -> None:
        self._load_attempt = trusted_attempt_loader
        self._artifacts = artifact_store
        self._private_work_root = private_work_root

    def validate_local_source(self, evidence: LocalSourceEvidence) -> LocalValidationCandidate:
        """Authenticate, borrow, convert and validate; return no durable input claim."""
        try:
            if not isinstance(evidence, LocalSourceEvidence):
                _reject(LocalErrorCode.SOURCE_INCOMPLETE)
            evidence.__post_init__()
            _validate_source_state(evidence)
            expected_rows = evidence.authoritative_count
            if expected_rows is None:
                _reject(LocalErrorCode.SOURCE_INCOMPLETE)
            attempt = self._load_attempt(evidence.attempt_id)
            if (
                not isinstance(attempt, LocalAttempt)
                or attempt.attempt_id != evidence.attempt_id
                or attempt.reuse_key != evidence.reuse_key
            ):
                _reject(LocalErrorCode.PLAN_STALE)
            attempt.__post_init__()
            max_bytes = LocalPolicy().max_source_bytes
            limits = CsvConversionLimits(max_source_bytes=max_bytes, max_canonical_bytes=max_bytes)
            with self._artifacts.hold(attempt, evidence) as held:
                held.assert_identity()
                if hashlib.sha256(held.response_bytes).hexdigest() != evidence.response_sha256:
                    _reject(LocalErrorCode.SOURCE_INCOMPLETE)
                borrowed = held.reserved_output
                with TemporaryDirectory(
                    prefix="local-source-validation-", dir=self._private_work_root
                ) as directory:
                    with canonicalize_smartbi_csv(
                        borrowed.path,
                        CARD_ORDER2_COLUMNS,
                        expected_rows,
                        limits=limits,
                        private_candidate_root=Path(directory),
                        reserved_output=borrowed,
                    ) as canonical:
                        held.assert_identity()
                        candidate = validate_held_local_source(
                            evidence,
                            canonical.with_effect_gate(held.assert_identity),
                            private_work_root=self._private_work_root,
                        )
                        held.assert_identity()
            # Both contexts (including the reader's final identity check) exit
            # before a candidate escapes. The borrowed output is never closed here.
            return candidate
        except LocalValidationError:
            raise
        except LocalSourceError as failure:
            _reject(failure.code)
        except Exception:
            _reject(LocalErrorCode.SOURCE_INCOMPLETE)


def validate_held_local_source(
    evidence: LocalSourceEvidence,
    held_csv: CanonicalCsvEvidence,
    *,
    private_work_root: Path,
    before_write: Callable[[int], None] | None = None,
) -> LocalValidationCandidate:
    """Validate explicit held original/canonical CSVs, returning only candidates.

    private_work_root is a trusted server-owned scratch directory, not a source
    filename or browser input. Only guarded snapshot-copy APIs are used. Copies
    and a second protected conversion establish original/canonical equality
    without accessing the converter's private handles. No path is remembered.
    Native returned/total count and response authenticity remain Task4's gate;
    LocalSourceEvidence alone cannot attest those facts or durable storage.
    """
    expected_rows = _validate_evidence(evidence, held_csv)
    launch = evidence.reuse_key.launch_key
    batch = BatchIdentity(launch.source, launch.institution_id, launch.business_date)
    max_bytes = LocalPolicy().max_source_bytes
    limits = CsvConversionLimits(max_source_bytes=max_bytes, max_canonical_bytes=max_bytes)
    try:
        # Run privacy/coverage checks on the held object before creating copies.
        held_csv.validate_source_unit(batch)
        with TemporaryDirectory(prefix="local-validation-", dir=private_work_root) as directory:
            work = Path(directory)
            original = work / "original.csv"
            canonical = work / "canonical.csv"
            held_csv.copy_source_snapshot_to(original, before_write=before_write)
            held_csv.copy_canonical_to(canonical, before_write=before_write)
            # Recompute metadata from the actual held original, not DTO claims.
            with canonicalize_smartbi_csv(
                original,
                CARD_ORDER2_COLUMNS,
                expected_rows,
                limits=limits,
                private_candidate_root=work / "verification",
                before_write=before_write,
            ) as verified:
                if (
                    verified.source_sha256 != held_csv.source_sha256
                    or verified.source_file_size != held_csv.source_file_size
                    or verified.canonical_sha256 != held_csv.canonical_sha256
                    or verified.canonical_file_size != held_csv.canonical_file_size
                    or verified.parsed_rows != held_csv.parsed_rows
                    or verified.source_encoding != held_csv.source_encoding
                ):
                    _reject(LocalErrorCode.SOURCE_INCOMPLETE)
            _, values = read_card_order2_csv(canonical)
            if len(values) != expected_rows:
                _reject(LocalErrorCode.SOURCE_INCOMPLETE)
            validate_raw_batch_hard_gates(batch, values)
            for value in values:
                # The shared parser preserves opaque keys; whitespace-only is missing.
                trace = value[CARD_ORDER2_COLUMN_INDEX["系统流水号"]]
                pan = value[CARD_ORDER2_COLUMN_INDEX["卡号"]]
                bin6 = value[CARD_ORDER2_COLUMN_INDEX["卡号前六位"]]
                if (
                    not trace.strip()
                    or (pan and re.fullmatch(r"[0-9]{0,6}\*+[0-9]{0,4}", pan) is None)
                    or (pan and not any(char.isdigit() for char in pan))
                    or (bin6 and re.fullmatch(r"[0-9]{6}", bin6) is None)
                ):
                    _reject(LocalErrorCode.QUALITY_FAILED)
            classified = classify_rows(
                batch, tuple(parse_card_order2_row(n, row) for n, row in enumerate(values, 2))
            )
            if not classified.is_committable:
                _reject(LocalErrorCode.QUALITY_FAILED)
            rows = tuple(
                map_card_order2_analytical_row(
                    row,
                    CARD_ORDER2_COLUMN_INDEX,
                    source_resource_id=launch.source,
                    run_id=evidence.attempt_id,
                    raw_sha256=held_csv.source_sha256,
                )
                for row in classified.accepted_records
            )
    except LocalValidationError:
        raise
    except CsvConversionError:
        _reject(LocalErrorCode.SOURCE_INCOMPLETE)
    except CardOrder2BatchRejected, ValueError:
        _reject(LocalErrorCode.QUALITY_FAILED)
    except OSError:
        _reject(LocalErrorCode.SOURCE_INCOMPLETE)
    return LocalValidationCandidate(
        evidence=evidence,
        rows=rows,
        source_encoding=held_csv.source_encoding,
        canonical_sha256=held_csv.canonical_sha256,
        canonical_size_bytes=held_csv.canonical_file_size,
        raw_count=len(values),
        parsed_count=len(values),
        accepted_count=classified.accepted_count,
        duplicate_count=classified.duplicate_count,
        accepted_content_sha256=_digest(
            "cardbi.local-accepted-content.v1", sorted(row.canonical_digest for row in rows)
        ),
        member_sha256=_digest(
            "cardbi.local-candidate-members.v1",
            sorted(
                (
                    row.candidate_key_digest,
                    row.row_version_id,
                    row.canonical_digest,
                    row.raw_sha256,
                    row.first_observed_run_id,
                    row.row_number,
                )
                for row in rows
            ),
        ),
    )
