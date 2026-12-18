"""Personal probe CLI: only safe canonical summaries, no managed assembly imports."""

import argparse
from collections.abc import Callable, Sequence
from datetime import UTC, date, datetime
import re
from typing import Never

from cardbi.connector.models import ExtractionRequest
from cardbi.connector.smartbi.bindings import artifact_inspector, existing_profile
from cardbi.connector.smartbi.command import resolve_source_resource_id
from cardbi.connector.smartbi.probe import (
    SmartBiCliProbe,
    SmartBiProbeSummary,
    validate_probe_request,
)
from cardbi.connector.smartbi.settings import SmartBiSettings
from cardbi.contracts.batch import BatchIdentity


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> Never:
        raise ValueError("SMARTBI_PROBE_ARGUMENT_INVALID")


def probe_request(alias: str, institution: str, day: date) -> ExtractionRequest:
    if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", institution) is None:
        raise ValueError("SMARTBI_PROBE_ARGUMENT_INVALID")
    return ExtractionRequest(
        BatchIdentity(resolve_source_resource_id(alias), institution, day),
        "nonformal-probe",
        1,
        {
            "source_alias": alias,
            "institution_id": institution,
            "start_date": day.isoformat(),
            "end_date": day.isoformat(),
        },
    )


def _build_probe(account: str) -> SmartBiCliProbe:
    settings = SmartBiSettings.from_env()
    if account != settings.account_key:
        raise ValueError("SMARTBI_PROBE_BINDING_INVALID")
    return SmartBiCliProbe(
        settings=settings,
        profile_binding=existing_profile(settings),
        artifact_inspector=artifact_inspector(settings),
        clock=lambda: datetime.now(UTC),
    )


def main(
    argv: Sequence[str] | None = None,
    *,
    probe_factory: Callable[[str], SmartBiCliProbe] = _build_probe,
) -> int:
    def fail(code: str, exit_code: int) -> int:
        print(
            SmartBiProbeSummary(
                "failed", 0, 0, "unavailable", "unavailable", None, None, code
            ).canonical_json()
        )
        return exit_code

    parser = _Parser(allow_abbrev=False)
    for name in (
        "source-alias",
        "institution",
        "business-date",
        "account-reference",
        "mode",
        "limit",
    ):
        parser.add_argument("--" + name, required=True)
    try:
        args = parser.parse_args(argv)
        if args.mode != "personal-nonformal":
            raise ValueError("invalid mode")
        request = probe_request(
            args.source_alias, args.institution, date.fromisoformat(args.business_date)
        )
        limit = int(args.limit)
        validate_probe_request(request, limit=limit)
    except ValueError, TypeError:
        return fail("SMARTBI_PROBE_ARGUMENT_INVALID", 10)
    try:
        summary = probe_factory(args.account_reference).probe(request, limit=limit)
        if type(summary) is not SmartBiProbeSummary:
            return fail("SMARTBI_PROBE_INTERNAL_ERROR", 40)
        print(summary.canonical_json())
        return 0 if summary.state == "validated" else 20
    except KeyboardInterrupt:
        return fail("SMARTBI_CANCELLED", 50)
    except Exception:
        return fail("SMARTBI_PROBE_CONFIGURATION_INVALID", 30)


if __name__ == "__main__":
    raise SystemExit(main())
