"""Check the support window and attest the versions in native build jobs."""

import argparse
from datetime import date, datetime, timezone
import json
from pathlib import Path
import re
import subprocess
import urllib.request

if __package__:
    from .check_versions import CPYTHON, OPENSSL
else:
    from check_versions import CPYTHON, OPENSSL

POLICY = "https://openssl-library.org/policies/releasestrat/"
EOL_NOTICE = "https://mirror.openssl-library.org/post/2026-11-01-eol34-36/"
# Self-built releases only. Rechecked against the upstream policy on 2026-12-21.
SUPPORT = {
    "3.6": (date(2026, 11, 1), EOL_NOTICE),
    "4.1": (date(2027, 11, 23), POLICY),
}
PLATFORMS = {"amd64": "x86_64", "arm64": "aarch64"}


def support(version, today):
    if not re.fullmatch(r"\d+\.\d+\.\d+", version):
        raise ValueError("invalid OpenSSL version")
    series = version.rsplit(".", 1)[0]
    if series not in SUPPORT:
        raise ValueError("unknown OpenSSL support window: verify upstream policy")
    cutoff, source = SUPPORT[series]
    if today >= cutoff:
        raise ValueError(f"OpenSSL {series} reached EOL {cutoff}: {source}")
    return (cutoff - today).days


def check_upstream(page):
    series = OPENSSL.rsplit(".", 1)[0]
    cutoff, _ = SUPPORT[series]
    dates = re.findall(rf"Version {re.escape(series)} will be supported until (\d{{4}}-\d{{2}}-\d{{2}})", page)
    if dates != [cutoff.isoformat()]:
        raise ValueError(f"unconfirmed OpenSSL {series} support date, review {POLICY}")


def check_index(index):
    platforms = {
        (p.get("os"), p.get("architecture"))
        for manifest in index["manifests"]
        if (p := manifest.get("platform"))
    }
    if not all(("linux", arch) in platforms for arch in PLATFORMS):
        raise ValueError("base image index lacks linux/amd64 or linux/arm64")


def check_runtime(data, arch, today):
    if data["machine"] != PLATFORMS[arch] or data["python"] != CPYTHON:
        raise ValueError(f"{arch}: unexpected runtime architecture or Python version")
    support(data["openssl"], today)
    if data["openssl"] != OPENSSL:
        raise ValueError(f"{arch}: unexpected OpenSSL version")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--upstream", action="store_true")
    parser.add_argument("--indexes", action="store_true")
    parser.add_argument("--image")
    parser.add_argument("--arch", choices=PLATFORMS)
    args = parser.parse_args()
    if bool(args.image) != bool(args.arch):
        parser.error("specify --image and --arch together")
    today = datetime.now(timezone.utc).date()
    remaining = support(OPENSSL, today)
    print(f"OpenSSL {OPENSSL}: {remaining} days to EOL")
    if remaining <= 90:
        print("::warning::OpenSSL support ends within 90 days. Schedule migration.")
    if args.upstream:
        with urllib.request.urlopen(POLICY, timeout=30) as response:
            check_upstream(response.read(1_000_000).decode())
        if remaining <= 90:
            raise ValueError("maintenance alert: assign OpenSSL migration before EOL")
    if args.indexes:
        dockerfile = Path(__file__).resolve().parents[1] / "Dockerfile"
        bases = set(re.findall(r"^FROM (\S+)", dockerfile.read_text(), re.M))
        if len(bases) != 2:
            raise ValueError("expected exactly two pinned bases")
        for base in sorted(bases):
            check_index(json.loads(subprocess.check_output(
                ["docker", "buildx", "imagetools", "inspect", "--raw", base], timeout=90
            )))
            print(f"{base}: linux/amd64 and linux/arm64")
    if args.image:
        code = (
            "import platform,ssl,json;print(json.dumps(dict(machine=platform.machine(),"
            "python=platform.python_version(),openssl=ssl.OPENSSL_VERSION.split()[1])))"
        )
        data = json.loads(subprocess.check_output([
            "docker", "run", "--rm", "--pull=never", "--network=none", "--read-only",
            "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
            "--entrypoint", "python", args.image, "-I", "-c", code,
        ], timeout=45))
        check_runtime(data, args.arch, today)
        print(json.dumps(data, sort_keys=True))


if __name__ == "__main__":
    main()
