"""Protected immutable local evidence files, not a formal RAW package or DB registry."""

from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field, fields
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import stat
from typing import Any, BinaryIO, cast

from cardbi.connector.smartbi.command import resolve_source_resource_id
from cardbi.connector.smartbi.capability import SmartBiProfileMode
from cardbi.connector.smartbi.native_result import parse_native_output_counts
from cardbi.connector.smartbi.output import ReservedOutput
from cardbi.connector.smartbi.result import SafeExtractionFailure, _valid_observed_version
from cardbi.connector.smartbi.runner import _open_executable_lease
from cardbi.contracts.report_input import _canonical, _wire
from cardbi.local_validation.contracts import (
    LocalAttempt,
    LocalAttemptState,
    LocalCleanupProof,
    LocalErrorCode,
    LocalLaunchEvent,
    LocalLaunchKind,
    LocalSourceEvidence,
)
from cardbi.local_validation.settings import LocalSettings
from cardbi.local_validation.storage import (
    AclReader,
    LocalStorageError,
    LocalAclEvidence,
    _hold_directories,
    _metadata,
    _no_links,
    _require_acl,
    read_local_acl,
)

_META_LIMIT = 131072
# All eight permitted non-CSV slots, including a retained failure record.
_EVIDENCE_RESERVE_BYTES = 8 * _META_LIMIT
_DATA_NAMES = frozenset(
    {
        "claim.json",
        "contained.json",
        "resume-intent.json",
        "response.bin",
        "stderr.bin",
        "original.csv",
    }
)


class LocalSourceError(RuntimeError):
    """Closed source failure; no paths, driver messages, or private diagnostics."""

    def __init__(self, code: LocalErrorCode = LocalErrorCode.SOURCE_FAILED) -> None:
        self.code = code if isinstance(code, LocalErrorCode) else LocalErrorCode.SOURCE_FAILED
        super().__init__(self.code.value)


def _digest(value: object) -> str:
    return hashlib.sha256(_canonical(value)).hexdigest()


def _binding(attempt: LocalAttempt) -> dict[str, object]:
    # State/cleanup evolve; the authorized attempt identity and reuse scope do not.
    return {
        "attempt_id": attempt.attempt_id,
        "job_id": attempt.job_id,
        "ordinal": attempt.ordinal,
        "reuse_key": _wire(attempt.reuse_key),
        "timeout_seconds": attempt.timeout_seconds,
        "confirmed_by": attempt.confirmed_by,
        "confirmed_at_utc": _wire(attempt.confirmed_at_utc),
    }


def _file_fact(stream: BinaryIO) -> dict[str, object]:
    details = os.fstat(stream.fileno())
    return {
        "identity": [details.st_dev, details.st_ino],
        "size": details.st_size,
        "mtime_ns": details.st_mtime_ns,
    }


def _hash_stream(stream: BinaryIO, limit: int) -> str:
    position = stream.tell()
    try:
        stream.seek(0)
        digest = hashlib.sha256()
        remaining = limit + 1
        while remaining and (chunk := stream.read(min(65536, remaining))):
            remaining -= len(chunk)
            digest.update(chunk)
        if remaining == 0:
            raise LocalSourceError(LocalErrorCode.LIMIT_EXCEEDED)
        return digest.hexdigest()
    finally:
        stream.seek(position)


def _decode(data: bytes) -> dict[str, Any]:
    def unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in pairs:
            if key in result:
                raise LocalSourceError()
            result[key] = value
        return result

    value = json.loads(data, object_pairs_hook=unique)
    if not isinstance(value, dict) or data != _canonical(value):
        raise LocalSourceError()
    return cast(dict[str, Any], value)


def _object(value: object, keys: set[str]) -> dict[str, Any]:
    if type(value) is not dict or set(value) != keys:
        raise LocalSourceError()
    return cast(dict[str, Any], value)


def _timestamp(value: object) -> datetime:
    if type(value) is not str:
        raise LocalSourceError()
    result = datetime.fromisoformat(value)
    if _wire(result) != value:  # exact canonical microsecond UTC, not naive/offset/coerced
        raise LocalSourceError()
    return result


def _sha256(value: object) -> None:
    if type(value) is not str or re.fullmatch(r"[0-9a-f]{64}", value) is None:
        raise LocalSourceError()


