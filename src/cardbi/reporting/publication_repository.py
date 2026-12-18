"""Atomic publication adapter and immutable historical resolution."""

from datetime import datetime, timezone
import hashlib
from typing import cast

from sqlalchemy import Engine, text

from cardbi.contracts.report_input import CapabilityState, SafeCode, _canonical
from cardbi.contracts.report_snapshot import (
    BuildIdentity,
    FrozenSnapshot,
    PublicationEvidence,
    PublicationExpectation,
    PublicationResult,
    PublishedReport,
)
from cardbi.reporting.serialization import report_model_from_json


def _digest(value: str | None) -> bytes | None:
    return None if value is None else bytes.fromhex(value)


def _publication_digest(snapshot: FrozenSnapshot, revision: int) -> str:
    return hashlib.sha256(
        _canonical(
            {
                "domain": "cardbi.publication-audit.v1",
                "report_id": snapshot.identity.report_id,
                "snapshot_id": snapshot.identity.snapshot_id,
                "content_sha256": snapshot.content_sha256,
                "revision": revision,
            }
        )
    ).hexdigest()


class MySqlPublicationRepository:
    def __init__(self, engine: Engine) -> None:
        if not isinstance(engine, Engine):
            raise TypeError("engine must be a SQLAlchemy Engine")
        self._engine = engine

    def publish(
        self, snapshot: FrozenSnapshot, expected: PublicationExpectation
    ) -> PublicationResult:
        snapshot.__post_init__()
        expected.__post_init__()
        revision = expected.revision + 1
        audit = _publication_digest(snapshot, revision)
        with self._engine.begin() as connection:
            row = (
                connection.execute(
                    text("""CALL publish_report_snapshot(
                :report,:snapshot,:expected_snapshot,:expected_revision,:audit,:published)"""),
                    {
                        "report": snapshot.identity.report_id,
                        "snapshot": _digest(snapshot.identity.snapshot_id),
                        "expected_snapshot": _digest(expected.snapshot_id),
                        "expected_revision": expected.revision,
                        "audit": _digest(audit),
                        "published": datetime.now(timezone.utc).replace(tzinfo=None),
                    },
                )
                .mappings()
                .first()
            )
        if row is None:
            raise ValueError("publication.commit_unknown")
        return PublicationResult(
            report_id=cast(str, row["report_id"]),
            snapshot_id=cast(str, row["snapshot_id"]).lower(),
            revision=cast(int, row["revision"]),
            audit_sha256=cast(str, row["audit_sha256"]).lower(),
        )

    def inspect_publication(self, report_id: str, snapshot_id: str) -> PublicationEvidence:
        with self._engine.connect() as connection:
            pointer = (
                connection.execute(
                    text("""SELECT snapshot_id,revision
                FROM report_publication_pointer WHERE report_id=:report"""),
                    {
                        "report": report_id,
                    },
                )
                .mappings()
                .first()
            )
            audit = (
                connection.execute(
                    text("""SELECT revision,audit_sha256
                FROM report_publication_audit WHERE report_id=:report
                  AND snapshot_id=:snapshot"""),
                    {
                        "report": report_id,
                        "snapshot": _digest(snapshot_id),
                    },
                )
                .mappings()
                .first()
            )
            frozen = (
                connection.execute(
                    text("""SELECT content_sha256,report_id
                FROM report_snapshot WHERE snapshot_id=:snapshot"""),
                    {
                        "snapshot": _digest(snapshot_id),
                    },
                )
                .mappings()
                .first()
            )
        current = PublicationExpectation(
            snapshot_id=(
                None
                if pointer is None or pointer["snapshot_id"] is None
                else cast(bytes, pointer["snapshot_id"]).hex()
            ),
            revision=0 if pointer is None else cast(int, pointer["revision"]),
        )
        result = (
            None
            if audit is None
            else PublicationResult(
                report_id=report_id,
                snapshot_id=snapshot_id,
                revision=cast(int, audit["revision"]),
                audit_sha256=cast(bytes, audit["audit_sha256"]).hex(),
            )
        )
        contradictory = frozen is not None and cast(str, frozen["report_id"]) != report_id
        return PublicationEvidence(
            audit_result=result,
            current_pointer=current,
            frozen_content_sha256=(
                None if frozen is None else cast(bytes, frozen["content_sha256"]).hex()
            ),
            contradictory=contradictory,
        )

    def resolve(self, report_id: str, snapshot_id: str | None = None) -> PublishedReport:
        where = "report_id=:report"
        parameters: dict[str, object] = {"report": report_id}
        if snapshot_id is not None:
            where += " AND snapshot_id=:snapshot"
            parameters["snapshot"] = _digest(snapshot_id)
        with self._engine.connect() as connection:
            row = (
                connection.execute(
                    text(f"""SELECT snapshot_id,report_id,manifest_sha256,
                request_sha256,build_sequence,content_sha256,model_json
                FROM published_report_snapshot WHERE {where}
                ORDER BY revision DESC LIMIT 1"""),
                    parameters,
                )
                .mappings()
                .first()
            )
        if row is None:
            return PublishedReport(
                None, CapabilityState.UNAVAILABLE, (SafeCode.NOT_PUBLISHED.value,)
            )
        model = report_model_from_json(row["model_json"])
        identity = BuildIdentity(
            snapshot_id=cast(bytes, row["snapshot_id"]).hex(),
            report_id=cast(str, row["report_id"]),
            manifest_sha256=cast(bytes, row["manifest_sha256"]).hex(),
            request_sha256=cast(bytes, row["request_sha256"]).hex(),
            build_sequence=cast(int, row["build_sequence"]),
        )
        snapshot = FrozenSnapshot(identity, cast(bytes, row["content_sha256"]).hex(), model)
        return PublishedReport(snapshot, CapabilityState.AVAILABLE, ())


__all__ = ["MySqlPublicationRepository"]
