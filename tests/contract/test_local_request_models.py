"""Synthetic wire contracts, with no transport, repository or source operations."""

import ast
from dataclasses import FrozenInstanceError, replace
from datetime import date
import json
from pathlib import Path

import pytest

from cardbi.contracts.report_input import DateWindow
from cardbi.local_validation import api_models as api
from cardbi.local_validation.contracts import LocalRetryReason


def plan(**changes):
    return {
        "window": {"start": "2026-10-17", "end": "2026-10-18"},
        "institution_ids": ["100570000001", "101590000109"],
        **changes,
    }


def wire(value):
    return json.dumps(value, ensure_ascii=True).encode()


def test_plan_retains_all_domain_meaning_and_composite_opaque_mid():
    filters = {
        "payment_channel_ids": ["001"],
        "owning_channel_ids": ["002"],
        "currencies": ["USD"],
        "card_types": ["credit"],
        "payment_type_ids": ["003"],
        "three_ds_tags": ["unknown"],
    }
    request = api.decode_plan_request(
        wire(
            plan(
                filters=filters,
                comparison_window={"start": "2026-10-15", "end": "2026-10-16"},
                merchant_keys=[
                    {"institution_id": inst, "merchant_id": "00 A/1e3中文"}
                    for inst in ("100570000001", "101590000109")
                ],
            )
        )
    )
    spec = request.to_spec()
    assert spec.window == DateWindow(date(2026, 10, 17), date(2026, 10, 18))
    assert spec.comparison_window == DateWindow(date(2026, 10, 15), date(2026, 10, 16))
    assert spec.filters.institution_ids == spec.institution_ids
    assert spec.filters.window == spec.window
    assert spec.filters.merchant_ids == spec.filters.transaction_types == ()
    for name, values in filters.items():
        assert getattr(spec.filters, name) == tuple(values)
    assert [(k.institution_id, k.merchant_id) for k in spec.merchant_keys] == [
        ("100570000001", "00 A/1e3中文"),
        ("101590000109", "00 A/1e3中文"),
    ]
    with pytest.raises(FrozenInstanceError):
        request.spec = replace(spec, comparison_window=None)
    from cardbi.local_validation.report_builder import local_report_request_sha256

    assert local_report_request_sha256(spec) != local_report_request_sha256(
        replace(spec, comparison_window=None)
    )
    assert local_report_request_sha256(spec) != local_report_request_sha256(
        replace(spec, merchant_keys=spec.merchant_keys[:1])
    )


@pytest.mark.parametrize("mode", ["formal", "managed", "qualified", "synthetic", "other"])
@pytest.mark.parametrize(
    "decoder",
    ["decode_plan_request", "decode_job_request", "decode_retry_request", "decode_empty_action"],
)
def test_nonlocal_mode_closed_gate_before_missing_fields(mode, decoder):
    with pytest.raises(api.RequestDecodeError) as caught:
        getattr(api, decoder)(wire({"mode": mode}))
    assert caught.value.code == "FORMAL_COLLECTION_DISABLED"


@pytest.mark.parametrize(
    "raw",
    [
        b"",
        b"[]",
        b"null",
        b"1",
        b"{",
        b"{} {}",
        b"\xff",
        b'{"mode":"local_nonformal","mode":"formal"}',
        b'{"x":NaN}',
        b'{"x":Infinity}',
        b'{"x":1e999}',
        b'{"x":"\\ud800"}',
        b'{"x":' + b"[" * 10 + b"0" + b"]" * 10 + b"}",
        b" " * 65537,
    ],
    ids=[f"invalid-json-{i}" for i in range(14)],
)
def test_malformed_json_and_bounds_fail_with_safe_errors(raw):
    with pytest.raises(api.RequestDecodeError) as caught:
        api.decode_plan_request(raw)
    assert str(caught.value) in {"INVALID_CONTRACT", "LIMIT_EXCEEDED"}
    assert "mode" not in repr(caught.value)


@pytest.mark.parametrize(
    "field",
    [
        "argv",
        "profile",
        "path",
        "timeout",
        "policy",
        "binding",
        "evidence",
        "receipt",
        "cleanup",
        "account",
        "source",
        "role",
        "actor_ref",
        "cli",
    ],
)
def test_browser_cannot_supply_execution_authority(field):
    with pytest.raises(api.RequestDecodeError):
        api.decode_plan_request(wire(plan(**{field: "secret-sentinel"})))


@pytest.mark.parametrize(
    "filters",
    [
        {"window": {}},
        {"institution_ids": []},
        {"merchant_ids": ["001"]},
        {"status": ["success"]},
        {"hours": [1]},
        {"transaction_types": ["purchase"]},
        {"currencies": ["usd"]},
        {"card_types": [True]},
        {"card_types": [123]},
        {"card_types": ["x" * 129]},
        {"card_types": ["x"] * 101},
        {"payment_type_ids": "001"},
    ],
)
def test_filter_unknowns_types_and_bounds(filters):
    with pytest.raises(api.RequestDecodeError):
        api.decode_plan_request(wire(plan(filters=filters)))


@pytest.mark.parametrize(
    "start", ["2026-1-01", "20261017", "2026-10-17T00:00:00Z", "2026-02-30", True, 20261017]
)
def test_dates_are_exact_iso_calendar_dates(start):
    with pytest.raises(api.RequestDecodeError):
        api.decode_plan_request(wire(plan(window={"start": start, "end": "2026-10-18"})))