def _recorded_evidence(value: object, attempt: LocalAttempt) -> LocalSourceEvidence:
    data = _object(value, {item.name for item in fields(LocalSourceEvidence)})
    cleanup_data = _object(data["cleanup"], {item.name for item in fields(LocalCleanupProof)})
    cleanup = LocalCleanupProof(
        **{**cleanup_data, "checked_at_utc": _timestamp(cleanup_data["checked_at_utc"])}
    )
    kwargs = dict(data)
    kwargs.pop("contract_version")
    kwargs.update(
        reuse_key=attempt.reuse_key,
        state=LocalAttemptState(data["state"]),
        started_at_utc=_timestamp(data["started_at_utc"]),
        finished_at_utc=_timestamp(data["finished_at_utc"]),
        cleanup=cleanup,
        safe_error=LocalErrorCode(data["safe_error"]) if data["safe_error"] is not None else None,
    )
    evidence = LocalSourceEvidence(**kwargs)
    # Bytes, not Python dict equality: bool/float must not compare equal to int.
    if _canonical(_wire(evidence)) != _canonical(data):
        raise LocalSourceError()
    return evidence


def _recorded_authority(
    record: dict[str, Any],
    evidence: LocalSourceEvidence,
    attempt: LocalAttempt,
    files: dict[str, BinaryIO],
    expected_output: Path,
) -> None:
    _object(
        record,
        {
            "schema",
            "binding",
            "request",
            "command_sha256",
            "outcome",
            "events",
            "cleanup",
            "evidence",
            "observed_version",
            "files",
        },
    )
    outcome = _object(
        record["outcome"],
        {
            "status",
            "exit_code",
            "started_at_utc",
            "finished_at_utc",
            "cleanup_confirmed",
            "active_process_count",
            "child",
        },
    )
    child = _object(
        outcome["child"],
        {
            "process_id",
            "creation_time",
            "containment_name",
            "process_identity_sha256",
        },
    )
    key = attempt.reuse_key.launch_key
    expected_request = {
        "source": key.source,
        "resource_id": resolve_source_resource_id(key.source),
        "institution_id": key.institution_id,
        "start_date": key.business_date.isoformat(),
        "end_date": key.business_date.isoformat(),
        "account_key": "cardbi-v220",
        "limit": 0,
    }
    if (
        record["schema"] != "cardbi.local-source-record.v1"
        or _canonical(record["binding"]) != _canonical(_binding(attempt))
        or _canonical(record["request"]) != _canonical(expected_request)
        or evidence.state is not LocalAttemptState.EXTRACTED
        or evidence.attempt_id != attempt.attempt_id
        or evidence.cleanup.attempt_id != attempt.attempt_id
        or not attempt.confirmed_at_utc <= evidence.started_at_utc <= evidence.finished_at_utc
        or evidence.cleanup.checked_at_utc < evidence.finished_at_utc
        or evidence.cleanup.remote_effect_unknown is not True
        or _canonical(record["cleanup"]) != _canonical(_wire(evidence.cleanup))
        or evidence.cleanup.evidence_sha256 != _digest(outcome)
        or outcome["status"] != "succeeded"
        or type(outcome["exit_code"]) is not int
        or outcome["exit_code"] != 0
        or outcome["cleanup_confirmed"] is not True
        or type(outcome["active_process_count"]) is not int
        or outcome["active_process_count"] != 0
        or outcome["started_at_utc"] != _wire(evidence.started_at_utc)
        or outcome["finished_at_utc"] != _wire(evidence.finished_at_utc)
    ):
        raise LocalSourceError()
    _sha256(record["command_sha256"])
    pid, created, name = child["process_id"], child["creation_time"], child["containment_name"]
    if (
        type(pid) is not int
        or not 0 < pid <= 2**32 - 1
        or type(created) is not int
        or not 0 < created <= 2**64 - 1
        or type(name) is not str
        or re.fullmatch(r"Local\\CardBI-[0-9a-f]{32}", name) is None
        or child["process_identity_sha256"]
        != hashlib.sha256(
            f"{pid}\n{created}\n{name}\n{attempt.reuse_key.artifact_sha256}".encode("ascii")
        ).hexdigest()
    ):
        raise LocalSourceError()
    events = record["events"]
    if type(events) is not list or len(events) != 2:
        raise LocalSourceError()
    decoded = []
    for value, kind in zip(
        events, (LocalLaunchKind.CONTAINED, LocalLaunchKind.RESUMED), strict=True
    ):
        data = _object(value, {item.name for item in fields(LocalLaunchEvent)})
        event = LocalLaunchEvent(
            **{
                **data,
                "kind": LocalLaunchKind(data["kind"]),
                "occurred_at_utc": _timestamp(data["occurred_at_utc"]),
            }
        )
        if (
            event.kind is not kind
            or event.attempt_id != attempt.attempt_id
            or event.cleanup is not None
            or event.process_identity_sha256 != child["process_identity_sha256"]
            or not evidence.started_at_utc <= event.occurred_at_utc <= evidence.finished_at_utc
        ):
            raise LocalSourceError()
        decoded.append(event)
    if (
        decoded[1].occurred_at_utc < decoded[0].occurred_at_utc
        or decoded[1].evidence_sha256 != _digest(_wire(decoded[0]))
        or evidence.launch_event_sha256 != _digest(_wire(decoded[0]))
    ):
        raise LocalSourceError()
    if type(record["files"]) is not dict or set(record["files"]) != _DATA_NAMES:
        raise LocalSourceError()
    for fact in record["files"].values():
        _object(fact, {"identity", "size", "mtime_ns", "sha256", "acl_sha256"})
        if (
            type(fact["identity"]) is not list
            or len(fact["identity"]) != 2
            or any(type(item) is not int or item < 0 for item in fact["identity"])
            or any(type(fact[key]) is not int or fact[key] < 0 for key in ("size", "mtime_ns"))
        ):
            raise LocalSourceError()
        _sha256(fact["sha256"])
        _sha256(fact["acl_sha256"])
    for filename, expected in (
        ("claim.json", {"schema": "cardbi.local-source-claim.v1", "binding": _binding(attempt)}),
        ("resume-intent.json", {"event": _wire(decoded[1])}),
    ):
        files[filename].seek(0)
        if _canonical(_decode(files[filename].read(_META_LIMIT + 1))) != _canonical(expected):
            raise LocalSourceError()
    files["contained.json"].seek(0)
    _object(
        _decode(files["contained.json"].read(_META_LIMIT + 1)),
        {
            "binding",
            "request",
            "command_sha256",
            "child",
            "event",
        },
    )
    files["response.bin"].seek(0)
    counts = parse_native_output_counts(
        files["response.bin"].read(_META_LIMIT + 1), expected_output
    )
    if (
        isinstance(counts, SafeExtractionFailure)
        or counts.total_rows != evidence.authoritative_count
    ):
        raise LocalSourceError()
    version = record["observed_version"]
    if version is not None and not _valid_observed_version(version):
        raise LocalSourceError()


