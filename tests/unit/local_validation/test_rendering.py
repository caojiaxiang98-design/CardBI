"""Pure HTML from visibly synthetic local envelopes, sharing the eight chapters."""

from dataclasses import replace
import importlib

import pytest

from cardbi.contracts.report_input import SnapshotContractError
from cardbi.local_validation.contracts import LocalMerchantKey
from tests.helpers.local_validation import AUB
from tests.unit.local_validation.test_report_builder import (
    COMMITTED,
    GENERATED,
    builder,
    fixture,
    spec,
)


def render(envelope):
    return importlib.import_module("cardbi.local_validation.rendering").render_local_html(envelope)


def test_eight_chapters_nonformal_context_coverage_filters_lineage_and_metrics():
    bundle, receipts = fixture()
    envelope = builder(bundle).build(
        receipts, spec(merchant_keys=(LocalMerchantKey(AUB, "0003/branch"),))
    )
    html = render(envelope).decode()
    assert "非正式验证" in html and "cardbi-v220" in html
    assert "Asia/Shanghai" in html and "qualification_proven" in html and "false" in html
    assert envelope.snapshot_id in html and envelope.model.manifest_sha256 in html
    assert "0003/branch" in html and receipts[0].input_version_id in html
    assert "source.raw_count" in html and "USD 13.00" in html
    assert "TIMEZONE_UNCONFIRMED" in html and "SOURCE_UNAVAILABLE" in html
    assert all(f'id="chapter-{i}"' in html for i in range(1, 9))
    assert "Content-Security-Policy" in html and "default-src 'none'" in html
    assert "<script" not in html and "http://" not in html and "https://" not in html
    assert "masked_card_group" not in html and "transaction_time_source_text" not in html
    assert render(envelope) == render(envelope)
    assert GENERATED.isoformat() in html
    assert envelope.provenance.generated_at_utc != COMMITTED


def test_bare_model_is_rejected_and_html_is_escaped():
    bundle, receipts = fixture()
    envelope = builder(bundle).build(receipts, spec())
    with pytest.raises(SnapshotContractError):
        render(envelope.model)
    evil = '<img src=x onerror="alert(1)">'
    changed = replace(
        envelope,
        model=replace(
            envelope.model,
            chapters=(
                replace(envelope.model.chapters[0], title=evil),
                *envelope.model.chapters[1:],
            ),
        ),
    )
    html = render(changed).decode()
    assert evil not in html and "&lt;img" in html


def test_request_tampering_and_html_size_limit_fail_closed(monkeypatch):
    bundle, receipts = fixture()
    envelope = builder(bundle).build(receipts, spec())
    with pytest.raises(SnapshotContractError):
        render(
            replace(envelope, request=spec(merchant_keys=(LocalMerchantKey(AUB, "0003/branch"),)))
        )
    rendering = importlib.import_module("cardbi.local_validation.rendering")
    monkeypatch.setattr(rendering, "MAX_HTML_BYTES", 100)
    with pytest.raises(SnapshotContractError, match="LIMIT_EXCEEDED"):
        rendering.render_local_html(envelope)


def test_render_rejects_receipt_provenance_that_does_not_match_bound_dependencies():
    bundle, receipts = fixture()
    envelope = builder(bundle).build(receipts, spec())
    changed = replace(
        envelope,
        provenance=replace(
            envelope.provenance, receipts=(replace(receipts[0], duplicate_count=999), *receipts[1:])
        ),
    )
    with pytest.raises(SnapshotContractError, match="INPUT_MISMATCH"):
        render(changed)


def test_render_rejects_a_generation_time_not_bound_to_its_manifest():
    bundle, receipts = fixture()
    envelope = builder(bundle).build(receipts, spec())
    changed = replace(envelope, provenance=replace(envelope.provenance, generated_at_utc=COMMITTED))
    with pytest.raises(SnapshotContractError, match="INPUT_MISMATCH"):
        render(changed)


def local_frozen_fields(envelope):
    from hashlib import sha256
    from cardbi.contracts.report_input import _canonical, _wire
    from cardbi.contracts.report_snapshot import BuildIdentity, request_sha256

    model = envelope.model
    identity = BuildIdentity(
        model.snapshot_id,
        model.request.report_id,
        model.manifest_sha256,
        request_sha256(model.request),
        1,
    )
    content = sha256(
        _canonical({"domain": "cardbi.report-content.v1", "model": _wire(model)})
    ).hexdigest()
    return identity, content, model


def test_formal_frozen_snapshot_rejects_a_local_model_without_adding_wire_fields():
    from cardbi.contracts.report_snapshot import FrozenSnapshot

    bundle, receipts = fixture()
    envelope = builder(bundle).build(receipts, spec())
    with pytest.raises(SnapshotContractError, match="UNQUALIFIED_INPUT"):
        FrozenSnapshot(*local_frozen_fields(envelope))


@pytest.mark.parametrize("format", ("html", "csv", "pdf"))
@pytest.mark.parametrize("kind", ("envelope", "forged-frozen"))
def test_formal_exports_reject_local_before_opening_any_output_or_font(format, kind, monkeypatch):
    from pathlib import Path
    from cardbi.contracts.report_snapshot import FrozenSnapshot
    from cardbi.exporting import renderer

    bundle, receipts = fixture()
    envelope = builder(bundle).build(receipts, spec())
    value = envelope
    if kind == "forged-frozen":
        value = object.__new__(FrozenSnapshot)
        for name, field in zip(
            ("identity", "content_sha256", "model"), local_frozen_fields(envelope), strict=True
        ):
            object.__setattr__(value, name, field)

    def forbidden(*args, **kwargs):
        raise AssertionError("formal export touched filesystem or font before local rejection")

    # No path is opened, even for PDF font discovery, temp files or final replace.
    monkeypatch.setattr(Path, "open", forbidden)
    monkeypatch.setattr(Path, "is_file", forbidden)
    monkeypatch.setattr(renderer.os, "replace", forbidden)
    exporter = getattr(renderer, "render_" + format)
    options = {"maximum_rows": 10000}
    if format == "pdf":
        options["font_path"] = Path("D:/Projects/CardBI/.tmp/no-font-needed.ttf")
    with pytest.raises(SnapshotContractError):
        exporter(value, Path("D:/Projects/CardBI/.tmp/no-unmarked-report." + format), **options)
