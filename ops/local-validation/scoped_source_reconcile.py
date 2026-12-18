"""Reconcile additive columns against an already matched source row batch."""
import os
import json
from pathlib import Path

from sqlalchemy import select, update
from sqlalchemy.engine import URL, make_url


class SourceCountError(RuntimeError):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def source_total(result):
    if type(result) is not dict or result.get('ok') is not True or type(result.get('data')) is not dict:
        raise SourceCountError('source_result_invalid', 'CLI count response does not confirm success')
    sections = [('data',result['data'])]
    if type(result.get('meta')) is dict:
        sections.append(('meta',result['meta']))
    counts = [(f'{name}.totalRows',section['totalRows']) for name,section in sections if 'totalRows' in section]
    if not counts:
        raise SourceCountError('source_count_missing', 'CLI count response has no authoritative totalRows')
    if any(type(value) is not int or not 0 <= value < 2**63 for _,value in counts):
        raise SourceCountError('source_count_invalid', 'CLI totalRows is not a bounded nonnegative integer')
    total = counts[0][1]
    if any(value != total for _,value in counts):
        raise SourceCountError('source_count_conflict', 'CLI totalRows fields disagree')
    returned = result['data'].get('rowCount')
    if returned is not None and (type(returned) is not int or returned < 0):
        raise SourceCountError('source_count_invalid', 'CLI rowCount is invalid')
    if returned is not None and returned > total:
        raise SourceCountError('source_count_conflict', 'CLI preview rowCount exceeds totalRows')
    return total, '+'.join(name for name,_ in counts)


def collection_progress(stage):
    path = os.environ.get("CARDBI_COLLECTION_PROGRESS_FILE")
    if path:
        Path(path).write_text(stage, encoding="ascii")


def collection_configuration(default="docs/operations/report-source-collection-config.json"):
    return json.loads(Path(os.environ.get("CARDBI_COLLECTION_CONFIG_FILE", default)).read_text("utf-8"))


def scoped_database_url():
    dsn = os.environ.get("CARDBI_SCOPED_INGESTION_DSN")
    if dsn:
        url = make_url(dsn)
        if url.drivername != "mysql+pymysql" or not url.database:
            raise ValueError("Scoped ingestion requires a MySQL database URL")
        return url
    # Continue supporting the pre-existing local acceptance commands.
    settings = dict(
        line.split("=", 1) for line in Path(".env").read_text("utf-8-sig").splitlines()
        if "=" in line and not line.lstrip().startswith("#")
    )
    password = settings["CARDBI_MYSQL_ROOT_PASSWORD"].strip().strip('"').strip("'")
    return URL.create("mysql+pymysql", username="root", password=password,
                      host="127.0.0.1", port=3307, database="cardbi_dev")


def reconcile_additive_fields(connection, fact, scope, records, fields):
    expected = {row["row_hash"]: tuple(row[name] for name in fields) for row in records}
    projection = select(fact.c.row_version_id, fact.c.row_hash,
                        *(fact.c[name] for name in fields)).where(scope)
    enriched = 0
    for row_id, digest, *values in connection.execute(projection):
        additions = {}
        for name, stored, incoming in zip(fields, values, expected[digest], strict=True):
            if stored is None and incoming is not None:
                additions[name] = incoming
            elif stored != incoming:
                raise ValueError("Existing supplemental fields differ from the validated export")
        if additions:
            connection.execute(update(fact).where(fact.c.row_version_id == row_id).values(**additions))
            enriched += 1
    if {digest: tuple(values) for _, digest, *values in connection.execute(projection)} != expected:
        raise ValueError("Supplemental field reconciliation failed")
    return enriched
