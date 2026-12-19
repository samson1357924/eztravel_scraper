from scripts.check_tracked_files import private_path


def test_private_checkout_paths():
    for path in (
        "credentials.py",
        "backend/Secrets.py",
        "Config.JSON",
        "Config.json.example~",
        "backup/Credentials.YAML",
        "data/CALENDAR/Trip.JSON",
        "EXPORT.JSON.bak",
        "monitor_password~",
        "local/config.py.bak",
        "backend/__pycache__/x.pyc",
        ".env",
        "tmp/channels.json",
        "dev/monitor.sqlite3-wal",
        "web-auth.sqlite3",
        "monitor-backups/photo",
        "monitor-data/calendar/month.json",
        "cache/file.db.bak",
    ):
        assert private_path(path), path
    for path in (
        "config.py.template",
        "docs/openapi.json",
        "backend/database.py",
        "frontend/package-lock.json",
    ):
        assert not private_path(path), path


def test_deployment_inputs():
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    included = set((root / ".dockerignore").read_text().splitlines())
    for name in ("backend", "migrations"):
        for path in (root / name).rglob("*.py"):
            assert "!" + path.relative_to(root).as_posix() in included
    for name in (
        ".env.local",
        ".env.production",
        "id_ed25519",
        "a.pem.bak",
        "b.pfx",
        "schedule.log.2",
    ):
        assert private_path(name)


def test_smoke_pins_local_engine(monkeypatch):
    import pytest
    from scripts import smoke_compose

    def inspect(args, **kwargs):
        if "context" in args:
            return (
                "ssh://other"
                if kwargs["env"].get("DOCKER_CONTEXT")
                else "unix:///var/run/docker.sock"
            )
        return "27.5" if kwargs["env"].get("OLD") else "28.0.1"

    monkeypatch.setattr(smoke_compose.subprocess, "check_output", inspect)
    for env in (
        {"DOCKER_HOST": "tcp://other"},
        {"DOCKER_CONTEXT": "other"},
        {"OLD": "1"},
        {"BUILDX_BUILDER": "remote"},
    ):
        with pytest.raises(RuntimeError):
            smoke_compose.local_docker(env)
    assert (
        smoke_compose.local_docker({})["DOCKER_HOST"] == "unix:///var/run/docker.sock"
    )


def test_force_added_private_files_are_rejected(tmp_path, monkeypatch, capsys):
    from pathlib import Path
    import shutil
    import subprocess

    from scripts.check_tracked_files import main

    shutil.copy(Path(__file__).resolve().parents[1] / ".gitignore", tmp_path)
    monkeypatch.chdir(tmp_path)
    subprocess.run(["git", "init", "-q"], check=True)
    names = [
        "trip.xlsx",
        "calendar/trip.json",
        "export.json",
        "monitor_password",
        "record.har.gz",
        "prices.db~",
        "monitor.sqlite.bak",
        "service-account-key.json",
        "credentials.yml.old",
        "config_backup.tmp",
    ]
    for name in names:
        Path(name).parent.mkdir(exist_ok=True)
        Path(name).touch()
    subprocess.run(["git", "add", "."], check=True)
    assert main() == 0
    subprocess.run(["git", "add", "-f", "--", *names], check=True)
    assert main() == 1
    assert (
        capsys.readouterr().err
        == f"Found {len(names)} private or generated tracked file(s).\n"
    )


def test_offline_migration_check(tmp_path, capsys):
    import json
    from pathlib import Path
    import pytest
    from scripts.check_cli_config import check

    (tmp_path / "config.py").write_text("raise RuntimeError('legacy executed')")
    path = tmp_path / "config.json"
    with pytest.raises(SystemExit):
        check(tmp_path)
    example = Path(__file__).resolve().parents[1] / "config.json.example"
    path.write_bytes(example.read_bytes())
    path.chmod(0o600)
    with pytest.raises(SystemExit):
        check(tmp_path)
    data = json.loads(path.read_bytes())
    data.update(START_DATE="2030-01-10", END_DATE="2030-01-12")
    path.write_text(json.dumps(data))
    check(tmp_path)
    assert "TPE" not in capsys.readouterr().out
    path.chmod(0o644)
    with pytest.raises(SystemExit):
        check(tmp_path)



def test_context_cannot_include_local_only_module(tmp_path, monkeypatch):
    import subprocess

    from scripts.check_tracked_files import main

    monkeypatch.chdir(tmp_path)
    subprocess.run(["git", "init", "-q"], check=True)
    (tmp_path / ".dockerignore").write_text("**\n!local.py\n")
    (tmp_path / "local.py").touch()
    subprocess.run(["git", "add", ".dockerignore"], check=True)
    assert main() == 1
    subprocess.run(["git", "add", "local.py"], check=True)
    assert main() == 0
