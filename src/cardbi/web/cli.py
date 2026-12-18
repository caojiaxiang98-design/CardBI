"""Local ASGI entry point; reverse proxy/TLS configuration belongs to deployment."""

import os

import uvicorn

from cardbi.config.database import DatabaseRole, DatabaseSettings, create_mysql_engine
from cardbi.reporting.publication_repository import MySqlPublicationRepository
from cardbi.reporting.published_reader import MySqlPublishedDetailReader
from cardbi.web.app import create_app
from cardbi.web.security import HmacHeaderIdentityResolver
from cardbi.exporting.cli import queue_from_env


def main() -> None:
    report_id = os.environ["CARDBI_DEFAULT_REPORT_ID"]
    settings = DatabaseSettings.from_env(DatabaseRole.API_READ)
    engine = create_mysql_engine(settings)
    secret = os.environ["CARDBI_IDENTITY_HMAC_SECRET"].encode("utf-8")
    maximum_age = int(os.environ["CARDBI_IDENTITY_MAX_AGE_SECONDS"])
    app = create_app(
        MySqlPublicationRepository(engine),
        MySqlPublishedDetailReader(engine),
        default_report_id=report_id,
        identity_resolver=HmacHeaderIdentityResolver(
            secret,
            maximum_age_seconds=maximum_age,
        ),
        export_queue=queue_from_env(),
    )
    host = os.environ.get("CARDBI_WEB_HOST", "127.0.0.1")
    if host not in {"127.0.0.1", "0.0.0.0"}:
        raise ValueError("CARDBI_WEB_HOST is invalid")
    uvicorn.run(
        app, host=host, port=8080, proxy_headers=False, server_header=False, date_header=False
    )


__all__ = ["main"]