@pytest.mark.parametrize(
    "changes",
    [
        {"institution_ids": [1e12]},
        {"institution_ids": [True]},
        {"institution_ids": []},
        {"institution_ids": ["x"] * 101},
        {"institution_ids": ["x" * 129]},
        {"comparison_window": {}},
        {"filters": None},
        {"merchant_keys": [{"institution_id": "100570000001", "merchant_id": 1e3}]},
        {"merchant_keys": [{"institution_id": "100570000001", "merchant_id": "x" * 256}]},
        {"merchant_keys": [{"institution_id": "100570000001", "merchant_id": "1", "path": "x"}]},
    ],
)
def test_plan_strict_nested_structures(changes):
    with pytest.raises(api.RequestDecodeError):
        api.decode_plan_request(wire(plan(**changes)))


def test_minimal_plan_and_local_mode_do_not_invent_policy():
    assert (
        api.decode_plan_request(wire(plan())).to_spec()
        == api.decode_plan_request(
            wire(plan(mode="local_nonformal", comparison_window=None, filters={}, merchant_keys=[]))
        ).to_spec()
    )
    # HTTP decoding deliberately does not enforce frozen/today/authorization business policy.
    spec = api.decode_plan_request(
        wire(plan(window={"start": "2026-08-01", "end": "2026-08-01"}))
    ).to_spec()
    assert spec.window.start == date(2026, 8, 1)


def test_job_retry_empty_and_paging_success():
    job = api.decode_job_request(
        wire({"plan_id": "plan_001", "digest": "a" * 64, "confirmation": True})
    )
    assert (job.plan_id, job.digest, job.confirmation) == ("plan_001", "a" * 64, True)
    retry = api.decode_retry_request(
        wire({"reason": "OPERATOR_REVIEWED", "confirmation": True, "remote_risk_accepted": False})
    )
    assert retry.reason is LocalRetryReason.OPERATOR_REVIEWED
    assert retry.remote_risk_accepted is False
    api.decode_empty_action(b"{}")
    api.decode_empty_action(b'{"mode":"local_nonformal"}')
    page = api.decode_pagination((("limit", "100"), ("offset", "1000")))
    assert (page.limit, page.offset) == (100, 1000)
    assert (api.decode_pagination(()).limit, api.decode_pagination(()).offset) == (25, 0)
    assert api.decode_path_id("job_001-A") == "job_001-A"


@pytest.mark.parametrize(
    "changes",
    [
        {"confirmation": 1},
        {"confirmation": False},
        {"digest": "A" * 64},
        {"plan_id": "../x"},
        {"Idempotency-Key": "key"},
        {"digest": True},
    ],
)
def test_job_confirmation_digest_and_body_header_override(changes):
    with pytest.raises(api.RequestDecodeError):
        api.decode_job_request(
            wire({"plan_id": "plan_1", "digest": "a" * 64, "confirmation": True, **changes})
        )


@pytest.mark.parametrize(
    "changes",
    [
        {"reason": "free text secret"},
        {"confirmation": False},
        {"confirmation": 1},
        {"remote_risk_accepted": 0},
        {"cleanup": {}},
        {"old_owner": "x"},
    ],
)
def test_retry_requires_closed_reason_bools_and_no_proof(changes):
    with pytest.raises(api.RequestDecodeError):
        api.decode_retry_request(
            wire(
                {
                    "reason": "ACCOUNT_CONFIRMED",
                    "confirmation": True,
                    "remote_risk_accepted": True,
                    **changes,
                }
            )
        )


@pytest.mark.parametrize(
    "pairs",
    [
        (("limit", "101"),),
        (("limit", "true"),),
        (("limit", "1e2"),),
        (("limit", "0"),),
        (("offset", "-1"),),
        (("offset", "1000001"),),
        (("limit", "1"), ("limit", "2")),
        (("sort", "sql"),),
        (("limit", True),),
    ],
)
def test_closed_pagination(pairs):
    with pytest.raises(api.RequestDecodeError):
        api.decode_pagination(pairs)


@pytest.mark.parametrize("value", ["../x", "a/b", "%2f", "a.b", "", "x" * 129, True])
def test_path_ids_are_bounded_safe_strings(value):
    with pytest.raises(api.RequestDecodeError):
        api.decode_path_id(value)


def test_empty_actions_do_not_accept_action_or_proof():
    for body in ({"action": "retry"}, {"proof": {}}, {"mode": True}):
        with pytest.raises(api.RequestDecodeError):
            api.decode_empty_action(wire(body))


def test_request_import_graph_is_pure_contracts_only():
    root = Path(__file__).resolve().parents[2] / "src"
    pending = ["cardbi.local_validation.api_models"]
    visited = set()
    while pending:
        module = pending.pop()
        if module in visited:
            continue
        visited.add(module)
        path = root.joinpath(*module.split(".")).with_suffix(".py")
        tree = ast.parse(path.read_text(encoding="utf-8"))
        type_only_imports = {
            id(child)
            for node in ast.walk(tree)
            if isinstance(node, ast.If)
            and isinstance(node.test, ast.Name)
            and node.test.id == "TYPE_CHECKING"
            for statement in node.body
            for child in ast.walk(statement)
        }
        for node in ast.walk(tree):
            if id(node) in type_only_imports:
                continue
            imports = (
                [node.module]
                if isinstance(node, ast.ImportFrom)
                else [alias.name for alias in node.names]
                if isinstance(node, ast.Import)
                else []
            )
            for name in imports:
                assert name is not None
                assert name.split(".")[0] not in {"sqlalchemy", "subprocess", "socket", "httpx"}
                if name.startswith("cardbi."):
                    assert name.startswith("cardbi.contracts.") or name in {
                        "cardbi.local_validation.contracts",
                        "cardbi.ingestion.card_order2.models",  # Existing immutable DTO dependency.
                    }
                    pending.append(name)
