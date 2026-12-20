"""Offline release rehearsal, including failures before any checkout writes."""

import hashlib
import io
import json
from pathlib import Path
from shutil import copyfile
import subprocess
import sys
import tarfile

import pytest

from scripts import openssl_update as update


CURRENT = update.OPENSSL
NEW = f"4.1.{update.patch(CURRENT) + 1}"
STATUS = (
    "[GNUPG:] GOODSIG 123 Name\n"
    f"[GNUPG:] VALIDSIG {'A'*40} 2026-12-01 1 0 4 0 1 10 00 {update.PRIMARY}\n"
)


def release(version):
    return {"tag_name": "openssl-" + version, "draft": False, "prerelease": False}


@pytest.fixture
def upstream(monkeypatch):
    payload = io.BytesIO()
    with tarfile.open(fileobj=payload, mode="w:gz") as archive:
        content = (
            f"MAJOR=4\nMINOR=1\nPATCH={update.patch(NEW)}\n"
            "PRE_RELEASE_TAG=\nBUILD_METADATA=\n"
        ).encode()
        member = tarfile.TarInfo(f"openssl-{NEW}/VERSION.dat")
        member.size = len(content)
        archive.addfile(member, io.BytesIO(content))
    source = payload.getvalue()
    data = {
        "releases?per_page=100": json.dumps([
            release(CURRENT), release(NEW), release("5.0.0"), release("4.2.0"),
            release("4.1.100-beta1"), dict(release("4.1.102"), draft=True),
            dict(release("4.1.111"), prerelease=True),
        ]).encode(),
        "pubkeys.asc": b"keys",
        f"openssl-{NEW}.tar.gz": source,
        f"openssl-{NEW}.tar.gz.asc": b"signature",
        f"openssl-{NEW}.tar.gz.sha256": (
            f"{hashlib.sha256(source).hexdigest()} *openssl-{NEW}.tar.gz\n"
        ).encode(),
        "status": STATUS,
    }
    monkeypatch.setattr(update, "fetch", lambda url, *args: data[url.rsplit("/", 1)[1]])

    def gpg(args, **kwargs):
        assert args[0] == "gpg" and kwargs["check"]
        if "--import" in args:
            assert kwargs["input"] == b"keys"
        else:
            assert "--verify" in args
            assert Path(args[-2]).read_bytes() == b"signature"
        return subprocess.CompletedProcess(args, 0, stdout=data["status"].encode())

    monkeypatch.setattr(update.subprocess, "run", gpg)
    return data


def test_patch_rehearsal(tmp_path, monkeypatch):
    files = [
        "Dockerfile", "scripts/check_versions.py", "scripts/check_tracked_files.py",
        "scripts/smoke_compose.py", ".dockerignore", ".github/workflows/ci.yml",
        "frontend/.node-version", "frontend/package.json", "frontend/package-lock.json",
        "docs/deploy.md", "docs/release.md",
    ]
    for file in files:
        (tmp_path / file).parent.mkdir(parents=True, exist_ok=True)
        copyfile(update.ROOT / file, tmp_path / file)
    with monkeypatch.context() as mock:
        mock.setattr(update, "ROOT", tmp_path)
        mock.setattr(update, "latest", lambda: NEW)
        mock.setattr(update, "verify", lambda v: "c" * 64)
        assert update.run("check") == NEW
        assert NEW not in (tmp_path / "Dockerfile").read_text()
        assert update.run("apply") == NEW
    assert NEW in (tmp_path / "docs/deploy.md").read_text()
    assert NEW in (tmp_path / "docs/release.md").read_text()
    assert "c" * 64 in (tmp_path / "Dockerfile").read_text()
    subprocess.run([sys.executable, "scripts/check_versions.py"], cwd=tmp_path, check=True)


def test_discovery_verifies_only_new_stable_patch(upstream):
    assert update.run("check") == NEW
    upstream["releases?per_page=100"] = b"[]"
    with pytest.raises(ValueError, match="missing"):
        update.latest()


@pytest.mark.parametrize("version", ["4.2.0", "3.6.5", "4.1.0", CURRENT, "4.1.3-rc1"])
def test_no_downgrade_or_series_change(tmp_path, version):
    with pytest.raises(ValueError):
        update.prepare(tmp_path, version, "a" * 64)


@pytest.mark.parametrize("status", [
    "", STATUS.replace(update.PRIMARY, "A" * 40), STATUS.replace("10 00", "2 00"),
    STATUS + STATUS, STATUS + "[GNUPG:] KEYEXPIRED 1", STATUS + "[GNUPG:] REVKEYSIG 123",
])
def test_invalid_signatures_abort(upstream, status, tmp_path, monkeypatch):
    upstream["status"] = status
    monkeypatch.setattr(update, "ROOT", tmp_path)
    with pytest.raises(ValueError, match="signature"):
        update.run("apply")
    assert not list(tmp_path.iterdir())


def test_modified_tarball_aborts(upstream):
    upstream[f"openssl-{NEW}.tar.gz"] += b"tampered"
    with pytest.raises(ValueError, match="checksum"):
        update.run("check")


def test_changed_current_digest_aborts(upstream):
    upstream[f"openssl-{CURRENT}.tar.gz.sha256"] = (
        f"{'f'*64} *openssl-{CURRENT}.tar.gz\n".encode()
    )
    with pytest.raises(ValueError, match="pin"):
        update.run("verify")


def test_signed_archive_identity_matches_release(upstream):
    # A valid old archive + matching checksum and signature cannot be relabelled.
    original = f"openssl-{NEW}.tar.gz"
    target = f"4.1.{update.patch(NEW) + 1}"
    renamed = f"openssl-{target}.tar.gz"
    upstream[renamed] = upstream[original]
    upstream[renamed + ".asc"] = upstream[original + ".asc"]
    upstream[renamed + ".sha256"] = upstream[original + ".sha256"].replace(
        original.encode(), renamed.encode()
    )
    with pytest.raises(KeyError, match="VERSION.dat"):
        update.verify(target)


def test_discovery_credentials_are_scoped_to_release_api(monkeypatch):
    requests = []

    def open_request(request, timeout):
        requests.append(request)
        response = io.BytesIO(b"[]")
        response.url = request.full_url
        return response

    monkeypatch.setattr(update, "urlopen", open_request)
    monkeypatch.setenv("OPENSSL_RELEASES_TOKEN", "fixture")
    update.fetch(update.KEYS)
    update.fetch(update.RELEASES)
    update.fetch(update.RELEASES)
    assert [r.get_header("Authorization") for r in requests] == [None, "Bearer fixture", None]
    assert "Authorization" not in requests[1].headers  # No credentials on redirect.


@pytest.mark.parametrize("base,valid", [
    (CURRENT, True), ("4.1.0", True), (NEW, False), ("4.2.0", False),
])
def test_check_base(tmp_path, monkeypatch, base, valid):
    def git(*args):
        return subprocess.check_output(["git", *args], cwd=tmp_path, text=True).strip()

    git("init", "-b", "main")
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts/check_versions.py").write_text(
        f'OPENSSL = "{base}"\nraise RuntimeError("do not execute base code")\n'
    )
    git("add", "scripts/check_versions.py")
    git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-m", "base")
    monkeypatch.setattr(update, "ROOT", tmp_path)
    sha = git("rev-parse", "HEAD")
    if valid:
        assert update.check_base(sha) == CURRENT
    else:
        with pytest.raises(ValueError):
            update.check_base(sha)
    with pytest.raises(ValueError, match="commit SHA"):
        update.check_base("HEAD")
