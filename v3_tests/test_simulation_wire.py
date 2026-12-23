"""Amounts in the replay response must survive browser JSON parsing."""

from backend.dto import NotificationSimulationRow


def test_simulation_wire_amounts_preserve_cents():
    row = NotificationSimulationRow.model_validate(
        dict(
            run_id="example",
            finished_at="2026-01-01T00:00:00Z",
            source=None,
            departure_date=None,
            price_minor=2**53 + 1,
            baseline_minor=2**63 - 1,
            comparison_minor=2**53 + 3,
            hits=[],
            reasons=[],
            suppressed=[],
        )
    )
    wire = row.model_dump(mode="json")
    assert wire["price_minor"] == "9007199254740993"
    assert wire["baseline_minor"] == "9223372036854775807"
    assert wire["comparison_minor"] == "9007199254740995"
