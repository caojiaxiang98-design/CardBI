"""Fresh-interpreter checks for package import boundaries."""

import subprocess
import sys


def test_probe_import_has_no_managed_effect_dependencies() -> None:
    completed = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; import cardbi.operations.smartbi_probe; "
            "blocked = ('sqlalchemy', 'cardbi.ingestion', 'cardbi.persistence', 'cardbi.p0', "
            "'cardbi.warehouse', 'cardbi.reporting', 'cardbi.api', 'cardbi.web', "
            "'cardbi.connector.smartbi.ledger', 'cardbi.connector.smartbi.package', "
            "'cardbi.connector.smartbi.service'); "
            "assert not [m for m in sys.modules if m.startswith(blocked)]",
        ],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert completed.returncode == 0, completed.stderr


def test_observability_import_does_not_eagerly_load_smartbi_adapter() -> None:
    """Importing safe events cannot traverse the concrete adapter back into observability."""
    completed = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; "
            "from cardbi.observability.safe_events import EventStage; "
            "assert EventStage.CARD_ORDER2_CLASSIFIED.value == 'card_order2_classified'; "
            "assert 'cardbi.connector.smartbi.service' not in sys.modules; "
            "assert 'cardbi.persistence.service' not in sys.modules",
        ],
        check=False,
        capture_output=True,
        text=True,
        timeout=10,
    )

    assert completed.returncode == 0, completed.stderr


def test_connector_root_keeps_lazy_smartbi_adapter_export() -> None:
    """The public root import remains compatible after the adapter becomes lazy."""
    completed = subprocess.run(
        [
            sys.executable,
            "-c",
            "from cardbi.connector import SmartBiCliExtractor as root_export; "
            "from cardbi.connector.smartbi import SmartBiCliExtractor as package_export; "
            "from cardbi.connector.smartbi.service import SmartBiCliExtractor as direct_export; "
            "assert root_export is package_export is direct_export",
        ],
        check=False,
        capture_output=True,
        text=True,
        timeout=10,
    )

    assert completed.returncode == 0, completed.stderr
