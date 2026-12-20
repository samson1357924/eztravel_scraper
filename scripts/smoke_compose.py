"""Smoke-test an isolated local deployment without scheduling provider requests."""

import argparse
from datetime import datetime, timedelta, timezone
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import time
import sys


if __package__:
    from .check_versions import OPENSSL
else:
    from check_versions import OPENSSL


RUNTIME_CHECK = f"""
import _hashlib
import ctypes.util
from importlib.util import find_spec
import os
from pathlib import Path
import shutil
import sqlite3


def loaded_tls():
    return sorted(path for path in ctypes.util.dllist()
                  if os.path.basename(path).startswith(("libssl.so", "libcrypto.so")))


# Test _hashlib before ssl can supply a preloaded libcrypto.
assert loaded_tls() == ["/opt/openssl/lib/libcrypto.so.4"], loaded_tls()
import _ssl
import ssl
import requests

assert os.geteuid() != 0
assert ssl.OPENSSL_VERSION.split()[1] == {OPENSSL!r}, ssl.OPENSSL_VERSION
assert _ssl._OPENSSL_API_VERSION == ssl.OPENSSL_VERSION_INFO
assert loaded_tls() == ["/opt/openssl/lib/libcrypto.so.4", "/opt/openssl/lib/libssl.so.4"], loaded_tls()
for bundle in (None, requests.utils.DEFAULT_CA_BUNDLE_PATH):
    context = ssl.create_default_context(cafile=bundle)
    assert context.verify_mode == ssl.CERT_REQUIRED and context.check_hostname
    assert context.get_ca_certs()
for name in ("cc", "gcc", "make", "node", "npm", "npx", "ruff", "pytest"):
    assert not shutil.which(name), name
for name in ("pytest", "ruff", "httpx2", "pip"):
    assert find_spec(name) is None, name
data = Path("/data")
for path in (data, data / "monitor.sqlite3", data / "web-auth.sqlite3"):
    info = path.stat()
    assert info.st_uid == os.geteuid() and not info.st_mode & 0o077, path
with sqlite3.connect(data / "monitor.sqlite3") as db:
    assert db.execute("SELECT version_num FROM alembic_version").fetchone()
"""

TLS_CHECK = """
from http.server import BaseHTTPRequestHandler, HTTPServer
import ssl
import subprocess
from tempfile import TemporaryDirectory
from threading import Thread

import requests


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(204)
        self.end_headers()


with TemporaryDirectory(dir="/tmp") as tmp, HTTPServer(("127.0.0.1", 0), Handler) as server:
    cert, key = tmp + "/cert.pem", tmp + "/key.pem"
    subprocess.run([
        "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
        "-subj", "/CN=localhost", "-addext", "subjectAltName=DNS:localhost",
        "-keyout", key, "-out", cert,
    ], check=True, timeout=15, stderr=subprocess.PIPE)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, key)
    server.socket = context.wrap_socket(server.socket, server_side=True)
    Thread(target=server.serve_forever, daemon=True).start()
    try:
        with requests.Session() as session:
            session.trust_env = False
            assert session.verify is True
            for host, trust in (("localhost", True), ("127.0.0.1", cert), ("localhost", cert)):
                valid = host == "localhost" and trust == cert
                url = f"https://{host}:{server.server_port}/"
                try:
                    response = session.get(url, verify=trust, timeout=5, allow_redirects=False)
                except requests.exceptions.SSLError as exc:
                    if valid or "CERTIFICATE_VERIFY_FAILED" not in str(exc):
                        raise
                else:
                    assert valid and response.status_code == 204, host
    finally:
        server.shutdown()
"""



