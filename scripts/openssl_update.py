"""Verify pinned OpenSSL sources or prepare a same-series patch in a clean checkout."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tarfile
from tempfile import TemporaryDirectory
from urllib.request import Request, urlopen

if __package__:
    from .check_versions import OPENSSL, OPENSSL_SHA256, ROOT
else:
    from check_versions import OPENSSL, OPENSSL_SHA256, ROOT

# Official primary certificate fingerprint published at https://openssl-library.org/source/
PRIMARY = "B146647E45A7B33947AB226B2A2C87D161692D40"
KEYS = "https://openssl-library.org/source/pubkeys.asc"
RELEASES = "https://api.github.com/repos/openssl/openssl/releases?per_page=100"


def fetch(url, limit=2**20):
    request = Request(url)
    # Use the runner's API quota for discovery only. Never forward credentials
    # to a redirect, the key server, release assets or GPG subprocesses.
    if url == RELEASES and (token := os.environ.pop("OPENSSL_RELEASES_TOKEN", "")):
        request.add_unredirected_header("Authorization", f"Bearer {token}")
    with urlopen(request, timeout=90) as response:
        if not response.url.startswith("https://"):
            raise ValueError("insecure download")
        data = response.read(limit + 1)
    if not 0 < len(data) <= limit:
        raise ValueError("unexpected download size")
    return data


def patch(version):
    if not re.fullmatch(r"4\.1\.(0|[1-9][0-9]{0,5})", version):
        raise ValueError("review OpenSSL series manually")
    return int(version.split(".")[-1])


def check_base(sha):
    """Reject a superseded patch PR without executing code from the base."""
    if not sha or not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise ValueError("expected full base commit SHA")
    source = subprocess.check_output(
        ["git", "show", f"{sha}:scripts/check_versions.py"], text=True, cwd=ROOT,
    )
    [base] = re.findall(r'^OPENSSL = "([^"]+)"$', source, re.M)
    if patch(OPENSSL) < patch(base):
        raise ValueError(f"OpenSSL {OPENSSL} would downgrade base {base}")
    return OPENSSL


def latest():
    releases = json.loads(fetch(RELEASES, 8 << 20))
    versions = [
        item["tag_name"].removeprefix("openssl-")
        for item in releases
        if item["draft"] is False and item["prerelease"] is False
        and re.fullmatch(r"openssl-4\.1\.[0-9]+", item["tag_name"])
    ]
    if OPENSSL not in versions:
        raise ValueError("pinned OpenSSL release missing from recent releases")
    return max(versions, key=patch)


def verify_signature(folder, archive, signature):
    # Isolate the keyring, never consult local trust settings or fetch by signer ID.
    gpg = ["gpg", "--no-options", "--batch", "--homedir", str(folder), "--no-auto-key-retrieve"]
    subprocess.run([*gpg, "--import"], input=fetch(KEYS), check=True, timeout=30)
    sig = folder / "source.asc"
    sig.write_bytes(signature)
    result = subprocess.run(
        [*gpg, "--status-fd=1", "--verify", str(sig), str(archive)],
        check=True, stdout=subprocess.PIPE, timeout=60,
    )
    # The bundle also contains historical certificates. Accept only one valid
    # binary signature linked to our reviewed primary, including subkey rotations.
    records = [line.split() for line in result.stdout.splitlines() if line.startswith(b"[GNUPG:] ")]
    valid = [row for row in records if row[1] == b"VALIDSIG"]
    if (len(valid) != 1 or valid[0][-2:] != [b"00", PRIMARY.encode()]
            or valid[0][-3] not in {b"8", b"9", b"10"}
            or sum(row[1] == b"GOODSIG" for row in records) != 1
            or any(row[1] in {b"REVKEYSIG", b"EXPKEYSIG", b"EXPSIG", b"KEYEXPIRED",
                              b"SIGEXPIRED", b"BADSIG", b"ERRSIG"} for row in records)):
        raise ValueError("untrusted OpenSSL signature")


def verify(version):
    patch(version)
    name = f"openssl-{version}.tar.gz"
    url = f"https://github.com/openssl/openssl/releases/download/openssl-{version}/{name}"
    checksum = fetch(url + ".sha256", 512).decode("ascii").strip()
    match = re.fullmatch(r"([0-9a-f]{64}) [ *]" + re.escape(name), checksum)
    if not match:
        raise ValueError("invalid upstream SHA256 file")
    digest = match[1]
    if version == OPENSSL and digest != OPENSSL_SHA256:
        raise ValueError("upstream SHA256 differs from pin")
    with TemporaryDirectory() as tmp:
        folder = Path(tmp)
        archive = folder / name
        data = fetch(url, 100 << 20)
        if hashlib.sha256(data).hexdigest() != digest:
            raise ValueError("archive checksum mismatch")
        archive.write_bytes(data)
        verify_signature(folder, archive, fetch(url + ".asc", 65536))
        # Bind the verified contents to this release; the sidecar is not signed.
        with tarfile.open(archive, "r:gz") as tar:
            member = tar.getmember(f"openssl-{version}/VERSION.dat")
            if not member.isfile() or member.size > 4096:
                raise ValueError("invalid VERSION.dat")
            fields = tar.extractfile(member).read().decode("ascii").splitlines()
            expected = ["MAJOR=4", "MINOR=1", f"PATCH={patch(version)}", "PRE_RELEASE_TAG=", "BUILD_METADATA="]
            if fields[:5] != expected:
                raise ValueError("signed OpenSSL version mismatch")
    return digest


def prepare(root, version, digest):
    if patch(version) <= patch(OPENSSL):
        raise ValueError("expected newer OpenSSL patch")
    replacements = {
        "Dockerfile": [(OPENSSL_SHA256, digest, 1), (OPENSSL, version, 3)],
        "scripts/check_versions.py": [(OPENSSL_SHA256, digest, 1), (OPENSSL, version, 1)],
        "docs/deploy.md": [(f"應顯示 OpenSSL {OPENSSL}，", f"應顯示 OpenSSL {version}，", 1)],
        "docs/release.md": [(f"[OpenSSL {OPENSSL}]", f"[OpenSSL {version}]", 1),
                            (f"/tag/openssl-{OPENSSL})", f"/tag/openssl-{version})", 1)],
    }
    updates = {}
    for filename, changes in replacements.items():
        path = root / filename
        if path.is_symlink() or not path.resolve().is_relative_to(root.resolve()):
            raise ValueError(f"unsafe path: {filename}")
        text = path.read_text()
        for old, new, count in changes:
            if text.count(old) != count:
                raise ValueError(f"unexpected release markers in {filename}")
            text = text.replace(old, new)
        updates[path] = text
    return updates


def run(mode):
    candidate = OPENSSL if mode == "verify" else latest()
    digest = verify(candidate)
    if mode == "apply" and candidate != OPENSSL:
        for path, text in prepare(ROOT, candidate, digest).items():
            path.write_text(text)
    return candidate


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=["verify", "check", "apply", "check-base"])
    parser.add_argument("base_sha", nargs="?")
    args = parser.parse_args()
    if args.mode != "check-base" and args.base_sha is not None:
        parser.error("only check-base accepts a commit SHA")
    try:
        print(check_base(args.base_sha) if args.mode == "check-base" else run(args.mode))
    except (OSError, ValueError, KeyError, tarfile.TarError, subprocess.SubprocessError) as exc:
        sys.exit(f"OpenSSL verification failed: {exc}")
