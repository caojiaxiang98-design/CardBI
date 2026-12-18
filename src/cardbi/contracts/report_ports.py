"""Pure ports for fixed reads, building, publication and scoped published detail."""

from typing import Protocol

from cardbi.contracts.report_facts import DwdResult, FixedInputBundle
from cardbi.contracts.report_input import ReportInputManifest
from cardbi.contracts.report_metrics import DwsResult, ReportRequest
from cardbi.contracts.report_models import (
    AuthorizedReadScope,
    CardGroupPage,
    DetailPage,
    DetailQuery,
    ReportViewModel,
)
from cardbi.contracts.report_snapshot import (
    BuildEvidence,
    BuildIdentity,
    FrozenSnapshot,
    PublicationEvidence,
    PublicationExpectation,
    PublicationResult,
    PublishedReport,
    QualificationRecord,
    ValidationProof,
)


class FixedInputReader(Protocol):
    def read(self, manifest: ReportInputManifest) -> FixedInputBundle: ...


class QualificationReader(Protocol):
    def get(self, qualification_id: str) -> QualificationRecord | None: ...


class SnapshotBuildRepository(Protocol):
    def begin(self, manifest: ReportInputManifest, request: ReportRequest) -> BuildEvidence: ...
    def inspect_build(self, snapshot_id: str) -> BuildEvidence | None: ...
    def store_dwd(self, identity: BuildIdentity, result: DwdResult) -> None: ...
    def store_dws(self, identity: BuildIdentity, result: DwsResult) -> None: ...
    def store_ads(self, identity: BuildIdentity, model: ReportViewModel) -> None: ...
    def validate(self, identity: BuildIdentity, proof: ValidationProof) -> BuildEvidence: ...
    def freeze(self, identity: BuildIdentity, proof: ValidationProof) -> FrozenSnapshot: ...
    def record_failure(self, identity: BuildIdentity, safe_code: str) -> None: ...


class PublicationRepository(Protocol):
    def publish(
        self, snapshot: FrozenSnapshot, expected: PublicationExpectation
    ) -> PublicationResult: ...
    def inspect_publication(self, report_id: str, snapshot_id: str) -> PublicationEvidence: ...
    def resolve(self, report_id: str, snapshot_id: str | None = None) -> PublishedReport: ...


class PublishedDetailReader(Protocol):
    def details(
        self, snapshot_id: str, scope: AuthorizedReadScope, query: DetailQuery
    ) -> DetailPage: ...
    def card_groups(
        self, snapshot_id: str, scope: AuthorizedReadScope, query: DetailQuery
    ) -> CardGroupPage: ...