def check_http(ports, password, compose):
    # Direct connection only. Never use host proxy settings or follow redirects.
    # Model a single origin routed to either replica, including after recreation.
    host = f"127.0.0.1:{ports[0]}"
    headers = {"Host": host, "Origin": f"http://{host}"}

    def request(path, status=200, body=None, replica=0):
        conn = HTTPConnection("127.0.0.1", ports[replica], timeout=10)
        try:
            if body is None:
                conn.request("GET", path, headers=headers)
            else:
                conn.request(
                    "POST",
                    path,
                    json.dumps(body),
                    headers | {"Content-Type": "application/json"},
                )
            response = conn.getresponse()
            assert response.status == status, (path, response.status)
            cookie = response.getheader("Set-Cookie")
            if cookie:
                headers["Cookie"] = cookie.split(";")[0]
            return response.read()
        finally:
            conn.close()

    assert json.loads(request("/healthz")) == {"ok": True}
    assert json.loads(request("/readyz")) == {"ok": True}
    index = request("/").decode()
    assert request("/tasks/example").decode() == index
    bundle = re.search(r'src="(/assets/[^"]+\.js)"', index)
    assert bundle
    script = request(bundle[1])
    assert script and script != index.encode()
    assert "error" in json.loads(request("/api/v1/missing", 404))
    assert "error" in json.loads(request("/api/v1/tasks", 401))
    session = json.loads(request("/api/v1/login", body={"password": password}))
    assert session["csrf"] and json.loads(request("/api/v1/tasks")) == []
    # CLI reads the same store and masked channel state as the authenticated API.
    for name in ("events", "channels"):
        result = compose(
            "exec",
            "-T",
            "worker",
            "python",
            "-m",
            "backend.cli",
            "--data-dir",
            "/data",
            name,
            capture_output=True,
        )
        assert json.loads(result.stdout) == json.loads(request(f"/api/v1/{name}"))
    headers["X-CSRF-Token"] = session["csrf"]
    spec = {
        "name": "Compose persistence smoke",
        "origin": "TPE",
        "destination": "NRT",
        "enabled": False,
        "mode": "calendar",
        "rolling_days": 30,
        "sources": ["EzTravel"],
    }
    task = json.loads(request("/api/v1/tasks", body=spec))
    assert task["id"] and all(task["spec"][k] == v for k, v in spec.items())
    assert task["next_run_at"] is None

    def heartbeat():
        health = json.loads(request("/api/v1/health"))
        assert health["queue_depth"] == 0 and health["heartbeat_at"]
        assert health["live_enabled"] is False
        assert health["partial_warning_threshold"] == 0
        assert health["daily_demand"] == 0
        assert health["pending_deliveries"] == 0
        return health["heartbeat_at"]

    assert json.loads(request("/api/v1/session", replica=1)) == session
    scheduled, offline = check_scheduling(compose, request, spec)
    ports = web_ports(compose)
    before = heartbeat()
    logs = compose("logs", "--no-color", "--no-log-prefix", capture_output=True)
    output = logs.stdout + logs.stderr
    for secret in (password, headers["Cookie"].split("=", 1)[1], session["csrf"]):
        if secret in output:
            raise RuntimeError("Authentication secret found in service logs")
    records = [json.loads(line) for line in output.splitlines() if line.startswith("{")]
    assert sum(r.get("event") == "worker_started" for r in records) == 1
    imports = [r for r in records if r.get("event") == "calendar_import"]
    assert len(imports) == 2 and {r["run_id"] for r in imports} == {
        scheduled["id"],
        offline["id"],
    }
    assert all(
        r["http_requests"] == r["detail_queries"] == r["page_navigations"] == 0
        for r in imports
    )
    # Recreate both processes and rerun migration against the same named volume.
    compose("down")
    # The migration service has no network. Restore into a new private directory
    # and verify the task without starting a worker against restored data.
    compose(
        "run",
        "--rm",
        "--no-deps",
        "-T",
        "migrate",
        "python",
        "-c",
        """
from pathlib import Path
from tempfile import TemporaryDirectory
from backend.database import migrate
from backend.maintenance import backup_database, restore_database
from backend.store import Store
import json
import subprocess
import sys
with TemporaryDirectory(dir="/data") as tmp:
    saved = Path(tmp) / "backup.sqlite"
    restored = Path(tmp) / "monitor.sqlite3"
    backup_database(Path("/data/monitor.sqlite3"), saved)
    restore_database(saved, restored)
    migrate(restored)
    store = Store(restored)
    assert store.get_task(sys.argv[1])["spec"]["enabled"] is False
    assert {run["id"] for run in store.list_runs()} == set(sys.argv[2:])

    def inspect_copy(command, *options):
        result = subprocess.check_output(
            [sys.executable, "-m", "backend.maintenance", command, str(restored), *options]
        )
        return json.loads(result)

    status = inspect_copy("status")
    assert status["rows"]["runs"] == 2 and status["database_bytes"] > 0
    assert status["rows"]["price_observations"] == 2
    cutoff = "2020-01-01T00:00:00+00:00"
    preview = inspect_copy("retain", "--before", cutoff, "--runs-before", cutoff, "--dry-run")
    assert preview["dry_run"] and preview["observations"] == preview["runs"] == 0
    assert inspect_copy("status")["rows"] == status["rows"]
""",
        task["id"],
        scheduled["id"],
        offline["id"],
    )
    ports = start(compose)
    assert json.loads(request("/api/v1/session")) == session
    restored = json.loads(request(f"/api/v1/tasks/{task['id']}"))
    assert restored["id"] == task["id"] and restored["spec"] == task["spec"]
    assert restored["next_run_at"] is None
    deadline = time.monotonic() + 20
    while heartbeat() == before:
        if time.monotonic() >= deadline:
            raise RuntimeError("Worker heartbeat did not advance after restart")
        time.sleep(1)
    for replica in (0, 1):
        runs = json.loads(request("/api/v1/runs", replica=replica))
        assert len(runs) == 2 and {r["id"] for r in runs} == {
            scheduled["id"],
            offline["id"],
        }


