import json
from datetime import date, datetime, timedelta, timezone
import pytest
from backend.calendar import Criteria, OfflineCalendar, plan


def test_offline_windows_and_cache(tmp_path):
    criteria = Criteria(origin="TPE", destination="NRT", cabin="Any")
    now = datetime(2025, 1, 1, tzinfo=timezone.utc)
    data = dict(
        criteria=criteria.model_dump(),
        first_month="2024-12-01",
        observed_at=now.isoformat(),
        currency="TWD",
        verified=False,
        days=[
            dict(date="2024-12-31", status="price", price_minor=120000),
            dict(date="2025-01-01", status="sold_out"),
        ],
    )
    (tmp_path / "export.json").write_text(json.dumps(data))
    provider = OfflineCalendar(tmp_path, timedelta(days=1))
    provider.import_file("export.json")
    result = provider.query(criteria, date(2024, 12, 31), date(2025, 1, 2), now)
    assert [(d.status, d.price_minor) for d in result] == [
        ("price", 120000),
        ("sold_out", None),
        ("missing", None),
    ]
    assert (
        provider.query(
            criteria, date(2024, 12, 31), date(2024, 12, 31), now + timedelta(days=2)
        )[0].status
        == "stale"
    )
    assert plan(date(2024, 12, 31), date(2025, 3, 1)) == [
        date(2024, 12, 1),
        date(2025, 2, 1),
    ]
    with pytest.raises(ValueError):
        provider.import_file("../export.json")


def test_full_leap_window_reuse_and_network_guard(tmp_path, monkeypatch):
    import socket

    def forbidden(*args, **kwargs):
        pytest.fail("unexpected network request")

    monkeypatch.setattr(socket.socket, "connect", forbidden)
    now = datetime(2024, 3, 1, tzinfo=timezone.utc)
    criteria = Criteria(origin="TPE", destination="NRT")
    start = date(2024, 1, 1)
    days = [
        dict(
            date=(start + timedelta(days=i)).isoformat(),
            status="price",
            price_minor=10000 + i,
        )
        for i in range(60)
    ]
    payload = dict(
        criteria=criteria.model_dump(),
        first_month="2024-01-01",
        observed_at=now.isoformat(),
        currency="TWD",
        verified=False,
        days=days,
    )
    (tmp_path / "window.json").write_text(json.dumps(payload))
    provider = OfflineCalendar(tmp_path, timedelta(days=3))
    provider.import_file("window.json", now)
    # Removing the file demonstrates repeat queries are served by the imported cache.
    (tmp_path / "window.json").unlink()
    full = provider.query(criteria, start, date(2024, 2, 29), now)
    assert len(full) == 60 and full[-1].price_minor == 10059
    assert (
        provider.query(criteria, date(2024, 2, 15), date(2024, 2, 29), now) == full[45:]
    )
    assert (
        provider.query(Criteria(origin="TPE", destination="KIX"), start, start, now)[
            0
        ].status
        == "missing"
    )
    assert (
        provider.query(criteria, start, start, now + timedelta(days=4))[0].status
        == "stale"
    )
    assert plan(start, date(2024, 5, 1)) == [
        date(2024, 1, 1),
        date(2024, 3, 1),
        date(2024, 5, 1),
    ]


def test_multiple_windows_and_states(tmp_path):
    now = datetime(2024, 4, 1, tzinfo=timezone.utc)
    criteria = Criteria(origin="TPE", destination="NRT")
    provider = OfflineCalendar(tmp_path, timedelta(days=1))
    for month, days in [
        ("2024-01-01", [dict(date="2024-02-29", status="blank")]),
        (
            "2024-03-01",
            [
                dict(date="2024-03-01", status="not_loaded"),
                dict(date="2024-03-02", status="error"),
            ],
        ),
    ]:
        data = dict(
            criteria=criteria.model_dump(),
            first_month=month,
            observed_at=now.isoformat(),
            currency="TWD",
            verified=True,
            days=days,
        )
        (tmp_path / "window.json").write_text(json.dumps(data))
        provider.import_file("window.json", now)
    values = provider.query(criteria, date(2024, 2, 29), date(2024, 3, 3), now)
    assert [x.status for x in values] == ["blank", "not_loaded", "error", "missing"]
    assert all(x.price_minor is None for x in values)


@pytest.mark.parametrize(
    "changes",
    [
        {"verified": "false"},
        {"first_month": "2024-1-01"},
        {"days": [{"date": "2024-01-1", "status": "price", "price_minor": 1}]},
        {"days": [{"date": "2024-01-01", "status": "price", "price_minor": "100"}]},
        {"days": [{"date": "2024-01-01", "status": "price", "price_minor": 0}]},
        {"days": [{"date": "2024-01-01", "status": "sold_out", "price_minor": 100}]},
        {"criteria": {"origin": "TPE", "destination": "NRT", "adults": True}},
    ],
)
def test_reject_bad_exports(tmp_path, changes):
    from pydantic import ValidationError

    now = datetime(2024, 1, 2, tzinfo=timezone.utc)
    payload = dict(
        criteria={"origin": "TPE", "destination": "NRT"},
        first_month="2024-01-01",
        observed_at=now.isoformat(),
        currency="TWD",
        verified=False,
        days=[],
    )
    payload.update(changes)
    (tmp_path / "bad.json").write_text(json.dumps(payload))
    with pytest.raises(ValidationError):
        OfflineCalendar(tmp_path, timedelta(days=1)).import_file("bad.json", now)


def test_private_directory_and_special_files(tmp_path):
    import os

    provider = OfflineCalendar(tmp_path, timedelta(days=1))
    (tmp_path / "large.json").write_bytes(b"x" * 2_000_001)
    with pytest.raises(ValueError):
        provider.import_file("large.json")
    os.mkfifo(tmp_path / "fifo.json")
    with pytest.raises(ValueError):
        provider.import_file("fifo.json")
    tmp_path.chmod(0o755)
    with pytest.raises(ValueError):
        provider.import_file("large.json")
    tmp_path.chmod(0o700)
