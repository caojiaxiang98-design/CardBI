# CardBI Round 0 Source Stability Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 建立不依赖个人电脑或在线 SmartBI 的离线数据接入边界，交付经过测试的 RAW Package Contract v1、采集器接口和数据源稳定性 ADR。

**Architecture:** SmartBI CLI 暂时仍是获批的只读来源，但被限制在独立采集适配器之后。采集器只产出不可变 RAW 数据包；CardBI 消费侧只验证和读取 RAW 契约，不直接依赖 CLI、登录会话或本地路径。本轮不连接 MySQL、不调用真实 SmartBI、不实现业务指标和页面。

**Tech Stack:** Python 3.14（使用当前计算机解释器）、Pydantic 2、pytest、Ruff、mypy、标准库 `hashlib/pathlib/json/typing`。

**Spec:** `docs/CardBI-数据源稳定化与可信发布架构方案.md`

## Global Constraints

- 当前批准的数据来源仍是 SmartBI CLI；官方 API、RMI 或文件投递在独立 ADR 获批前不得替换生产来源。
- MySQL 8.4 + InnoDB + `utf8mb4` 是后续数据库基线；本轮不连接数据库。
- 生产采集不得依赖个人电脑；本轮只定义独立采集节点所需契约和接口。
- RAW 证据不可修改、清洗、覆盖或去重。
- 批次单位固定为 `source_resource_id × institution_id × business_date`。
- `COMPLETE` 标志必须最后生成；标志缺失的数据包不得进入消费侧。
- 文件大小、SHA-256、CSV 字段顺序和 manifest 必须一致，否则 fail closed。
- 不读取或复制现有 `<个人配置目录>/config.json`（CLI 的 `.smartbiaic` 目录），不在测试或日志中使用真实凭据、真实卡号、授权码或生产 CSV。
- 不调用真实 SmartBI；本轮测试全部使用合成数据。
- 不使用 mock/SQLite 伪装 MySQL 证据；本轮不涉及数据库集成验收。
- 使用 TDD：先观察失败测试，再写最小实现。
- 本轮不实现 API、页面、HTML/PDF/CSV 报告、业务指标、MySQL schema 或真实 CLI adapter。

## Review Focus

- manifest 声明的文件名含目录穿越（例如 `../secret.csv`）时必须拒绝，测试归属 Task 3。
- CSV 在生成 `COMPLETE` 后被修改时必须因 hash/size 不一致而拒绝，测试归属 Task 3。
- 未知 `contract_version` 不得被宽松接受，测试归属 Task 2。
- 同一个批次身份但不同 `run_id` 不得被接口层误认为同一次 attempt，测试归属 Task 4。
- 日志或异常不得包含完整本地路径和查询参数，测试归属 Task 5。

---

## Planned File Structure

```text
CardBI/
├── .gitignore                         # 排除凭据、RAW、临时文件和构建产物
├── .env.example                       # 仅非秘密配置名，不包含值
├── pyproject.toml                     # Python 3.14、直接依赖和质量工具配置
├── src/cardbi/
│   ├── __init__.py
│   ├── config/
│   │   ├── __init__.py
│   │   └── settings.py                # 离线 RAW 接入 typed settings
│   ├── connector/
│   │   ├── __init__.py
│   │   ├── models.py                  # 采集请求和采集结果值对象
│   │   └── source_extractor.py        # SourceExtractor Protocol
│   ├── ingestion/
│   │   ├── __init__.py
│   │   ├── raw_manifest.py            # RAW Package Contract v1
│   │   ├── raw_package.py             # 包路径与验证结果
│   │   └── raw_verifier.py            # COMPLETE、路径、大小、哈希、CSV schema 校验
│   ├── observability/
│   │   ├── __init__.py
│   │   └── safe_events.py             # 不泄漏路径/参数的结构化事件
│   └── security/
│       ├── __init__.py
│       └── safe_path.py                # 数据包目录内安全路径解析
├── tests/
│   ├── unit/
│   │   ├── test_settings.py
│   │   ├── test_raw_manifest.py
│   │   ├── test_safe_path.py
│   │   ├── test_source_extractor.py
│   │   └── test_safe_events.py
│   ├── contract/
│   │   └── test_raw_package_contract.py
│   └── fixtures/raw_package_v1/
│       ├── data.csv                    # 纯合成、不含真实卡数据
│       ├── manifest.json
│       ├── cli-result.json
│       ├── data.csv.sha256
│       └── COMPLETE
└── docs/
    ├── adr/0001-managed-extraction-and-raw-boundary.md
    └── contracts/raw-package-v1.md
```