def check_scheduling(compose, request, spec):
    def worker(*args, **kwargs):
        return compose(
            "exec", "-T", "worker", *args, capture_output=True, **kwargs
        ).stdout

    def cli(*args, **kwargs):
        return json.loads(
            worker(
                "python", "-m", "backend.cli", "--data-dir", "/data", *args, **kwargs
            )
        )

    def completed(task_id, read_runs):
        deadline = time.monotonic() + 30
        while True:
            runs = [r for r in read_runs() if r["task_id"] == task_id]
            if runs and runs[0]["finished_at"]:
                (run,) = runs
                assert run["trigger"] == "scheduled" and run["status"] == "succeeded"
                assert run["requests"] == 0 and run["completed"] == 1
                return run
            if time.monotonic() >= deadline:
                raise RuntimeError("No completed scheduled run")
            time.sleep(1)

    now = datetime.now(timezone.utc)
    day = now.date() + timedelta(days=2)
    export = {
        "criteria": {
            "origin": "TPE",
            "destination": "NRT",
            "journey": "oneway",
            "cabin": "Any",
            "adults": 1,
            "source": "EzTravel",
        },
        "first_month": day.replace(day=1).isoformat(),
        "observed_at": (now - timedelta(minutes=1)).isoformat(),
        "currency": "TWD",
        "verified": False,
        "days": [{"date": day.isoformat(), "status": "price", "price_minor": 120000}],
    }
    payload = json.dumps(export)
    preview = cli("import-calendar", input=payload)
    assert preview["action"] == "create" and not preview["committed"]
    imported = cli("import-calendar", "--confirm", preview["digest"], input=payload)
    assert imported["committed"] and imported["http_requests"] == 0
    assert cli("import-calendar", input=payload)["action"] == "unchanged"
    due = dict(
        spec,
        enabled=True,
        name="Two APIs",
        start_date=day.isoformat(),
        end_date=day.isoformat(),
    )
    del due["rolling_days"]
    task = json.loads(request("/api/v1/tasks", body=due, replica=1))
    scheduled = completed(task["id"], lambda: json.loads(request("/api/v1/runs")))

    status = json.loads(
        request(f"/api/v1/tasks/{task['id']}/calendar-status?version={task['version']}")
    )
    assert status["fresh_days"] == status["total_days"] == 1
    assert status["http_requests"] == 0 and status["source_requests"] is None

    # A second due task exists only after all API processes have stopped.
    compose("stop", "web")
    task = cli(
        "add", "--json", "/dev/stdin", input=json.dumps(dict(due, name="No API"))
    )
    offline = completed(task["id"], lambda: cli("status")["runs"])
    compose(
        "up",
        "-d",
        "--no-deps",
        "--no-build",
        "--scale",
        "web=2",
        "--wait",
        "--wait-timeout",
        "90",
        "web",
    )
    return scheduled, offline


def web_ports(compose):
    ports = []
    for index in ("1", "2"):
        address = compose(
            "port", "--index", index, "web", "8000", capture_output=True
        ).stdout.strip()
        host, port = address.split(":")
        assert host == "127.0.0.1" and int(port) > 0
        ports.append(int(port))
    assert ports[0] != ports[1]
    return ports


def run_probe(compose, service, code):
    # Exit status alone cannot distinguish completion from an early exit(0).
    code += '\nif __debug__:\n    print("probe completed")\n'
    result = compose(
        "exec", "-T", service, "python", "-c", code, capture_output=True, timeout=45
    )
    if result.stdout.strip() != "probe completed":
        raise RuntimeError(f"{service} probe did not finish with assertions enabled")


def start(compose):
    compose(
        "up", "-d", "--scale", "web=2", "--no-build", "--wait", "--wait-timeout", "90"
    )
    for service in ("web", "worker"):
        run_probe(compose, service, RUNTIME_CHECK)
    run_probe(compose, "worker", TLS_CHECK)
    other = compose(
        "exec",
        "-T",
        "worker",
        "python",
        "-m",
        "backend.worker",
        "--data-dir",
        "/data",
        "--once",
        check=False,
        capture_output=True,
    )
    assert other.returncode and "worker already running" in other.stderr, other.stderr
    return web_ports(compose)


