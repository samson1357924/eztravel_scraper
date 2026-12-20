"""Supplement Trivy's distro inventory with the separately built OpenSSL."""

from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import sys
from urllib.request import urlopen

if __package__:
    from .check_versions import OPENSSL, OPENSSL_SHA256
else:
    from check_versions import OPENSSL, OPENSSL_SHA256


def inventory(bom, version):
    if version != OPENSSL:
        raise ValueError("Unexpected OpenSSL in release image")
    ref = f"pkg:generic/openssl@{version}"
    root = bom["metadata"]["component"]["bom-ref"]
    [image] = [d for d in bom["dependencies"] if d["ref"] == root]
    component = {
        "type": "library", "name": "openssl", "version": version, "purl": ref,
        "bom-ref": ref,
        "properties": [{"name": "eztravel:install-path", "value": "/opt/openssl/lib"}],
        "externalReferences": [{
            "type": "distribution",
            "url": f"https://github.com/openssl/openssl/releases/download/openssl-{version}/openssl-{version}.tar.gz",
            "hashes": [{"alg": "SHA-256", "content": OPENSSL_SHA256}],
        }],
    }
    existing = [c for c in bom["components"] if c["bom-ref"] == ref]
    links = image["dependsOn"].count(ref)
    if existing == [component] and links == 1:
        return  # Retry after an advisory failure with the same SBOM.
    if existing or links:
        raise ValueError("Conflicting OpenSSL reference")
    bom["components"].append(component)
    image["dependsOn"].append(ref)


def advisories(page, version):
    """Accept only the upstream series page's explicit half-open ranges."""
    series, patch = version.rsplit(".", 1)
    prefix = re.escape(series)
    sections = re.split(r'<h2 id="(CVE-[0-9]{4}-[0-9]+)">', page)
    total = len(sections) // 2
    if (
        not total or page.count(">Affected</span>") != total
        or page.count("<h2") != total or not page.rstrip().endswith("</html>")
    ):
        raise ValueError("Missing or malformed OpenSSL advisory index")
    results = {}
    for cve, body in zip(sections[1::2], sections[2::2]):
        block = re.search(r">Affected</span>.*?<ul>(.*?)</ul>", body, re.S)
        if not block or cve in results:
            raise ValueError(f"Invalid advisory {cve}")
        rows = [line for line in block[1].splitlines() if series + "." in line]
        if len(rows) != 1:
            raise ValueError(f"Ambiguous affected ranges for {cve}")
        match = re.fullmatch(
            rf"\s*<li>from {prefix}\.(\d+) before {prefix}\.(\d+)\s*</li>\s*", rows[0]
        )
        if not match or int(match[1]) >= int(match[2]):
            raise ValueError(f"Review upstream affected ranges for {cve}")
        results[cve] = {
            "from": f"{series}.{match[1]}",
            "before": f"{series}.{match[2]}",
            "affected": int(match[1]) <= int(patch) < int(match[2]),
        }
    return results


def scan(reports, version):
    (reports / "openssl-scan.json").unlink(missing_ok=True)
    path = reports / "sbom.cdx.json"
    bom = json.loads(path.read_text())
    inventory(bom, version)
    path.write_text(json.dumps(bom, indent=2) + "\n")
    check_advisories(version, reports)


def check_advisories(version, reports=None):
    url = f"https://openssl-library.org/news/vulnerabilities-{version.rsplit('.', 1)[0]}/"
    with urlopen(url, timeout=30) as response:
        if response.url != url or response.status != 200:
            raise ValueError("Unexpected OpenSSL advisory response")
        limit = 8 * 1024 * 1024
        raw = response.read(limit + 1)
        if len(raw) > limit:
            raise ValueError("Oversized OpenSSL advisory response")
    results = advisories(raw.decode(), version)
    report = {
        "version": version, "source": url, "source_sha256": hashlib.sha256(raw).hexdigest(),
        "checked_at": datetime.now(timezone.utc).isoformat(), "advisories": results,
    }
    if reports is not None:
        (reports / "openssl-scan.json").write_text(json.dumps(report, indent=2) + "\n")
    affected = sorted(name for name, facts in results.items() if facts["affected"])
    if reports is None and (output := os.getenv("GITHUB_OUTPUT")):
        with open(output, "a", encoding="utf-8") as stream:
            print("affected=" + ",".join(affected), file=stream)
    print(f"OpenSSL {version}: checked {len(results)} upstream advisories")
    if affected:
        raise SystemExit(f"OpenSSL update required: {', '.join(affected)}")


if __name__ == "__main__":
    if sys.argv[1:] == ["--advisories"]:
        check_advisories(OPENSSL)
    else:
        scan(Path(sys.argv[1]), sys.argv[2])