---

### Task 1: Repository Baseline and Offline Configuration

**Files:**
- Create: `.gitignore`
- Create: `.env.example`
- Create: `pyproject.toml`
- Create: `src/cardbi/__init__.py`
- Create: `src/cardbi/config/__init__.py`
- Create: `src/cardbi/config/settings.py`
- Test: `tests/unit/test_settings.py`

**Interfaces:**
- Consumes: process environment only.
- Produces: `RawIngestionSettings.from_env() -> RawIngestionSettings` with `raw_inbox`, `raw_archive`, `contract_version`, and `max_package_bytes`.

- [ ] **Step 1: Initialize Git without creating a commit**

Run:

```powershell
git init
```

Expected: repository initialized at `D:\Projects\CardBI\.git`; no files committed.

- [ ] **Step 2: Write the failing settings tests**

Create `tests/unit/test_settings.py` with tests that prove:

```python
from pathlib import Path

import pytest

from cardbi.config.settings import RawIngestionSettings, SettingsError


def test_settings_load_absolute_distinct_directories(monkeypatch, tmp_path: Path) -> None:
    inbox = tmp_path / "inbox"
    archive = tmp_path / "archive"
    monkeypatch.setenv("CARDBI_RAW_INBOX", str(inbox))
    monkeypatch.setenv("CARDBI_RAW_ARCHIVE", str(archive))
    monkeypatch.setenv("CARDBI_RAW_CONTRACT_VERSION", "1")
    monkeypatch.setenv("CARDBI_MAX_PACKAGE_BYTES", "1048576")

    settings = RawIngestionSettings.from_env()

    assert settings.raw_inbox == inbox.resolve()
    assert settings.raw_archive == archive.resolve()
    assert settings.contract_version == 1
    assert settings.max_package_bytes == 1_048_576


def test_settings_reject_same_inbox_and_archive(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("CARDBI_RAW_INBOX", str(tmp_path))
    monkeypatch.setenv("CARDBI_RAW_ARCHIVE", str(tmp_path))
    monkeypatch.setenv("CARDBI_RAW_CONTRACT_VERSION", "1")
    monkeypatch.setenv("CARDBI_MAX_PACKAGE_BYTES", "1048576")

    with pytest.raises(SettingsError, match="must be different"):
        RawIngestionSettings.from_env()


def test_settings_reject_relative_raw_directory(monkeypatch) -> None:
    monkeypatch.setenv("CARDBI_RAW_INBOX", "relative/inbox")
    monkeypatch.setenv("CARDBI_RAW_ARCHIVE", "relative/archive")
    monkeypatch.setenv("CARDBI_RAW_CONTRACT_VERSION", "1")
    monkeypatch.setenv("CARDBI_MAX_PACKAGE_BYTES", "1048576")

    with pytest.raises(SettingsError, match="absolute"):
        RawIngestionSettings.from_env()
```

- [ ] **Step 3: Run the tests and observe the expected failure**

Run:

```powershell
python -m pytest tests/unit/test_settings.py -v
```

Expected: FAIL because `cardbi.config.settings` does not exist.

- [ ] **Step 4: Add project metadata and pinned direct dependencies**

Create `pyproject.toml` with:

```toml
[build-system]
requires = ["hatchling==1.27.0"]
build-backend = "hatchling.build"

[project]
name = "cardbi"
version = "0.1.0"
requires-python = ">=3.14,<3.15"
dependencies = [
  "pydantic==2.13.5",
]

[project.optional-dependencies]
dev = [
  "mypy==1.19.1",
  "pytest==9.1.1",
  "ruff==0.15.6",
]

[tool.pytest.ini_options]
pythonpath = ["src"]
testpaths = ["tests"]

[tool.ruff]
target-version = "py314"
line-length = 100

[tool.mypy]
python_version = "3.14"
strict = true
packages = ["cardbi"]
```

