"""Offline workflow contract. Do not dispatch Actions or invoke gh."""
from pathlib import Path
import re


WORKFLOW = (Path(__file__).parents[1] / ".github/workflows/daily-flight.yml").read_text()
UPSTREAM = ("github.ref == 'refs/heads/main' && github.repository == 'samson1357924/eztravel_scraper'"
            " && vars.DAILY_FLIGHT_ENABLED == 'true'")


def test_daily_probe_requires_explicit_upstream_opt_in():
    invalid, authorized = WORKFLOW.split("\n  authorize:\n")
    gate, remainder = authorized.split("\n  probe:\n")
    probe, report = remainder.split("\n  report:\n")
    assert "github.event_name == 'workflow_dispatch'" in invalid
    assert UPSTREAM.replace(" == ", " != ").replace(" && ", " || ") in invalid
    assert "exit 1" in invalid
    assert f"    if: {UPSTREAM}\n" in gate
    assert "permissions: {}" in gate
    assert '[[ "$GITHUB_REF" == refs/heads/main && "$ENABLED" == true ]]' in gate
    assert "needs: authorize" in probe
    check = '[[ "$GITHUB_REF" == refs/heads/main && "$ENABLED" == true ]] || exit 1'
    assert probe.index(check) < probe.index("actions/checkout") < probe.index("PROBE_STATE_TOKEN")
    assert "needs: [authorize, probe]" in report
    assert "environment:\n      name: daily-flight-state\n      deployment: false" in probe
    assert "environment:" not in report
    assert "issues: write" not in probe
    assert "PROBE_STATE_TOKEN" not in report
    assert "cancel-in-progress: false" in invalid


def test_failure_or_cancelled_reports_but_skipped_does_not():
    probe, report = WORKFLOW.split("\n  report:\n")
    assert ("    if: always() && needs.authorize.result == 'success' && (needs.probe.result == 'failure' || "
            f"needs.probe.result == 'cancelled') && {UPSTREAM}\n") in report
    assert "needs.probe.outputs.summary || 'workflow-error'" in report
    assert "needs.probe.outputs.attempt" in report
    assert "python3 -m scripts.daily_flight_report" in report
    budget = int(re.search(r"^    timeout-minutes: (\d+)$", probe, re.M)[1])
    limits = re.findall(r"^        timeout-minutes: (\d+)$", probe, re.M)
    assert len(limits) == 4 and sum(map(int, limits)) < budget
