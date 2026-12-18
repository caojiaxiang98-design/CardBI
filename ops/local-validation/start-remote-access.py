"""Run an authenticated loopback gateway and a temporary HTTPS tunnel."""

import base64
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import secrets
import socket
import subprocess
import sys
import time
import urllib.request
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[2]
RUNTIME = ROOT / "raw/local-validation/remote-runtime"
RUNTIME.mkdir(parents=True, exist_ok=True)
AUTH = RUNTIME / "credentials.json"
GATEWAY = "http://127.0.0.1:8088"


def local_request(url, credential=None):
    headers = {}
    if credential:
        value = (credential["username"] + ":" + credential["password"]).encode("utf8")
        headers["Authorization"] = "Basic " + base64.b64encode(value).decode("ascii")
    return urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=10)


def protect(path):
    import csv
    import io

    record = subprocess.run(
        ["whoami", "/user", "/fo", "csv", "/nh"], capture_output=True, check=True
    )
    sid = next(csv.reader(io.StringIO(record.stdout.decode(errors="replace").strip())))[1]
    if not sid.startswith("S-1-"):
        raise ValueError("Cannot determine owner identity")
    result = subprocess.run(
        ["icacls", str(path), "/inheritance:r", "/grant:r", f"*{sid}:(F)", "*S-1-5-18:(F)"],
        capture_output=True,
    )
    if result.returncode:
        raise ValueError("Cannot restrict credentials to owner and SYSTEM")


if len(sys.argv) > 1 and sys.argv[1] == "gateway":
    credential = json.loads(AUTH.read_text("utf8"))
    os.environ["CARDBI_REMOTE_USERNAME"] = credential["username"]
    os.environ["CARDBI_REMOTE_PASSWORD"] = credential["password"]
    os.environ["CARDBI_REMOTE_STATIC_ROOT"] = str(ROOT / "frontend/dist")
    import uvicorn

    uvicorn.run(
        "cardbi.remote_gateway:create_app",
        factory=True,
        host="127.0.0.1",
        port=8088,
        access_log=False,
        proxy_headers=True,
        forwarded_allow_ips="127.0.0.1",
    )
else:
    with local_request("http://127.0.0.1:8092/health") as response:
        if response.status != 200:
            raise ValueError("Backend is not ready")
    if not (ROOT / "frontend/dist/index.html").is_file():
        raise ValueError("Frontend build is missing")
    if not AUTH.exists():
        with AUTH.open("x", encoding="utf8") as stream:
            json.dump(
                {"username": "cardbi-remote", "password": secrets.token_urlsafe(36)},
                stream,
                indent=2,
            )
        protect(AUTH)
    credential = json.loads(AUTH.read_text("utf8"))
    if not credential.get("username") or len(credential.get("password", "")) < 32:
        raise ValueError("Remote credentials are invalid")
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("CARDBI_", "TUNNEL_", "CLOUDFLARE_"))
    }
    env.update(
        PYTHONUTF8="1",
        PYTHONIOENCODING="utf8",
        PYTHONPATH=os.pathsep.join((str(ROOT / ".venv/Lib/site-packages"), str(ROOT / "src"))),
    )
    metadata = (
        json.loads((RUNTIME / "runtime.json").read_text("utf8"))
        if (RUNTIME / "runtime.json").exists()
        else {}
    )
    if "--tunnel-only" not in sys.argv:
        with socket.socket() as check:
            check.bind(("127.0.0.1", 8088))
        with (
            (RUNTIME / "gateway.stdout.log").open("ab") as stdout,
            (RUNTIME / "gateway.stderr.log").open("ab") as stderr,
        ):
            gateway = subprocess.Popen(
                [sys._base_executable, str(Path(__file__).resolve()), "gateway"],
                cwd=ROOT,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=stdout,
                stderr=stderr,
                creationflags=0x08000208,
            )
        metadata["gateway_pid"] = gateway.pid
        (RUNTIME / "runtime.json").write_text(json.dumps(metadata, indent=2), "utf8")
        deadline = time.monotonic() + 25
        while True:
            try:
                with local_request(GATEWAY + "/", credential) as response:
                    if response.status == 200:
                        break
            except Exception:
                if gateway.poll() is not None or time.monotonic() > deadline:
                    raise ValueError("Remote gateway failed; inspect local startup log") from None
                time.sleep(0.25)
    # Never publish before an actual unauthenticated rejection and authenticated success.
    try:
        with local_request(GATEWAY + "/"):
            raise ValueError("Remote gateway allowed unauthenticated access")
    except urllib.error.HTTPError as error:
        if error.code != 401:
            raise ValueError("Remote authentication check failed") from None
    with local_request(GATEWAY + "/api/collection/sources", credential) as response:
        if response.status != 200:
            raise ValueError("Protected API proxy is not ready")
    if "--gateway-only" in sys.argv:
        print("PROTECTED_GATEWAY_READY", GATEWAY)
        sys.exit(0)
    config = RUNTIME / "tunnel-config.yml"
    if not config.exists():
        config.write_text("loglevel: info\n", "utf8")
    prefix = RUNTIME / ("tunnel-" + uuid4().hex)
    args = [
        str(ROOT / "raw/tools/cloudflared/cloudflared.exe"),
        "tunnel",
        "--config",
        str(config),
        "--no-autoupdate",
        "--loglevel",
        "info",
        "--protocol",
        "http2",
        "--edge-ip-version",
        "4",
        "--metrics",
        "127.0.0.1:0",
        "--management-diagnostics=false",
        "--url",
        GATEWAY,
    ]
    with (
        prefix.with_suffix(".stdout.log").open("xb") as stdout,
        prefix.with_suffix(".stderr.log").open("xb") as stderr,
    ):
        tunnel = subprocess.Popen(
            args,
            cwd=ROOT,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=stdout,
            stderr=stderr,
            creationflags=0x08000208,
        )
    metadata.update(
        tunnel_pid=tunnel.pid,
        tunnel_log=str(prefix),
        started_at=datetime.now(timezone.utc).isoformat(),
    )
    deadline = time.monotonic() + 55
    url = None
    connected = False
    while time.monotonic() < deadline and tunnel.poll() is None:
        logs = prefix.with_suffix(".stdout.log").read_text(
            "utf8", errors="replace"
        ) + prefix.with_suffix(".stderr.log").read_text("utf8", errors="replace")
        match = re.search(r"https://[a-z0-9-]+\.trycloudflare\.com", logs)
        if match:
            url = match.group()
        connected = "Registered tunnel connection" in logs
        if url and connected:
            break
        time.sleep(0.3)
    if not url or not connected:
        tunnel.terminate()
        metadata["status"] = "connection_failed"
        (RUNTIME / "runtime.json").write_text(json.dumps(metadata, indent=2), "utf8")
        raise ValueError("Tunnel did not register; inspect local tunnel log")
    metadata.update(url=url, status="connected", gateway=GATEWAY)
    (RUNTIME / "runtime.json").write_text(json.dumps(metadata, indent=2), "utf8")
    print("REMOTE_HTTPS_READY", url)