Install the editable development environment:

```powershell
python -m pip install -e ".[dev]"
```

- [ ] **Step 5: Implement minimal typed settings**

Create `RawIngestionSettings` as a frozen dataclass. `from_env()` must require the four named variables, parse the positive integer size, resolve paths, reject relative paths, and reject identical inbox/archive directories. `SettingsError` must contain only the environment key and safe reason, never the configured path value.

- [ ] **Step 6: Add security exclusions and an example environment file**

`.gitignore` must include:

```gitignore
.env
.venv/
__pycache__/
.pytest_cache/
.mypy_cache/
.ruff_cache/
dist/
build/
*.egg-info/
raw/
*.csv
*.tmp
```

`.env.example` must contain only:

```dotenv
CARDBI_RAW_INBOX=D:\CardBI\raw\inbox
CARDBI_RAW_ARCHIVE=D:\CardBI\raw\archive
CARDBI_RAW_CONTRACT_VERSION=1
CARDBI_MAX_PACKAGE_BYTES=1073741824
```

- [ ] **Step 7: Run task verification**

Run:

```powershell
python -m pytest tests/unit/test_settings.py -v
python -m ruff check src tests
python -m mypy src
```

Expected: all commands pass.

- [ ] **Step 8: Commit**

```powershell
git add .gitignore .env.example pyproject.toml src/cardbi tests/unit/test_settings.py
git commit -m "chore: establish CardBI offline ingestion baseline"
```

---

### Task 2: RAW Package Contract v1

**Files:**
- Create: `src/cardbi/ingestion/__init__.py`
- Create: `src/cardbi/ingestion/raw_manifest.py`
- Create: `src/cardbi/ingestion/raw_package.py`
- Create: `tests/unit/test_raw_manifest.py`
- Create: `docs/contracts/raw-package-v1.md`

**Interfaces:**
- Consumes: decoded `manifest.json` dictionaries.
- Produces: `RawManifestV1`, `RawPackagePaths`, and `BatchIdentity` immutable values.

- [ ] **Step 1: Write failing manifest tests**

Tests must exercise:

```python
from datetime import date, datetime, timezone

import pytest
from pydantic import ValidationError

from cardbi.ingestion.raw_manifest import RawManifestV1


def valid_manifest() -> dict[str, object]:
    return {
        "contract_version": 1,
        "run_id": "01K5N7PYN6H0W7M4G3N9C3D2AA",
        "source_resource_id": "resource-card-order-2",
        "source_name": "synthetic-card-order-2",
        "institution_id": "101590000109",
        "business_date": "2026-08-01",
        "extractor_type": "synthetic-test",
        "extractor_version": "1.0.0",
        "source_tool_version": "test-only",
        "started_at": "2026-08-01T01:00:00Z",
        "finished_at": "2026-08-01T01:01:00Z",
        "raw_row_count": 2,
        "data_file": "data.csv",
        "data_file_size": 256,
        "data_file_sha256": "a" * 64,
        "columns": ["交易时间", "系统流水号", "机构编号"],
        "status": "success",
        "safe_error_code": None,
        "attempt": 1,
        "source_node_id": "test-node",
        "classification": "sensitive",
    }


def test_manifest_accepts_contract_v1() -> None:
    model = RawManifestV1.model_validate(valid_manifest())
    assert model.business_date == date(2026, 8, 1)
    assert model.started_at.tzinfo == timezone.utc


def test_manifest_rejects_unknown_contract_version() -> None:
    payload = valid_manifest()
    payload["contract_version"] = 2
    with pytest.raises(ValidationError):
        RawManifestV1.model_validate(payload)


def test_manifest_rejects_non_hex_sha256() -> None:
    payload = valid_manifest()
    payload["data_file_sha256"] = "z" * 64
    with pytest.raises(ValidationError):
        RawManifestV1.model_validate(payload)


def test_manifest_rejects_finish_before_start() -> None:
    payload = valid_manifest()
    payload["finished_at"] = "2026-08-01T00:59:00Z"
    with pytest.raises(ValidationError):
        RawManifestV1.model_validate(payload)
```

