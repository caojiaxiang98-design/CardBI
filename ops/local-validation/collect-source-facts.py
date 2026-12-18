"""Collect configured SmartBI views into the local CardBI fact tables."""
import argparse
import csv
from datetime import date, timedelta
import json
import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import sys
from uuid import uuid4

from scoped_source_reconcile import SourceCountError, collection_configuration, collection_progress, source_total

ROOT = Path(__file__).resolve().parents[2]
CONFIG = ROOT / "docs/operations/report-source-collection-config.json"
EVIDENCE = ROOT / "raw/local-validation/console-runtime/evidence"
TRADE = "overseas_card_transactions"
TRADE_PROFILES = (TRADE, "card_orders")
DIMENSION_PROFILES = ("merchant", "mcc")
PROFILES = (*TRADE_PROFILES, "merchant_summary", "chargeback_events", "fraud_events",
            "wallet_daily", *DIMENSION_PROFILES)


def process_evidence(prefix, stdout, stderr, exit_code, timed_out):
    if prefix is None:
        return
    stdout, stderr = stdout or b'', stderr or b''
    prefix.with_suffix('.stdout.bin').write_bytes(stdout)
    prefix.with_suffix('.stderr.bin').write_bytes(stderr)
    prefix.with_suffix('.process.json').write_text(json.dumps({
        'exit_code': exit_code, 'timed_out': timed_out,
        'stdout_sha256': hashlib.sha256(stdout).hexdigest(),
        'stderr_sha256': hashlib.sha256(stderr).hexdigest(),
    }), encoding='utf8')


def cli_errors(*streams):
    """Read structured CLI errors even when stderr starts with a version notice."""
    for stream in streams:
        try:
            content = stream.decode('utf-8-sig')
        except UnicodeError:
            continue
        for candidate in (content, *content.splitlines()):
            try:
                response = json.loads(candidate)
            except ValueError:
                continue
            if not isinstance(response, dict) or response.get('ok') is not False:
                continue
            error = response.get('error')
            if isinstance(error, dict):
                yield error


def run(args, timeout, *, evidence=None, native_count=False,
        query_limit=1, http_timeout_seconds=None):
    native_options = ({'row_limit': query_limit, 'http_timeout_seconds': http_timeout_seconds}
                      if query_limit != 1 or http_timeout_seconds is not None else {})
    if native_options and not native_count:
        raise SourceCountError('source_count_invalid', 'Bounded query requires native capability')
    env = None
    if args[0] != sys.executable:
        env = dict(os.environ)
        for key in ("CARDBI_SCOPED_INGESTION_DSN", "CARDBI_COLLECTION_PROGRESS_FILE",
                    "CARDBI_COLLECTION_CONFIG_FILE"):
            env.pop(key, None)
    try:
        if native_count:
            try:
                from native_query_count import observe_query
                result = observe_query(args, timeout, evidence, **native_options)
            except (ValueError, TypeError, ImportError):
                raise SourceCountError('source_count_invalid', 'CLI native count capability could not be verified') from None
            manifest = json.loads(evidence.with_suffix('.native-count.json').read_text('utf8'))
            if manifest.get('timedout'):
                raise subprocess.TimeoutExpired(args, timeout, output=result.stdout, stderr=result.stderr)
        else:
            result = subprocess.run(args, cwd=ROOT, capture_output=True, timeout=timeout, env=env)
    except subprocess.TimeoutExpired as error:
        if not native_count:
            process_evidence(evidence, error.stdout, error.stderr, None, True)
        raise
    if not native_count:
        process_evidence(evidence, result.stdout, result.stderr, result.returncode, False)
    if result.returncode:
        if args[0] != sys.executable:
            for error in cli_errors(result.stderr, result.stdout):
                if error.get('code') == 'BUSINESSVIEW_IS_EDITING':
                    raise SourceCountError('source_view_busy', 'SmartBI view is in use; confirm it is idle before retry')
                message = error.get('message')
                if (error.get('type') == 'network' and isinstance(message, str)
                        and 'Client.Timeout exceeded while awaiting headers' in message):
                    raise SourceCountError('source_response_timeout',
                        f'CLI exited with code {result.returncode}: timed out waiting for the BI response; '
                        'upstream completion remains unknown')
        if args[0] == sys.executable:
            lines = result.stderr.decode("utf-8", errors="replace").splitlines()
            if lines and lines[-1].startswith("ValueError: "):
                raise RuntimeError(lines[-1].removeprefix("ValueError: "))
        raise RuntimeError(f"{Path(args[0]).name} exited with code {result.returncode}")
    return result.stdout.decode("utf-8-sig").strip()


