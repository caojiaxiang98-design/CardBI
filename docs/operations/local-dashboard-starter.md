# Prepared local dashboard starter

`ops/local-validation/start-dashboard.ps1` is an additional launcher for the approved
local nonformal instance. The existing `start-console.ps1` is preserved. This change
prepares launch code only; it does not establish that deployment or migration succeeded.
It changes no schema, metric, report chapter, API, application role, or runtime settings.

The launcher starts only `.venv/Scripts/cardbi-local-console.exe --dashboard`, with
actor `local-admin` and institution `100570000001`. The actual CLI binds one Web process
to `127.0.0.1:8091`, requires an interactive terminal, and displays its one-time bootstrap
code there. Do not redirect/capture output, use a transcript, or launch from a background
service. It never starts a Worker, scheduler, migration, backup, restore, or SmartBI CLI.

## Configuration required before the parent deployment can launch

Both files belong in `raw/local-validation/console-runtime/`, outside version control,
with restricted access for the deployment Windows identity and approved recovery
administrators. Both use Windows DPAPI `CurrentUser`, no optional entropy, encrypting
UTF-8 JSON bytes; decryption requires the matching Windows identity on this machine.

| File | Required content and validation |
| --- | --- |
| Existing `runtime.dpapi` | The loader selects only `CARDBI_LOCAL_CONTROL_DSN`, `CARDBI_LOCAL_READ_DSN`, and `CARDBI_LOCAL_STORAGE_ROOT`. It does not modify this file. |
| Separate new `dashboard-cursor.dpapi` | Exactly one JSON property: `CARDBI_DASHBOARD_CURSOR_KEY`, whose string is exactly 64 lowercase hexadecimal characters (32 random bytes). No Worker/profile configuration in this file. |

The existing DSNs must use `mysql+pymysql`, host `127.0.0.1`, port `3307`, schema
`cardbi_local_validation`, and the existing usernames `cardbi_local_control` and
`cardbi_local_read` respectively, with nonempty URL-encoded passwords and no query
parameters. The launcher pins this exact target; it does not provision or alter the
three existing database roles. Storage root must be the existing approved absolute
local storage root; the Python settings retain final path validation and derive
`reports` beneath it.

The parent deployment must provision the cursor file with a cryptographically secure
random 32-byte key, encode it as lowercase hex, build the single-property JSON in memory,
and write only DPAPI ciphertext. Do not pass secret values as command arguments, save a
plaintext JSON/.env file, paste them into terminal history, or print them. Retain the
same key across Web restarts; rotation invalidates existing cursors. This preparation
task neither creates this config nor reads/decrypts either deployment config file.

The parent also owns the restricted backup and isolated restore evidence, migration
`l02` through `l05` on the approved instance/schema, verification of the three existing
roles/grants, availability of the installed console executable, report storage access,
and an unoccupied port `8091`. Worker setup remains configuration only: do not start it
or initiate real collection. Without a running/qualified Worker or published dataset,
the Web must retain its real unavailable/degraded states.

## Later launch and rollback

After the parent completes the prerequisites, run in a dedicated interactive PowerShell
session without a profile, from the repository root:

```powershell
pwsh -NoProfile -File .\ops\local-validation\start-dashboard.ps1
```

The loader rejects missing files and an occupied port before decrypting configuration.
It validates config before changing the environment. For the native console lifetime,
all inherited `CARDBI_*` and `SMARTBI_*` variables are removed and only the four Web
settings are injected. On return/failure, the parent environment is restored and
temporary Web variables removed. DPAPI plaintext byte arrays are cleared in `finally`;
managed JSON strings can only have references released, so this is not a guarantee of
complete memory erasure. There are no plaintext files or secret-bearing log messages.
Failures expose only `LOCAL_DASHBOARD_START_FAILED`, including a nonzero CLI exit.

Stop the foreground Web with Ctrl+C. Returning to the old starter preserves its previous
console behavior; no automatic fallback, process termination, role changes, or database
downgrade is performed by this launcher.

## Verification scope

```powershell
.venv\Scripts\python.exe -m pytest tests/contract/test_dashboard_starter.py -q --basetemp=.tmp/dashboard-starter-tests
.venv\Scripts\python.exe -m ruff check tests/contract/test_dashboard_starter.py
```

Tests dot-source the launcher (which only defines functions) and replace file-presence,
port, DPAPI-read and console-launch boundaries with synthetic fixtures. They exercise
orchestration, role/schema/port/key rejection, missing prerequisites, error redaction and
environment restoration. They do not read real configuration, decrypt real secrets,
connect to MySQL, run the real application CLI, or verify a live Web deployment.