- [ ] **Step 2: Run the tests and observe failure**

Run: `python -m pytest tests/unit/test_raw_manifest.py -v`

Expected: FAIL because the contract models do not exist.

- [ ] **Step 3: Implement the strict Pydantic contract**

`RawManifestV1` must use `ConfigDict(extra="forbid", frozen=True)`. Define `Literal[1]` for the contract version and constrained fields for positive attempt, non-negative row count, 64-character lowercase hexadecimal SHA-256, non-empty unique columns, UTC-aware timestamps, and the statuses `success` and `zero_rows`. The model must reject a finish time earlier than start time.

`BatchIdentity` must expose exactly:

```python
@dataclass(frozen=True, slots=True)
class BatchIdentity:
    source_resource_id: str
    institution_id: str
    business_date: date
```

`RawPackagePaths` must contain only paths beneath one package root: manifest, data, CLI result, digest, and COMPLETE marker.

- [ ] **Step 4: Document the wire contract**

`docs/contracts/raw-package-v1.md` must specify directory layout, required fields, accepted status values, UTF-8 CSV encoding, RFC 4180 quoting, SHA-256 lowercase hex, completion-marker ordering, immutable correction behavior, and a complete synthetic manifest example.

- [ ] **Step 5: Run task verification**

```powershell
python -m pytest tests/unit/test_raw_manifest.py -v
python -m ruff check src tests
python -m mypy src
```

Expected: pass.

- [ ] **Step 6: Commit**

```powershell
git add src/cardbi/ingestion tests/unit/test_raw_manifest.py docs/contracts/raw-package-v1.md
git commit -m "feat: define RAW package contract v1"
```

---

### Task 3: Fail-Closed RAW Package Verification

**Files:**
- Create: `src/cardbi/security/__init__.py`
- Create: `src/cardbi/security/safe_path.py`
- Create: `src/cardbi/ingestion/raw_verifier.py`
- Create: `tests/unit/test_safe_path.py`
- Create: `tests/contract/test_raw_package_contract.py`
- Create: `tests/fixtures/raw_package_v1/*`

**Interfaces:**
- Consumes: `verify_raw_package(package_root: Path, expected_version: int, max_bytes: int) -> VerifiedRawPackage`.
- Produces: immutable `VerifiedRawPackage` containing validated manifest, safe package paths, actual bytes, actual SHA-256, and parsed CSV row count.

- [ ] **Step 1: Write failing safe-path tests**

Cover normal relative names, absolute paths, `..`, alternate separators, symlink escape, and a resolved file outside package root. Every escape must raise `UnsafePackagePath` without echoing the full resolved path.

- [ ] **Step 2: Write failing contract tests**

Using a fixture builder that creates packages under `tmp_path`, cover:

1. valid package passes;
2. missing `COMPLETE` fails;
3. `../secret.csv` fails;
4. declared size differs from actual size;
5. hash differs after post-completion modification;
6. digest sidecar differs from manifest;
7. CSV header order differs from manifest;
8. parsed row count differs from manifest;
9. package exceeds `max_bytes`;
10. unknown manifest field fails;
11. zero-row package uses `zero_rows` and contains only the header;
12. zero rows with `success` fails.

- [ ] **Step 3: Observe expected failures**

```powershell
python -m pytest tests/unit/test_safe_path.py tests/contract/test_raw_package_contract.py -v
```

Expected: FAIL because verifier and safe-path implementation do not exist.

- [ ] **Step 4: Implement safe path resolution**

Resolve every manifest file against the resolved package root. Require a plain basename for contract v1 and reject symlinks for all contract files. Exception messages must use logical labels such as `data_file`, not the absolute path.

- [ ] **Step 5: Implement streaming validation in deterministic order**

Validate in this order:

```text
package root exists and is a directory
→ COMPLETE exists and is a regular non-symlink file
→ manifest exists and parses strictly
→ contract version equals configured version
→ all declared paths are safe
→ required files exist and are regular non-symlink files
→ actual size is within max and equals manifest
→ streaming SHA-256 equals manifest and sidecar
→ CSV is UTF-8 and header order equals manifest
→ parsed data-row count equals manifest
→ success/zero_rows status is internally consistent
```