def native_count_total(args, evidence, result_text, *, query_limit=1, http_timeout_seconds=None):
    """Bind an observed RPC count to this exact successful CLI query."""
    try:
        from native_query_count import validated_native_total
        stdout = evidence.with_suffix('.stdout.bin').read_bytes()
        stderr = evidence.with_suffix('.stderr.bin').read_bytes()
        process = json.loads(evidence.with_suffix('.process.json').read_text('utf8'))
        if json.loads(stdout) != json.loads(result_text):
            raise ValueError('Query response identity changed')
        result = subprocess.CompletedProcess(args, process['exit_code'], stdout, stderr)
        options = ({'row_limit': query_limit, 'http_timeout_seconds': http_timeout_seconds}
                   if query_limit != 1 or http_timeout_seconds is not None else {})
        return validated_native_total(args, evidence, result, args[0], **options)
    except FileNotFoundError:
        raise SourceCountError('source_count_missing', 'CLI native count evidence is missing') from None
    except (ValueError, OSError, KeyError, TypeError, ImportError):
        raise SourceCountError('source_count_invalid', 'CLI native count evidence could not be verified') from None


def native_count_supported(executable):
    """An upgraded CLI may provide standard totals without this optional capability."""
    if os.name != 'nt':
        return False
    from native_query_count import locate_count_return
    try:
        path = shutil.which(executable)
        if path is None:
            return False
        locate_count_return(Path(path).read_bytes())
        return True
    except (ValueError, OSError):
        return False


def single_dimension_projection(path, headers):
    with path.open(encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream)
        row = next(reader, None)
        if row is None or next(reader, None) is not None:
            raise RuntimeError("Expected exactly one row for the dimension key")
        if None in row or any(row.get(name) is None for name in headers):
            raise RuntimeError("Dimension CSV is missing mapped fields")
        return tuple(row[name].strip() for name in headers)


