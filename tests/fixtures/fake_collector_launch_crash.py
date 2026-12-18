"""Offline subprocess fixture: die at an actual contained launch boundary."""

from contextlib import contextmanager
import os
from pathlib import Path
import sys

from sqlalchemy import create_engine
from sqlalchemy.pool import NullPool

from cardbi.config.database import DatabaseRole, DatabaseSettings, create_mysql_url
from tests.integration.smartbi.harness import AdapterHarness


def main():
    settings = DatabaseSettings.from_env(DatabaseRole.TEST)
    if settings.database != "cardbi_test" or settings.host != "127.0.0.1" or settings.port != 3307:
        return 90
    engine = create_engine(create_mysql_url(settings), poolclass=NullPool, hide_parameters=True)
    root, boundary = Path(sys.argv[1]), sys.argv[2]
    harness = AdapterHarness(root, engine)

    def builder(_extractor, home):
        delegate = harness._runner(home)
        original_owner = delegate._process_owner_factory

        def own(process):
            owner = original_owner(process)
            (root / "contained.pid").write_text(str(process.pid), encoding="ascii")
            if boundary == "contained":
                os._exit(79)
            return owner

        delegate._process_owner_factory = own

        class Runner:
            def run(self, command, timeout, *, launch_guard):
                @contextmanager
                def crash_after_commit():
                    with launch_guard() as record:
                        yield record
                    os._exit(79)

                return delegate.run(command, timeout, launch_guard=crash_after_commit)

        return Runner()

    harness.extract("authentication_failure", run_id="crash-before-source", runner_builder=builder)
    return 91


if __name__ == "__main__":
    sys.exit(main())