Read the data file in bounded chunks for hashing and stream CSV rows; never load the whole file into memory.

- [ ] **Step 6: Add a committed synthetic fixture**

The fixture must use invented IDs, amounts and masked values such as `411111******1111`; its header may mirror the contract but no row may be copied from production. Generate and commit matching size/hash files.

- [ ] **Step 7: Run task verification**

```powershell
python -m pytest tests/unit/test_safe_path.py tests/contract/test_raw_package_contract.py -v
python -m ruff check src tests
python -m mypy src
```

Expected: pass.

- [ ] **Step 8: Commit**

```powershell
git add src/cardbi/security src/cardbi/ingestion tests/unit tests/contract tests/fixtures
git commit -m "feat: verify RAW packages fail closed"
```

---

### Task 4: Replaceable Source Extractor Interface

**Files:**
- Create: `src/cardbi/connector/__init__.py`
- Create: `src/cardbi/connector/models.py`
- Create: `src/cardbi/connector/source_extractor.py`
- Test: `tests/unit/test_source_extractor.py`

**Interfaces:**
- Consumes: `ExtractionRequest` with batch identity, stable `run_id`, attempt number and safe query parameters.
- Produces: `ExtractionResult` with status, relative package directory, raw row count, timing and safe error code.
- Produces protocol: `SourceExtractor.extract(request: ExtractionRequest) -> ExtractionResult`.

- [ ] **Step 1: Write failing interface tests**

Create a synthetic extractor in the test and prove:

```python
def test_extraction_request_separates_batch_identity_run_and_attempt() -> None:
    first = ExtractionRequest(..., run_id="run-a", attempt=1)
    retry = ExtractionRequest(..., run_id="run-a", attempt=2)
    separate_run = ExtractionRequest(..., run_id="run-b", attempt=1)

    assert first.batch_identity == retry.batch_identity == separate_run.batch_identity
    assert first.run_id == retry.run_id
    assert first.attempt != retry.attempt
    assert first.run_id != separate_run.run_id


def test_synthetic_extractor_satisfies_protocol() -> None:
    extractor: SourceExtractor = SyntheticExtractor()
    result = extractor.extract(request_fixture())
    assert result.status is ExtractionStatus.PACKAGED
```

Also verify that source parameters are an immutable mapping and IDs remain strings.

- [ ] **Step 2: Observe expected failure**

Run: `python -m pytest tests/unit/test_source_extractor.py -v`

Expected: FAIL because connector models do not exist.

- [ ] **Step 3: Implement value objects and protocol**

Use frozen, slotted dataclasses and a `typing.Protocol`. Do not import `subprocess`, SmartBI code, database clients or ingestion verifier into the protocol module. Define statuses `pending`, `running`, `extracted`, `packaged`, and `failed`; delivery and acknowledgement belong to the orchestration layer in a later round.

- [ ] **Step 4: Verify dependency direction**

Run:

```powershell
rg -n "subprocess|sqlalchemy|pymysql|fastapi" src/cardbi/connector/source_extractor.py
```

Expected: no matches.

- [ ] **Step 5: Run task verification and commit**

```powershell
python -m pytest tests/unit/test_source_extractor.py -v
python -m ruff check src tests
python -m mypy src
git add src/cardbi/connector tests/unit/test_source_extractor.py
git commit -m "feat: add replaceable source extractor contract"
```

---

### Task 5: Safe Observability Events

**Files:**
- Create: `src/cardbi/observability/__init__.py`
- Create: `src/cardbi/observability/safe_events.py`
- Test: `tests/unit/test_safe_events.py`

**Interfaces:**
- Consumes: manifest or extraction result plus safe aliases.
- Produces: `RawPackageEvent.as_dict() -> dict[str, str | int | None]` containing no full paths, query parameters, credentials, card values or authorization codes.

- [ ] **Step 1: Write failing redaction tests**

Tests must construct inputs containing a Windows absolute path, query parameter names, a masked card value, an authorization-like value and a DSN-like value. Assert none appears in serialized event output. The output may contain only `run_id`, safe source alias, institution alias, business date, stage, duration, counts and safe error code.

