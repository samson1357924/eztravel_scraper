"""Reject tracked private state and legacy build products without reading them."""

from pathlib import Path, PurePosixPath
import subprocess
import sys


def private_path(name: str) -> bool:
    path = PurePosixPath(name.casefold().rstrip("~"))
    if name in {
        "config.py.template",
        "config.json.template",
        "config.json.example",
    }:
        return False
    return (
        bool(
            {"__pycache__", "monitor-data", "monitor-backups"}.intersection(path.parts)
        )
        or ("calendar" in path.parts[:-1] and ".json" in path.name)
        or path.name.endswith((".pyc", ".pyo", ".pem", ".key"))
        or path.name.startswith(
            (
                "export.json",
                "monitor_password",
                "credentials.yaml",
                "credentials.yml",
                "config.py",
                "config.json",
                "credentials.py",
                "secrets.py",
                "credentials.json",
                "channels.json",
                "reports.json",
                "reports.current.json",
                ".request_ledger.json",
                ".scraper_state.json",
                ".scheduler_state.json",
                ".worker-alert.json",
                ".worker-partial-alert.json",
            )
        )
        or path.name.startswith((".env.", "id_rsa", "id_ed25519", "id_ecdsa", "id_dsa"))
        or path.name
        in {".env", ".envrc", "secrets.json", "secrets.yaml", "secrets.yml"}
        or any(
            suffix in path.suffixes
            for suffix in (
                ".pem",
                ".key",
                ".p12",
                ".pfx",
                ".pkcs12",
                ".har",
                ".xlsx",
                ".xlsm",
                ".xls",
                ".jks",
                ".keystore",
                ".ppk",
                ".ovpn",
                ".p8",
                ".log",
            )
        )
        or any(
            path.match(pattern) for pattern in ("*.sqlite*", "*.db", "*.db-*", "*.db.*")
        )
    )


def main():
    paths = subprocess.check_output(["git", "ls-files", "-z"]).split(b"\0")
    # Include forced additions of ignored backups. Ignore the maintainer's
    # personal global exclusions and .git/info/exclude for reproducible CI.
    ignored = set(
        subprocess.check_output(
            ["git", "ls-files", "-ci", "--exclude-per-directory=.gitignore", "-z"]
        ).split(b"\0")
    )
    count = sum(
        path in ignored or private_path(path.decode("utf-8", "surrogateescape"))
        for path in paths
        if path
    )
    if count:
        print(f"Found {count} private or generated tracked file(s).", file=sys.stderr)
        return 1
    # The build context is deny-by-default. Local-only files must never
    # become Docker inputs just because an exception was added for them.
    if b".dockerignore" in paths:
        tracked = set(paths)
        for line in Path(".dockerignore").read_bytes().splitlines():
            rule = line.strip()
            if rule.startswith(b"!") and rule[1:] not in tracked:
                print("Docker input is not a tracked file.", file=sys.stderr)
                return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
