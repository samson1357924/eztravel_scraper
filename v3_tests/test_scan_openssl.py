"""Offline advisory feed, SBOM and custom OpenSSL release gates."""

import io
import json

import pytest

from scripts import scan_openssl as scan


CVE = "CVE-2026-120665"
PAGE = f"""<html><h2 id="{CVE}">{CVE}</h2>
<div><span>Affected</span></div>
<ul>
<li>from 4.1.0 before 4.1.1 </li>
<li>from 4.0.0 before 4.0.4 </li>
</ul></html>"""


def test_advisory_numeric_boundaries():
    page = PAGE.replace("4.1.0", "4.1.2").replace("4.1.1", "4.1.10")
    for patch, affected in ((1, False), (2, True), (9, True), (10, False)):
        assert scan.advisories(page, f"4.1.{patch}")[CVE]["affected"] == affected


@pytest.mark.parametrize("page", [
    "<html></html>", PAGE[:-10], PAGE.replace("before", "through"),
    PAGE.replace("4.1.", "4.2."), PAGE.replace("4.0.", "4.1."),
    PAGE.replace("4.1.0", "4.1.1"), PAGE + PAGE, PAGE.replace("Affected", "Other"),
])
def test_unrecognized_ranges_fail_closed(page):
    with pytest.raises(ValueError):
        scan.advisories(page, "4.1.1")


@pytest.mark.parametrize("affected", [False, True])
def test_release_inventory_and_advisory_report(tmp_path, monkeypatch, affected):
    monkeypatch.setattr(scan, "OPENSSL", "4.1.0" if affected else "4.1.1")
    bom = tmp_path / "sbom.cdx.json"
    bom.write_text(json.dumps({
        "metadata": {"component": {"bom-ref": "image"}},
        "components": [{"name": "openssl", "bom-ref": "distro"}],
        "dependencies": [{"ref": "image", "dependsOn": ["distro"]}],
    }))

    def download(url, timeout):
        assert url == "https://openssl-library.org/news/vulnerabilities-4.1/"
        response = io.BytesIO(PAGE.encode())
        response.url = url
        response.status = 200
        return response

    monkeypatch.setattr(scan, "urlopen", download)
    if affected:
        with pytest.raises(SystemExit, match=CVE):
            scan.scan(tmp_path, scan.OPENSSL)
    else:
        scan.scan(tmp_path, scan.OPENSSL)
    report = json.loads((tmp_path / "openssl-scan.json").read_text())
    assert report["advisories"][CVE]["affected"] == affected
    data = json.loads(bom.read_text())
    ref = f"pkg:generic/openssl@{scan.OPENSSL}"
    assert data["dependencies"][0]["dependsOn"] == ["distro", ref]
    component = data["components"][1]
    assert component["bom-ref"] == ref
    assert component["externalReferences"][0]["hashes"][0]["content"] == scan.OPENSSL_SHA256


def test_unexpected_version_is_rejected():
    with pytest.raises(ValueError, match="Unexpected OpenSSL"):
        scan.inventory({}, "0.0.0")
