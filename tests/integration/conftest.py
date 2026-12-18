"""Collection boundary for tests that require the isolated integration environment."""

from pathlib import Path

import pytest


_INTEGRATION_ROOT = Path(__file__).resolve().parent


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    """Mark every test below this directory, including modules without pytestmark."""
    for item in items:
        if item.path.is_relative_to(_INTEGRATION_ROOT):
            item.add_marker(pytest.mark.integration)