def local_docker(env):
    """Pin every command, including cleanup, to a local Unix socket."""
    env = env.copy()
    if env.get("DOCKER_CONTEXT") or not env.get("DOCKER_HOST"):
        endpoint = subprocess.check_output(
            ["docker", "context", "inspect", "--format", "{{.Endpoints.docker.Host}}"],
            env=env,
            text=True,
            timeout=10,
        ).strip()
    else:
        endpoint = env["DOCKER_HOST"]
    if not endpoint.startswith("unix:///"):
        raise RuntimeError("smoke requires a local Docker Unix socket")
    env.pop("DOCKER_CONTEXT", None)
    env["DOCKER_HOST"] = endpoint
    if env.get("BUILDX_BUILDER") or env.get("BUILDKIT_HOST"):
        raise RuntimeError("smoke does not support an external builder override")
    version = subprocess.check_output(
        ["docker", "version", "--format", "{{.Server.Version}}"],
        env=env,
        text=True,
        timeout=10,
    ).strip()
    if not re.match(r"^[0-9]+[.]", version) or int(version.split(".")[0]) < 28:
        raise RuntimeError("smoke requires Docker Engine 28 or newer")
    return env


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--no-build", action="store_true", help="Reuse local MONITOR_IMAGE"
    )
    args = parser.parse_args()
    if not __debug__:
        parser.error("Run without Python optimization to enable assertions")
    if args.no_build and not os.environ.get("MONITOR_IMAGE"):
        parser.error("--no-build requires MONITOR_IMAGE")

    project = "smoke-" + secrets.token_hex(12)
    image = os.environ["MONITOR_IMAGE"] if args.no_build else project + ":local"
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("COMPOSE_", "MONITOR_", "EZTRAVEL_"))
    }
    env = local_docker(env)
    env.update(EZTRAVEL_ALLOW_LIVE="0", MONITOR_PORT="0", MONITOR_IMAGE=image)

    def compose(*args, check=True, **kwargs):
        return subprocess.run(
            [
                "docker",
                "compose",
                "--env-file",
                os.devnull,
                "-p",
                project,
                "-f",
                "compose.yaml",
                *args,
            ],
            cwd=Path(__file__).resolve().parents[1],
            env=env,
            text=True,
            check=check,
            **kwargs,
        )

    # Fail before changing a password or removing volumes if the deployment
    # ever starts using host state, external volumes or a shared image tag.
    config = json.loads(
        compose("config", "--format", "json", capture_output=True).stdout
    )
    volumes = config["volumes"]
    assert set(volumes) == {"data"}
    assert volumes["data"]["name"] == f"{project}_data"
    assert not volumes["data"].get("external") and not volumes["data"].get(
        "driver_opts"
    )
    assert set(config["services"]) == {"migrate", "web", "worker"}
    assert config["services"]["worker"]["environment"]["EZTRAVEL_ALLOW_LIVE"] == "0"
    assert set(config["services"]["worker"]["networks"]) == {"outbound"}
    assert set(config["services"]["web"]["networks"]) == {"frontend"}
    assert config["services"]["migrate"]["network_mode"] == "none"
    for name, service in config["services"].items():
        assert service["image"] == image
        assert service["logging"] == {
            "driver": "local",
            "options": {"max-size": "10m", "max-file": "3"},
        }
        mounts = service["volumes"]
        assert len(mounts) == 1 and mounts[0]["type"] == "volume"
        assert mounts[0]["source"] == "data" and mounts[0]["target"] == "/data"
        ports = service.get("ports", [])
        if name == "web":
            assert len(ports) == 1 and ports[0]["host_ip"] == "127.0.0.1"
            assert int(ports[0]["published"]) == 0 and ports[0]["target"] == 8000
        else:
            assert not ports

    if not args.no_build:
        compose("build", "web")
    try:
        password = secrets.token_urlsafe(32)
        compose(
            "run",
            "--rm",
            "--no-deps",
            "-T",
            "web",
            "python",
            "-m",
            "backend.auth",
            "--data-dir",
            "/data",
            "--password-stdin",
            input=password + "\n",
        )
        check_http(start(compose), password, compose)
    except Exception:
        compose("ps", "-a", check=False)
        raise
    finally:
        failed = sys.exc_info()[0] is not None
        down = compose("down", "--volumes", check=False)
        removed = (
            None
            if args.no_build
            else subprocess.run(["docker", "image", "rm", image], env=env, check=False)
        )
        if down.returncode or (removed and removed.returncode):
            print(f"Check local smoke cleanup for {project}", file=sys.stderr)
            if not failed:
                raise RuntimeError("smoke cleanup failed")
    print("Compose smoke passed")


if __name__ == "__main__":
    main()