def count_evidence(result, preview_path, limit, output):
    """Keep bounded preview evidence without interpreting it as a source total."""
    data = result.get('data') if type(result) is dict else None
    meta = result.get('meta') if type(result) is dict else None
    diagnostic = {
        'source_total': None, 'source_count_error': None,
        'data_keys': sorted(data) if type(data) is dict else [],
        'meta_keys': sorted(meta) if type(meta) is dict else [],
        'preview_limit': limit, 'preview': {'present': preview_path.is_file()},
    }
    try:
        diagnostic['source_total'], diagnostic['count_basis'] = source_total(result)
    except SourceCountError as error:
        diagnostic['source_count_error'] = error.code
    if preview_path.is_file():
        try:
            with preview_path.open('rb') as stream:
                digest = hashlib.file_digest(stream, 'sha256').hexdigest()
            with preview_path.open(encoding='utf-8-sig', newline='') as stream:
                reader = csv.reader(stream)
                next(reader, None)
                rows = 0
                for _ in reader:
                    rows += 1
                    if rows > limit:
                        break
            diagnostic['preview'].update(
                sha256=digest, parsed_rows=rows, row_limit_exceeded=rows > limit)
        except (OSError, UnicodeError, csv.Error) as error:
            diagnostic['preview']['error'] = type(error).__name__
    output.write_text(json.dumps(diagnostic, ensure_ascii=True), encoding='utf8')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("profile", choices=PROFILES)
    parser.add_argument("start_date", type=date.fromisoformat)
    parser.add_argument("--end-date", type=date.fromisoformat)
    parser.add_argument("--institution-id")
    parser.add_argument("--payment-channel-id")
    parser.add_argument("--merchant-id")
    parser.add_argument("--mcc-id")
    parser.add_argument("--account-key", default="cardbi-v220")
    parser.add_argument("--max-source-rows", type=int)
    args = parser.parse_args()
    end = args.end_date or args.start_date
    if end < args.start_date:
        parser.error("end date precedes start date")
    if args.profile in DIMENSION_PROFILES and end != args.start_date:
        parser.error("dimension views accept one observation date")
    if args.max_source_rows is not None and args.max_source_rows < 1:
        parser.error("maximum source rows must be positive")
    config = collection_configuration(str(CONFIG))
    profile = next(config[group][args.profile] for group in ("source_profiles", "validated_dimensions")
                   if args.profile in config[group])
    scope = {key: getattr(args, key) for key in ("institution_id", "payment_channel_id", "merchant_id", "mcc_id")
             if getattr(args, key) is not None}
    if any(not value.strip() for value in scope.values()):
        parser.error("scope arguments must be non-empty")
    scope_keys = set(profile["cli_params"].values()) - {"start_date", "end_date"}
    if args.profile == "card_orders":
        scope_keys.add("payment_channel_id")
    optional_params = profile.get("optional_cli_params", {})
    optional_keys = set(optional_params.values())
    if not scope_keys <= set(scope) or set(scope) - scope_keys - optional_keys:
        parser.error(f"expected scope arguments: {', '.join(sorted(scope_keys)) or 'dates only'}")

    bounded_query = profile.get('collection_method') == 'bounded_query_v1'
    if bounded_query:
        if args.profile != 'wallet_daily':
            parser.error('bounded_query_v1 is supported only for wallet_daily')
        if (type(profile.get('http_timeout_seconds')) is not int
                or profile['http_timeout_seconds'] != 60):
            parser.error('bounded_query_v1 requires http_timeout_seconds=60')
        if type(args.max_source_rows) is not int or not 1 <= args.max_source_rows <= 1000:
            parser.error('bounded_query_v1 requires --max-source-rows between 1 and 1000')
        if end != args.start_date or set(scope) != {'merchant_id'}:
            parser.error('bounded_query_v1 requires one explicit merchant and day')

    run_folder = EVIDENCE / f"scoped-{args.profile}-{uuid4().hex}"
    run_folder.mkdir(parents=True)
    log_path = run_folder / "batches.jsonl"

    def record(result):
        line = json.dumps(dict(result, profile=args.profile, view_id=profile["view_id"], scope=scope,
                               evidence_ref=run_folder.name))
        with log_path.open("a", encoding="utf-8") as stream:
            stream.write(line + "\n")
        print(line, flush=True)

    start = args.start_date
    while start <= end:
        stop = min(start + timedelta(days=6), end) if profile.get("source_lookback_days") else start
        values = dict(scope, start_date=start.isoformat(), end_date=stop.isoformat())
        bound_params = dict(profile["cli_params"])
        bound_params.update({label: key for label, key in optional_params.items() if key in scope})
        params = [value for label, key in bound_params.items()
                  for value in ("--param", f"{label}={values[key]}")]
        flags = ["--id", profile["view_id"], "--account-key", args.account_key, *params]
        stage = "count"
        try:
            collection_progress("count")
            dimension = args.profile in DIMENSION_PROFILES
            preview_limit = args.max_source_rows + 1 if bounded_query else (2 if dimension else 1)
            preview_path = run_folder / f'{start}_{stop}-preview.csv'
            query = ["smartbiaic", "businessView", "query", *flags, "--limit", str(preview_limit),
                     "--output", str(preview_path)]
            query_prefix = run_folder / f'{start}_{stop}-query'
            native_count = ((bounded_query or profile.get('count_method') == 'cli_native_scalar')
                            and native_count_supported(query[0]))
            if bounded_query and not native_count:
                raise SourceCountError('source_count_invalid', 'Bounded query requires native capability')
            query_options = ({'query_limit': preview_limit, 'http_timeout_seconds': 60}
                             if bounded_query else {})
            result_text = run(query, 180 if bounded_query else 90, evidence=query_prefix,
                              native_count=native_count, **query_options)
            result = json.loads(result_text)
            count_evidence(result, preview_path, preview_limit, run_folder / f'{start}_{stop}-count.json')
            data = result.get('data') if type(result) is dict else None
            if type(data) is not dict:
                raise SourceCountError('source_result_invalid', 'CLI count response has no data object')
            meta = result.get('meta')
            count_fields_present = 'totalRows' in data or (type(meta) is dict and 'totalRows' in meta)
            total = None
            count_basis = "source_total"
            if dimension and not count_fields_present and type(data.get("rowCount")) is int and data["rowCount"] == 1:
                single_dimension_projection(preview_path, profile["fields"].values())
                total = 1
                count_basis = "single_key_preview_and_export"
            if native_count:
                total, count_basis = native_count_total(query, query_prefix, result_text, **query_options)
                if count_fields_present and source_total(result)[0] != total:
                    raise SourceCountError('source_count_conflict', 'CLI JSON total and native RPC count disagree')
            elif count_basis != 'single_key_preview_and_export':
                total, count_basis = source_total(result)
            elif result.get('ok') is not True:
                raise SourceCountError('source_result_invalid', 'CLI dimension preview does not confirm success')
            if bounded_query:
                if result.get('ok') is not True:
                    raise SourceCountError('source_result_invalid', 'CLI query does not confirm success')
                if type(total) is not int or not 0 <= total < 2**63:
                    raise SourceCountError('source_count_invalid', 'Native total is not a finite source count')
                returned = data.get('rowCount')
                if type(returned) is not int or returned != min(preview_limit, total):
                    raise SourceCountError('source_count_conflict', 'Bounded query rowCount disagrees with total')
            if dimension and total > 1:
                raise RuntimeError("Multiple source rows share the requested dimension key")
            if args.max_source_rows is not None and total > args.max_source_rows:
                raise RuntimeError(f"Source has {total} rows, exceeding the requested export limit")
            if bounded_query and total > 0:
                # Prove the bounded file is complete before invoking the existing importer.
                with preview_path.open(encoding='utf-8-sig', newline='') as stream:
                    reader = csv.DictReader(stream, strict=True)
                    if not reader.fieldnames:
                        raise ValueError('Bounded query CSV has no headers')
                    parsed = 0
                    for row in reader:
                        parsed += 1
                        if parsed > total or None in row or any(value is None for value in row.values()):
                            raise ValueError('Bounded query CSV does not match the source count')
                    if parsed != total:
                        raise ValueError('Bounded query CSV does not match the source count')
            if total == 0:
                record(dict(status="no_records", start_date=start.isoformat(), end_date=stop.isoformat(),
                            source_rows=0, source_count_basis=count_basis, null_counts=None, zero_counts=None))
            else:
                stage = "export"
                collection_progress("export")
                csv_path = run_folder / f"{start}_{stop}.csv"
                if bounded_query:
                    shutil.copyfile(preview_path, csv_path)
                else:
                    run(["smartbiaic", "businessView", "export", *flags, "--format", "csv",
                         "--output", str(csv_path)], 120, evidence=run_folder / f'{start}_{stop}-export')
                if not csv_path.is_file():
                    raise ValueError("SmartBI did not write the scoped CSV")
                if count_basis == "single_key_preview_and_export":
                    headers = profile["fields"].values()
                    if single_dimension_projection(preview_path, headers) != single_dimension_projection(csv_path, headers):
                        raise RuntimeError("Dimension preview and export differ")
                stage = "import"
                day = start
                while day <= stop:
                    if args.profile in TRADE_PROFILES:
                        importer = "import-scoped-trades.py"
                        parameters = [str(csv_path), day.isoformat(), args.institution_id,
                                      args.payment_channel_id, str(total), "--profile", args.profile]
                        if args.merchant_id:
                            parameters += ["--merchant-id", args.merchant_id]
                    else:
                        importer = "import-scoped-source-facts.py"
                        parameters = [args.profile, str(csv_path), day.isoformat(), str(total)]
                        if args.merchant_id:
                            parameters += ["--merchant", args.merchant_id]
                        if args.profile == "merchant":
                            parameters += ["--institution-id", args.institution_id,
                                           "--payment-channel-id", args.payment_channel_id]
                        if args.profile == "mcc":
                            parameters += ["--mcc-id", args.mcc_id]
                    outcome = json.loads(run([sys.executable, str(Path(__file__).with_name(importer)),
                                              *parameters], 120, evidence=run_folder / f'{day}-import'))
                    outcome.setdefault("status", "committed")
                    outcome["zero_counts"] = outcome.pop("numeric_zero_counts", outcome.get("zero_counts"))
                    record(dict(outcome, day=day.isoformat(), export_start=start.isoformat(),
                                export_end=stop.isoformat(), source_count_basis=count_basis))
                    day += timedelta(days=1)
        except (RuntimeError, ValueError, OSError, csv.Error, subprocess.TimeoutExpired) as error:
            record(dict(status="failed", stage=stage, start_date=start.isoformat(), end_date=stop.isoformat(),
                        error_code=getattr(error, 'code', None),
                        error=type(error).__name__, detail=str(error) if isinstance(error, RuntimeError) else None))
            return 1
        start = stop + timedelta(days=1)
    return 0


if __name__ == "__main__":
    sys.exit(main())