@dataclass(slots=True, repr=False)
class LocalHeldSourceArtifact:
    original: BinaryIO
    response_bytes: bytes = field(repr=False)
    observed_version: str | None
    _reserved: ReservedOutput
    _check: Callable[[], None]
    _active: bool = True

    @property
    def reserved_output(self) -> ReservedOutput:
        self.assert_identity()
        return self._reserved

    def assert_identity(self) -> None:
        if not self._active or self.original.closed:
            raise LocalSourceError()
        try:
            self._check()
            self._reserved.assert_identity()
        except Exception:
            raise LocalSourceError() from None


class _ArtifactWriter:
    def __init__(self, store: "LocalSourceArtifactStore", path: Path, stack: ExitStack) -> None:
        self.store, self.path, self.stack = store, path, stack
        self.files: dict[str, dict[str, object]] = {}
        self._reserve_write: Callable[[int], None] | None = None

    def reserve_writes(self, before_write: Callable[[int], None]) -> None:
        if self._reserve_write is not None:
            raise LocalSourceError()
        self._reserve_write = before_write

    def _charge(self, size: int) -> None:
        if self._reserve_write is not None:
            self._reserve_write(size)

    def write(self, name: str, data: bytes) -> str:
        if name not in _DATA_NAMES | {"record.json", "receipt.json", "failure.json"}:
            raise LocalSourceError()
        if len(data) > _META_LIMIT:
            raise LocalSourceError(LocalErrorCode.LIMIT_EXCEEDED)
        path = self.path / name
        self._charge(len(data))
        with path.open("xb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
            identity = (os.fstat(stream.fileno()).st_dev, os.fstat(stream.fileno()).st_ino)
        held, fact = self.store._hold_file(path, self.stack, _META_LIMIT)
        if fact["identity"] != list(identity):
            raise LocalSourceError()
        self.files[name] = fact
        return str(fact["sha256"])

    def json(self, name: str, value: dict[str, object]) -> str:
        return self.write(name, _canonical(value))

    def original(self, borrowed: ReservedOutput) -> dict[str, object]:
        borrowed.assert_identity()
        before = os.fstat(borrowed.descriptor)
        if before.st_size > self.store.settings.policy.max_source_bytes:
            raise LocalSourceError(LocalErrorCode.LIMIT_EXCEEDED)
        path = self.path / "original.csv"
        self._charge(0)
        # Read only the borrowed original descriptor; never reopen its pathname.
        descriptor = os.dup(borrowed.descriptor)
        with os.fdopen(descriptor, "rb") as original, path.open("xb") as target:
            original.seek(0)
            remaining = self.store.settings.policy.max_source_bytes + 1
            while remaining and (chunk := original.read(min(65536, remaining))):
                remaining -= len(chunk)
                self._charge(len(chunk))
                target.write(chunk)
                # Capacity scans must see every charged chunk before the next
                # reservation check, even when the OS chooses a >64-KiB buffer.
                target.flush()
            if remaining == 0:
                raise LocalSourceError(LocalErrorCode.LIMIT_EXCEEDED)
            target.flush()
            os.fsync(target.fileno())
        borrowed.assert_identity()
        after = os.fstat(borrowed.descriptor)
        if (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns) != (
            after.st_dev,
            after.st_ino,
            after.st_size,
            after.st_mtime_ns,
        ):
            raise LocalSourceError()
        held, fact = self.store._hold_file(
            path, self.stack, self.store.settings.policy.max_source_bytes
        )
        self.files["original.csv"] = fact
        return fact


class LocalSourceArtifactStore:
    """Server-only immutable registry, keyed solely by validated attempt IDs."""

    def __init__(self, settings: LocalSettings, *, acl_reader: AclReader | None = None) -> None:
        self.settings = settings
        self._reader = read_local_acl if acl_reader is None else acl_reader

    def _path(self, attempt: LocalAttempt) -> Path:
        key = attempt.attempt_id
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}", key) or re.fullmatch(
            r"(?i:CON|PRN|AUX|NUL|COM[0-9]|LPT[0-9])", key
        ):
            raise LocalSourceError(LocalErrorCode.SOURCE_FAILED)
        return self.settings.evidence_root / key

    def _evidence_acl(self) -> LocalAclEvidence:
        # Personal local collection permits inherited directory permissions.
        # Managed-service evidence retains the protected-DACL requirement.
        return _require_acl(
            self.settings.evidence_root,
            self._reader,
            protected=self.settings.profile_mode is SmartBiProfileMode.MANAGED_SERVICE,
        )

    def _hold_file(
        self,
        path: Path,
        stack: ExitStack,
        limit: int,
        expected: dict[str, Any] | None = None,
    ) -> tuple[BinaryIO, dict[str, object]]:
        _no_links(path)
        before = _metadata(path)
        if not stat.S_ISREG(before[5]) or before[6] != 1 or before[2] > limit:
            raise LocalSourceError()
        acl = _require_acl(path, self._reader)
        stream = stack.enter_context(_open_executable_lease(path))
        fact = _file_fact(stream)
        fact["sha256"] = _hash_stream(stream, limit)
        fact["acl_sha256"] = acl.acl_sha256
        if before != _metadata(path) or fact["identity"] != [before[0], before[1]]:
            raise LocalSourceError()
        if expected is not None and fact != expected:
            raise LocalSourceError()
        return stream, fact

    @contextmanager
    def _begin(self, attempt: LocalAttempt) -> Iterator[_ArtifactWriter]:
        """Exclusive durable local fence. Existing/partial attempts are never replayed."""
        try:
            with ExitStack() as stack:
                _hold_directories((self.settings.evidence_root,), stack)
                self._evidence_acl()
                path = self._path(attempt)
                try:
                    path.mkdir()
                except FileExistsError:
                    raise LocalSourceError(LocalErrorCode.RETRY_CONFIRMATION_REQUIRED) from None
                guards = _hold_directories((path,), stack)
                _require_acl(path, self._reader)
                writer = _ArtifactWriter(self, path, stack)
                writer.json(
                    "claim.json",
                    {"schema": "cardbi.local-source-claim.v1", "binding": _binding(attempt)},
                )
                yield writer
                for guard in guards:
                    guard.assert_identity()
        except LocalSourceError:
            raise
        except LocalStorageError as failure:
            raise LocalSourceError(
                LocalErrorCode.LIMIT_EXCEEDED
                if str(failure) == "LOCAL_STORAGE_LIMIT_EXCEEDED"
                else LocalErrorCode.SOURCE_FAILED
            ) from None
        except Exception:
            raise LocalSourceError() from None

    @contextmanager
    def _read_contained(
        self, attempt: LocalAttempt
    ) -> Iterator[tuple[dict[str, Any], str, Callable[[], None]]]:
        """Minimal crash-recovery identity; does not require a final outcome/receipt."""
        with ExitStack() as stack:
            path = self._path(attempt)
            guards = _hold_directories((self.settings.evidence_root, path), stack)
            self._evidence_acl()
            _require_acl(path, self._reader)
            stream, fact = self._hold_file(path / "contained.json", stack, _META_LIMIT)
            contained = _decode(stream.read(_META_LIMIT + 1))
            event = contained.get("event")
            child = contained.get("child")
            if (
                contained.get("binding") != _binding(attempt)
                or not isinstance(child, dict)
                or not isinstance(event, dict)
                or event.get("attempt_id") != attempt.attempt_id
                or event.get("kind") != "contained"
                or event.get("process_identity_sha256") != child.get("process_identity_sha256")
                or event.get("evidence_sha256")
                != _digest({key: value for key, value in contained.items() if key != "event"})
            ):
                raise LocalSourceError()

            def check() -> None:
                for guard in guards:
                    guard.assert_identity()
                _, current = self._hold_file(path / "contained.json", stack, _META_LIMIT, fact)
                if current != fact:
                    raise LocalSourceError()

            check()
            yield contained, str(fact["sha256"]), check
            check()

    @contextmanager
    def _read_private(
        self, attempt: LocalAttempt
    ) -> Iterator[tuple[dict[str, Any], dict[str, BinaryIO], str, Callable[[], None]]]:
        consumer_failed = False
        try:
            with ExitStack() as stack:
                path = self._path(attempt)
                guards = _hold_directories((self.settings.evidence_root, path), stack)
                self._evidence_acl()
                _require_acl(path, self._reader)
                record_file, record_fact = self._hold_file(path / "record.json", stack, _META_LIMIT)
                record = _decode(record_file.read(_META_LIMIT + 1))
                if record.get("schema") != "cardbi.local-source-record.v1" or record.get(
                    "binding"
                ) != _binding(attempt):
                    raise LocalSourceError()
                facts = record.get("files")
                if type(facts) is not dict or not set(facts) <= _DATA_NAMES:
                    raise LocalSourceError()
                held_files: dict[str, BinaryIO] = {"record.json": record_file}
                all_facts = {"record.json": record_fact}
                for name, expected in facts.items():
                    limit = (
                        self.settings.policy.max_source_bytes
                        if name == "original.csv"
                        else _META_LIMIT
                    )
                    stream, fact = self._hold_file(path / name, stack, limit, expected)
                    held_files[name], all_facts[name] = stream, fact
                child = record.get("outcome", {}).get("child")
                if child is not None:
                    if "contained.json" not in held_files:
                        raise LocalSourceError()
                    contained_file = held_files["contained.json"]
                    contained = _decode(contained_file.read(_META_LIMIT + 1))
                    contained_file.seek(0)
                    event = contained.get("event")
                    payload = {key: value for key, value in contained.items() if key != "event"}
                    if (
                        contained.get("child") != child
                        or contained.get("binding") != _binding(attempt)
                        or contained.get("request") != record.get("request")
                        or contained.get("command_sha256") != record.get("command_sha256")
                        or not isinstance(event, dict)
                        or event.get("evidence_sha256") != _digest(payload)
                        or not record.get("events")
                        or event != record["events"][0]
                        or (
                            record.get("evidence") is not None
                            and record["evidence"].get("launch_event_sha256") != _digest(event)
                        )
                    ):
                        raise LocalSourceError()

                def check() -> None:
                    for guard in guards:
                        guard.assert_identity()
                    for name, stream in held_files.items():
                        fact = all_facts[name]
                        _no_links(path / name)
                        current = _file_fact(stream)
                        if any(current[key] != fact[key] for key in current):
                            raise LocalSourceError()
                        named = _metadata(path / name)
                        if [named[0], named[1]] != fact["identity"] or named[6] != 1:
                            raise LocalSourceError()
                        if _require_acl(path / name, self._reader).acl_sha256 != fact["acl_sha256"]:
                            raise LocalSourceError()
                        limit = (
                            self.settings.policy.max_source_bytes
                            if name == "original.csv"
                            else _META_LIMIT
                        )
                        if _hash_stream(stream, limit) != fact["sha256"]:
                            raise LocalSourceError()

                check()
                try:
                    yield record, held_files, str(record_fact["sha256"]), check
                except BaseException:
                    consumer_failed = True
                    raise
                check()
        except LocalSourceError:
            raise
        except Exception:
            if consumer_failed:
                raise
            raise LocalSourceError() from None

    @contextmanager
    def hold_pinned_recorded(
        self, attempt: LocalAttempt
    ) -> Iterator[tuple[LocalSourceEvidence, LocalHeldSourceArtifact, Callable[[], None]]]:
        """Full authentication first, then a bounded *native-held* identity gate.

        Windows FILE_SHARE_READ leases deny preexisting/new writers and replacement.
        Do not offer a metadata-only capability on advisory/unprotected platforms.
        Legacy hold_recorded and its full-hash exit checks remain unchanged.
        """
        if os.name != "nt":
            raise LocalSourceError()
        with self.hold_recorded(attempt) as (evidence, held), ExitStack() as stack:
            path = self._path(attempt)
            directories = _hold_directories((self.settings.evidence_root, path), stack)
            pinned: list[tuple[str, BinaryIO, dict[str, object]]] = []
            for name in sorted(_DATA_NAMES | {"record.json", "receipt.json"}):
                if not (path / name).exists():
                    continue
                limit = (
                    self.settings.policy.max_source_bytes if name == "original.csv" else _META_LIMIT
                )
                stream, fact = self._hold_file(path / name, stack, limit)
                pinned.append((name, stream, fact))
            if not {"original.csv", "response.bin", "record.json", "receipt.json"} <= {
                p[0] for p in pinned
            }:
                raise LocalSourceError()
            held.assert_identity()  # bind new native pins to the fully authenticated bytes
            active = True

            def identity() -> None:
                if not active:
                    raise LocalSourceError()
                for directory in directories:
                    directory.assert_identity()
                self._evidence_acl()
                for name, stream, fact in pinned:
                    if stream.closed:
                        raise LocalSourceError()
                    _no_links(path / name)
                    current, named = _file_fact(stream), _metadata(path / name)
                    if (
                        any(current[k] != fact[k] for k in current)
                        or [named[0], named[1]] != fact["identity"]
                        or named[6] != 1
                        or _require_acl(path / name, self._reader).acl_sha256 != fact["acl_sha256"]
                    ):
                        raise LocalSourceError()
                held._reserved.assert_identity()

            try:
                identity()
                yield evidence, held, identity
                identity()
            finally:
                active = False

    @contextmanager
    def hold_recorded(
        self, attempt: LocalAttempt
    ) -> Iterator[tuple[LocalSourceEvidence, LocalHeldSourceArtifact]]:
        """Authenticate protected persisted evidence; authority lasts only while held."""
        consumer_failed = False
        try:
            if not isinstance(attempt, LocalAttempt):
                raise LocalSourceError()
            attempt.__post_init__()
            attempt.reuse_key.__post_init__()
            attempt.reuse_key.launch_key.__post_init__()
            with (
                self._read_private(attempt) as (record, files, record_sha, check),
                ExitStack() as stack,
            ):
                evidence = _recorded_evidence(record["evidence"], attempt)
                _recorded_authority(
                    record,
                    evidence,
                    attempt,
                    files,
                    self.settings.temp_root / (attempt.attempt_id + ".csv"),
                )
                receipt_path = self._path(attempt) / "receipt.json"
                receipt_stream, receipt_fact = self._hold_file(receipt_path, stack, _META_LIMIT)
                receipt = _object(
                    _decode(receipt_stream.read(_META_LIMIT + 1)),
                    {
                        "record_sha256",
                        "evidence_sha256",
                        "cleanup_event_sha256",
                    },
                )
                for digest in receipt.values():
                    _sha256(digest)
                if receipt["record_sha256"] != record_sha or receipt["evidence_sha256"] != _digest(
                    _wire(evidence)
                ):
                    raise LocalSourceError()
                with self.hold(attempt, evidence) as held:
                    previous_check = held._check

                    def check_recorded() -> None:
                        previous_check()
                        check()
                        self._evidence_acl()
                        _require_acl(self._path(attempt), self._reader)
                        _no_links(receipt_path)
                        current = _file_fact(receipt_stream)
                        named = _metadata(receipt_path)
                        if (
                            any(current[key] != receipt_fact[key] for key in current)
                            or [named[0], named[1]] != receipt_fact["identity"]
                            or named[6] != 1
                            or _require_acl(receipt_path, self._reader).acl_sha256
                            != receipt_fact["acl_sha256"]
                            or _hash_stream(receipt_stream, _META_LIMIT) != receipt_fact["sha256"]
                        ):
                            raise LocalSourceError()

                    held._check = check_recorded
                    held.assert_identity()
                    try:
                        yield evidence, held
                    except BaseException:
                        consumer_failed = True
                        raise
                    held.assert_identity()
        except LocalSourceError:
            raise
        except Exception:
            if consumer_failed:
                raise
            raise LocalSourceError() from None

    @contextmanager
    def hold(
        self, attempt: LocalAttempt, evidence: LocalSourceEvidence
    ) -> Iterator[LocalHeldSourceArtifact]:
        """Task5 handoff: verify exact identities/digests and borrow held original only."""
        consumer_failed = False
        try:
            if not isinstance(evidence, LocalSourceEvidence):
                raise LocalSourceError()
            from cardbi.local_validation.contracts import LocalAttemptState

            if (
                evidence.state is not LocalAttemptState.EXTRACTED
                or evidence.safe_error is not None
                or type(evidence.cleanup.active_process_count) is not int
                or evidence.cleanup.active_process_count != 0
                or evidence.cleanup.containment_verified is not True
                or evidence.exit_code != 0
                or evidence.timed_out
                or evidence.cancel_requested
                or type(evidence.authoritative_count) is not int
            ):
                raise LocalSourceError()
            with (
                self._read_private(attempt) as (record, files, record_sha, check),
                ExitStack() as stack,
            ):
                receipt_stream, _ = self._hold_file(
                    self._path(attempt) / "receipt.json", stack, _META_LIMIT
                )
                receipt = _decode(receipt_stream.read(_META_LIMIT + 1))
                if (
                    record.get("evidence") != _wire(evidence)
                    or receipt.get("record_sha256") != record_sha
                    or receipt.get("evidence_sha256") != _digest(_wire(evidence))
                    or evidence.reuse_key != attempt.reuse_key
                    or evidence.attempt_id != attempt.attempt_id
                ):
                    raise LocalSourceError()
                raw = record["files"]["original.csv"]
                response = record["files"]["response.bin"]
                if (
                    raw["sha256"] != evidence.raw_sha256
                    or raw["size"] != evidence.raw_size_bytes
                    or response["sha256"] != evidence.response_sha256
                ):
                    raise LocalSourceError()
                original = files["original.csv"]
                original.seek(0)
                files["response.bin"].seek(0)
                borrowed = ReservedOutput(
                    self._path(attempt) / "original.csv", os.dup(original.fileno())
                )
                stack.callback(borrowed.close)
                held = LocalHeldSourceArtifact(
                    original,
                    files["response.bin"].read(_META_LIMIT + 1),
                    record.get("observed_version"),
                    borrowed,
                    check,
                )
                try:
                    held.assert_identity()
                    try:
                        yield held
                    except BaseException:
                        consumer_failed = True
                        raise
                    held.assert_identity()
                finally:
                    held._active = False
        except LocalSourceError:
            raise
        except Exception:
            if consumer_failed:
                raise
            raise LocalSourceError() from None
