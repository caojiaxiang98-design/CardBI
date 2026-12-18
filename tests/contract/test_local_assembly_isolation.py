"""Static and construction boundaries: no formal runtime/source startup from Web."""

import ast
from dataclasses import fields
from importlib import import_module
from pathlib import Path
import tomllib

import pytest

from tests.contract.test_local_api import client


def test_local_services_is_only_session_and_web_facade():
    ports = import_module("cardbi.local_validation.ports")
    assert [f.name for f in fields(ports.LocalServices)] == ["sessions", "console"]
    for protocol in (
        ports.LocalWebQueries,
        ports.LocalWebControls,
        ports.LocalWebJobs,
        ports.LocalPublishedReads,
        ports.LocalWebFacade,
    ):
        assert not any(
            name in protocol.__dict__
            for name in (
                "run",
                "tick",
                "claim",
                "publish",
                "inspect_local_cleanup",
                "report_pointer",
            )
        )


def test_app_constructs_without_formal_report_or_startup_side_effects():
    test, ports, _ = client(False)
    assert ports.calls == [] and ports.source_calls == 0
    assert test.get("/api/v1/local-validation/auth/status").json()["authenticated"] is False
    assert test.get("/api/v1/local-validation/jobs").status_code == 401
    assert not test.app.router.on_startup


def test_real_app_mounts_local_pages_under_existing_guards():
    test, ports, _ = client(False)
    entry = test.get("/local-validation", follow_redirects=False)
    assert entry.status_code == 303
    assert entry.headers["location"] == "/local-validation/login"
    login = test.get("/local-validation/login")
    assert login.status_code == 200 and "text/html" in login.headers["content-type"]
    assert login.headers["cache-control"] == "no-store"
    rejected = test.get("/local-validation/login", headers={"Host": "evil"})
    assert rejected.status_code == 403
    assert ports.calls == [] and ports.source_calls == 0


def _assert_web_imports(tree: ast.AST) -> None:
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            names = [node.module or ""]
        elif isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        else:
            continue
        for name in names:
            assert not any(
                name.startswith(prefix)
                for prefix in (
                    "cardbi.local_validation.source",
                    "cardbi.local_validation.worker",
                    "cardbi.local_validation.planning",
                    "cardbi.local_validation.recovery",
                    "cardbi.connector",
                    "cardbi.web",
                    "cardbi.exporting",
                    "cardbi.reporting.publication",
                )
            )


@pytest.mark.parametrize(
    "module",
    [
        "cardbi.local_validation.source",
        "cardbi.local_validation.worker",
        "cardbi.local_validation.planning",
        "cardbi.local_validation.recovery",
        "cardbi.connector.smartbi.runner",
        "cardbi.web.app",
        "cardbi.exporting.cli",
        "cardbi.reporting.publication_repository",
    ],
)
@pytest.mark.parametrize(
    "syntax",
    [
        "import {module}",
        "import json, {module} as alias",
        "from {module} import value as alias",
    ],
)
def test_web_import_guard_rejects_forbidden_syntax(module, syntax):
    with pytest.raises(AssertionError):
        _assert_web_imports(ast.parse(syntax.format(module=module)))


@pytest.mark.parametrize(
    "source",
    [
        "import json",
        "import cardbi.contracts.access as contracts",
        "import json, cardbi.contracts.access as contracts",
        "from cardbi.local_validation.ports import LocalServices",
        "from cardbi.local_validation.pages import router",
    ],
)
def test_web_import_guard_accepts_allowed_syntax(source):
    _assert_web_imports(ast.parse(source))


def test_web_modules_have_no_source_or_formal_runtime_imports():
    root = Path(__file__).resolve().parents[2]
    for filename in ("api.py", "app.py", "console_service.py"):
        tree = ast.parse(
            (root / "src/cardbi/local_validation" / filename).read_text(encoding="utf-8")
        )
        _assert_web_imports(tree)


def test_two_entrypoints_only_no_dependency_changes_needed():
    root = Path(__file__).resolve().parents[2]
    data = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    assert (
        data["project"]["scripts"]["cardbi-local-console"]
        == "cardbi.local_validation.cli:main_console"
    )
    assert (
        data["project"]["scripts"]["cardbi-local-worker"]
        == "cardbi.local_validation.cli:main_worker"
    )
