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


def mock_feed(monkeypatch, *pages):
    responses = iter(pages)

    def download(url, timeout):
        assert url == "https://openssl-library.org/news/vulnerabilities-4.1/"
        response = io.BytesIO(next(responses).encode())
        response.url = url
        response.status = 200
        return response

    monkeypatch.setattr(scan, "urlopen", download)


def test_advisory_numeric_boundaries():
    page = PAGE.replace("4.1.0", "4.1.2").replace("4.1.1", "4.1.10")
    for patch, affected in ((1, False), (2, True), (9, True), (10, False)):
        assert scan.advisories(page, f"4.1.{patch}")[CVE]["affected"] == affected


@pytest.mark.parametrize("page", [
    "<html></html>", PAGE[:-10], PAGE.replace("before", "through"),
    PAGE.replace("CVE-2026", "CVE-２０２６"),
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

    mock_feed(monkeypatch, PAGE)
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


def test_inventory_conflicts_do_not_pass_as_retries():
    bom = {
        "metadata": {"component": {"bom-ref": "image"}},
        "components": [],
        "dependencies": [{"ref": "image", "dependsOn": []}],
    }
    scan.inventory(bom, scan.OPENSSL)
    bom["components"][0]["externalReferences"][0]["hashes"][0]["content"] = "bad"
    with pytest.raises(ValueError, match="Conflicting"):
        scan.inventory(bom, scan.OPENSSL)


def test_retry_after_feed_failure_preserves_a_single_component(tmp_path, monkeypatch):
    bom = tmp_path / "sbom.cdx.json"
    bom.write_text(json.dumps({
        "metadata": {"component": {"bom-ref": "image"}},
        "components": [],
        "dependencies": [{"ref": "image", "dependsOn": []}],
    }))
    report = tmp_path / "openssl-scan.json"
    report.write_text("stale")

    mock_feed(monkeypatch, "<html>", PAGE)
    monkeypatch.setattr(scan, "OPENSSL", "4.1.1")
    with pytest.raises(ValueError, match="malformed"):
        scan.scan(tmp_path, scan.OPENSSL)
    assert not report.exists()
    scan.scan(tmp_path, scan.OPENSSL)
    assert json.loads(report.read_text())["version"] == "4.1.1"
    inventory = json.loads(bom.read_text())
    assert len(inventory["components"]) == 1
    assert inventory["dependencies"][0]["dependsOn"] == ["pkg:generic/openssl@4.1.1"]


def test_maintenance_reports_sorted_affected_ids_before_exit(tmp_path, monkeypatch):
    output = tmp_path / "output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    earlier = "CVE-2025-98765"
    page = PAGE.removesuffix("</html>") + PAGE.replace(CVE, earlier).removeprefix("<html>")

    mock_feed(monkeypatch, page, page)
    with pytest.raises(SystemExit, match=CVE):
        scan.check_advisories("4.1.0")
    assert output.read_text() == f"affected={earlier},{CVE}\n"
    scan.check_advisories("4.1.1")
    assert output.read_text().endswith("\naffected=\n")


def test_oversize_feed_cannot_pass_as_complete_page(monkeypatch):
    mock_feed(monkeypatch, PAGE.ljust(8 * 1024 * 1024) + "x")
    with pytest.raises(ValueError, match="Oversized"):
        scan.check_advisories("4.1.1")