- [ ] **Step 2: Observe expected failure**

Run: `python -m pytest tests/unit/test_safe_events.py -v`

Expected: FAIL because safe event model does not exist.

- [ ] **Step 3: Implement allowlist-only event serialization**

Do not implement blacklist replacement. Construct output from an explicit allowlist so future input fields are not logged automatically. Reject newline/control characters in aliases and safe error codes.

- [ ] **Step 4: Run verification and commit**

```powershell
python -m pytest tests/unit/test_safe_events.py -v
python -m ruff check src tests
python -m mypy src
git add src/cardbi/observability tests/unit/test_safe_events.py
git commit -m "feat: add redacted ingestion events"
```

---

### Task 6: Architecture Decisions and Round-0 Acceptance

**Files:**
- Create: `docs/adr/0001-managed-extraction-and-raw-boundary.md`
- Modify: `docs/CardBI-数据源稳定化与可信发布架构方案.md`
- Modify: `docs/收单分析平台-当前可实施方案.md`

**Interfaces:**
- Consumes: tested contracts from Tasks 1–5.
- Produces: approved decision record, supersession markers and exact operational boundary for Round 1.

- [ ] **Step 1: Write ADR-0001**

The ADR must contain these explicit sections:

```text
Status: Proposed (change to Accepted only after user approval)
Context
Decision
Alternatives considered
Consequences
Security and privacy
Migration
Rollback
Impacted contracts
Acceptance evidence
```

Decision text must retain SmartBI CLI as the currently approved read-only source, place it behind `SourceExtractor`, make RAW Package Contract v1 the CardBI consumption boundary, prohibit personal-computer production acquisition, and require a separate ADR before changing source mode.

- [ ] **Step 2: Mark the old plan as superseded without deleting history**

Add a notice at the top of `docs/收单分析平台-当前可实施方案.md` stating that its PostgreSQL and direct-local-CLI architecture is superseded by `docs/CardBI-数据源稳定化与可信发布架构方案.md`. Do not rewrite or delete the historical content.

- [ ] **Step 3: Add implementation status to the new architecture document**

Add a short status block linking ADR-0001 and RAW Package Contract v1. State that official API, direct RMI and approved file delivery remain unapproved alternatives until separate ADRs are accepted.

- [ ] **Step 4: Run all quality gates**

```powershell
python -m pytest -v
python -m ruff format --check src tests
python -m ruff check src tests
python -m mypy src
rg -n "password|secret|token|authorization|411111|\.csv" src tests docs/adr docs/contracts
git status --short
```

Expected:

- all tests pass;
- formatter, linter and type checker pass;
- secret scan findings are reviewed: documentation words and the explicitly synthetic `411111******1111` fixture are acceptable; no credentials, production card values or production CSV are present;
- only intentional project files are tracked.

- [ ] **Step 5: Produce Round-0 acceptance evidence**

Report:

- exact Python and dependency versions;
- exact test, lint, format and type-check commands and results;
- contract tests covering hash, size, completion marker, schema, path escape and zero rows;
- confirmation that no SmartBI request and no MySQL connection occurred;
- list of files created or modified;
- remaining decisions: managed acquisition host, RAW storage, CLI renewal, production source owner and MySQL instance.

- [ ] **Step 6: Commit**

```powershell
git add docs src tests .gitignore .env.example pyproject.toml
git commit -m "docs: finalize managed extraction boundary"
```

---

## Round-0 Exit Criteria

Round 0 is complete only when all of the following are true:

1. ADR-0001 has been reviewed and accepted by the user.
2. RAW Package Contract v1 is documented and enforced by tests.
3. Invalid, incomplete, oversized, modified or path-escaping packages fail closed.
4. `SourceExtractor` has no dependency on SmartBI CLI implementation, MySQL, FastAPI or report code.
5. Synthetic offline tests pass on the workstation's Python 3.14 interpreter.
6. No real SmartBI query or MySQL connection was made.
7. No credentials, real card data or production CSV were committed.
8. The old PostgreSQL/direct-local-CLI plan is visibly marked as superseded.
9. The next round can implement either a CLI adapter or MySQL ingestion without changing RAW Contract v1.
