from scripts.check_tracked_files import private_path


def test_private_checkout_paths():
    for path in (
        "credentials.py",
        "Config.JSON",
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
