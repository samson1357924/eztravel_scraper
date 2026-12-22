"""Offline delivery checks for the independent checked-baggage option."""

from unittest.mock import Mock

import pytest

from backend.alerts import _condition_summary, deliver_due
from v3_tests.test_offer_telegram import NOW, collect


@pytest.mark.parametrize("facts, expected", [
    (dict(baggage_code=1), "託運未確認（清單代碼 1，僅供參考，請向供應商核對）"),
    (dict(baggage_code=3), "託運未確認（清單代碼 3，僅供參考，請向供應商核對）"),
    (dict(baggage_code=0), "行李資訊未知"),
    (dict(baggage_code=9), "行李資訊未知"),
    ({}, "行李資訊未知"),
    (dict(baggage_code=3, checked_baggage=False), "不含免費託運行李"),
    (dict(baggage_code=1, baggage_kg=20), "含免費託運行李"),
    (dict(baggage_code=3, baggage_evidence="conflict"), "行李資訊未知"),
    (dict(baggage_code=True), "行李資訊未知"),
])
def test_default_exact_wording(facts, expected):
    assert _condition_summary(facts)[0] == expected


@pytest.mark.parametrize("enabled", [False, True])
def test_all_channels_with_scoped_allowances(tmp_path, enabled):
    store = collect(tmp_path, channels=["telegram", "line", "email"], notify_baggage=enabled, terms=[
        dict(baggage_code=1, checked_baggage=True, condition_status="partial", baggage_evidence="detail",
             baggage=[dict(segment=1, passenger="adult", check_in="1件每件23KG"),
                      dict(segment=2, passenger="child", check_in="20KG")]),
        dict(baggage_code=3, condition_status="unmatched"),
        dict(baggage_code=1, checked_baggage=None, baggage_kg=None),
    ])
    supplement = Mock()
    sent = {}
    deliver_due(store, NOW, lambda ch, text: sent.setdefault(ch, text) == text, supplement=supplement)
    assert set(sent) == {"telegram", "line", "email"}
    for body in sent.values():
        assert "不可退票" in body
        if enabled:
            assert "航段 1 · 成人 · 免費託運行李 1 件，每件 23 kg" in body
            assert "航段 2 · 兒童 · 免費託運行李 20 kg" in body
        else:
            assert "含免費託運行李" in body
            assert all(word not in body for word in ("kg", "1件", "1 件", "手提", "按旅客", "額度"))
    _, second = sent["telegram"].split("#2")
    other, last = second.split("#3")
    if enabled:
        assert supplement.call_count == 3
        assert "額度未確認" in other and "額度未確認" in last
        assert "kg" not in second
    else:
        supplement.assert_not_called()
        assert "託運未確認（清單代碼 3，僅供參考，請向供應商核對） ·" in other
        assert "託運未確認（清單代碼 1，僅供參考，請向供應商核對） ·" in last
        assert "含免費託運行李" not in second and "不含免費託運行李" not in second


@pytest.mark.parametrize("passenger", ["兒童", "嬰兒"])
@pytest.mark.parametrize("tag", [None, "成人20KG", "無免費託運行李"])
def test_scoped_allowance_independent_of_adult_summary(passenger, tag):
    from backend.alerts import _bag_lines
    from backend.conditions import merge_conditions

    offer = merge_conditions(
        dict(source="Ct", price_minor=100),
        dict(baggageTag=tag, baggageFormats=[
            dict(segmentNo=1, passengerType=passenger, checkIn={"text": "10公斤"}),
        ]), None, penalties_status="skipped",
    )
    assert offer["baggage_evidence"] == ("tag" if tag else "unavailable")
    assert _condition_summary(offer, True)[0].startswith("成人")
    for compact in (False, True):
        line, = _bag_lines(offer, compact=compact)
        assert f"航段 1 · {passenger} · 免費託運行李 10 kg" in line


@pytest.mark.parametrize("values, expected", [
    (["20KG", "30KG"], "含免費託運行李"),
    (["20KG", "無"], "行李資訊未知"),
    (["20KG"], "行李資訊未知"),
    (["20KG", "30KG"] * 4, "行李資訊未知"),
])
def test_inclusion_across_adult_segments(values, expected):
    offer = dict(
        itinerary={"legs": [{}, {}]}, baggage_code=3, condition_status="partial", baggage_evidence="detail",
        baggage=[dict(segment=i % 2 + 1, passenger="adult", sequence=i, check_in=value)
                 for i, value in enumerate(values)],
    )
    assert _condition_summary(offer)[0] == expected
    del offer["itinerary"]
    assert _condition_summary(offer)[0] == "行李資訊未知"


@pytest.mark.parametrize("weight", [20, 30])
def test_cabin_conflict_is_independent_of_checked_allowance(weight):
    from backend.alerts import _bag_lines
    from backend.conditions import merge_conditions

    def terms(cabin, checked):
        return dict(baggageFormats=[dict(segmentNo=1, passengerType="成人",
            carryOn={"text": f"{cabin}KG"}, checkIn={"text": f"{checked}KG"})])

    row = merge_conditions(dict(source="Ct", price_minor=100), terms(7, 20), terms(8, weight),
                           penalties_status="provided")
    assert row["condition_status"] == "conflict"
    lines = list(_bag_lines(row))
    if weight == 20:
        assert row["baggage_evidence"] == "detail"
        assert _condition_summary(row)[0] == "含免費託運行李"
        assert "按旅客" in _condition_summary(row, True)[0]
        assert "免費託運行李 20 kg" in lines[0] and "手提 未知" in lines[0]
    else:
        assert row["baggage_evidence"] == "conflict"
        assert _condition_summary(row)[0] == "行李資訊未知"
        assert "額度未確認" in _condition_summary(row, True)[0]
        assert not lines


@pytest.mark.parametrize("enabled", [False, True])
def test_displaced_winner_keeps_own_baggage_on_retry(tmp_path, enabled):
    from backend.alerts import evaluate_run
    from backend.contracts import TaskSpec
    from backend.store import Store, migrate
    from v3_tests.test_offer_telegram import DAY, MINUTE

    path = tmp_path / "db"
    migrate(path)
    store = Store(path)
    spec = TaskSpec(name="trip", origin="TPE", destination="NRT", start_date=DAY, end_date=DAY,
                    direct_only=True, notify_first=True, target_price_minor=52000, alert_ttl_minutes=10,
                    notify_baggage=enabled, best_fare=False)
    key = store.create_task(spec, NOW)["id"]
    rid = store.enqueue(key, NOW)["id"]
    store.claim(NOW)
    store.record_price(rid, DAY, "Ct", NOW - 9 * MINUTE, "price", 41000, offers=[
        dict(source="Ct", price_minor=n, baggage_code=1) for n in (41000, 42000, 43000)
    ])
    store.record_price(rid, DAY, "EzTravel", NOW, "price", 51000, offers=[
        dict(source="EzTravel", price_minor=51000, baggage_code=3)
    ])
    store.finish(rid, "succeeded", NOW, completed=2)
    evaluate_run(store, rid, NOW, ["telegram"])
    sent = []
    supplement = Mock()
    deliver_due(store, NOW, lambda _, text: sent.append(text) or False, supplement=supplement)
    deliver_due(store, NOW + MINUTE, lambda _, text: sent.append(text) or True, supplement=supplement)
    first, retry = [body for body in sent if "EzTravel" in body]
    summary = first.split("同輪最低方案")[0]
    expected = "額度未確認" if enabled else "託運未確認（清單代碼 3，僅供參考，請向供應商核對）"
    assert expected in summary and expected in retry
    assert "不含免費託運行李" not in summary and "含免費託運行李" not in summary
    assert "#3" in first and "Ct" not in retry
    assert supplement.call_count == (3 if enabled else 0)


def test_partial_conflict_preserves_uncontested_scopes_and_marks_conflict():
    from backend.alerts import _bag_lines
    from backend.conditions import merge_conditions

    row = merge_conditions(
        dict(source="Ct", price_minor=100),
        dict(
            baggageTag="無免費託運行李",
            baggageFormats=[
                dict(
                    segmentNo=1, passengerType="成人",
                    checkIn={"text": "30公斤"},
                    carryOn={"text": "7KG"},
                ),
                dict(
                    segmentNo=1, passengerType="兒童",
                    checkIn={"text": "10公斤"},
                    carryOn={"text": "5KG"},
                ),
            ],
        ),
        None,
        penalties_status="unavailable",
    )
    assert row["condition_status"] == row["baggage_evidence"] == "conflict"
    assert _condition_summary(row)[0] == "行李資訊未知"
    assert _condition_summary(row, True)[0] == "託運行李額度未確認（衝突／未知）"
    adult_line, child_line = list(_bag_lines(row))
    assert "衝突／未知" in adult_line and "30 kg" not in adult_line and "手提 7KG" in adult_line
    assert "免費託運行李 10 kg" in child_line and "衝突／未知" not in child_line

    # A conflicting child allowance keeps its uncontested cabin text while marking checked baggage conflicted.
    child_conflict = merge_conditions(
        dict(source="Ct", price_minor=100),
        dict(baggageFormats=[
            dict(segmentNo=1, passengerType="兒童", checkIn={"text": "10KG"}, carryOn={"text": "7KG"}),
            dict(segmentNo=1, passengerType="兒童", checkIn={"text": "20KG"}),
        ]),
        None,
        penalties_status="unavailable",
    )
    assert child_conflict["baggage_evidence"] == "conflict"
    line, = list(_bag_lines(child_conflict))
    assert "衝突／未知" in line and "10 kg" not in line and "20 kg" not in line and "手提 7KG" in line


def test_retry_respects_current_task_notify_baggage_turned_off(tmp_path):
    from backend.alerts import evaluate_run
    from backend.contracts import TaskSpec
    from backend.store import Store, migrate
    from v3_tests.test_offer_telegram import DAY, MINUTE

    path = tmp_path / "db"
    migrate(path)
    store = Store(path)
    spec = TaskSpec(
        name="trip", origin="TPE", destination="NRT", start_date=DAY, end_date=DAY,
        direct_only=True, notify_first=True, target_price_minor=52000, alert_ttl_minutes=10,
        enrichment="never", notify_baggage=True, best_fare=False, sources=("Ct",),
    )
    key = store.create_task(spec, NOW)["id"]
    rid = store.enqueue(key, NOW)["id"]
    store.claim(NOW)
    store.record_price(rid, DAY, "Ct", NOW, "price", 41000, offers=[
        dict(
            source="Ct", price_minor=41000, checked_baggage=True, baggage_kg=23,
            condition_status="partial", baggage_evidence="detail",
            baggage=[dict(segment=1, passenger="adult", check_in="1件每件23KG", carry_on="7KG")],
        ),
    ])
    store.finish(rid, "succeeded", NOW, completed=1)
    evaluate_run(store, rid, NOW, ["telegram"])
    sent = []
    supplement = Mock()
    deliver_due(store, NOW, lambda _, text: sent.append(text) or False, supplement=supplement)
    assert "航段 1 · 成人 · 免費託運行李 1 件，每件 23 kg" in sent[0]
    assert supplement.call_count == 1

    # Turn notify_baggage off while enrichment stays "never" before retry.
    updated = spec.model_copy(update={"notify_baggage": False})
    store.update_task(key, updated, 1, NOW + MINUTE)
    deliver_due(store, NOW + MINUTE, lambda _, text: sent.append(text) or True, supplement=supplement)
    assert supplement.call_count == 1
    retry = sent[1]
    assert "TWD 410.00" in retry and "含免費託運行李" in retry
    assert "航段 1 · 成人" not in retry and "23 kg" not in retry and "手提" not in retry

@pytest.mark.parametrize("policy", ["never", "always", "notify"])
def test_current_baggage_setting_applies_to_every_policy(tmp_path, policy):
    from backend.alerts import _effective_notify_baggage
    from backend.contracts import TaskSpec
    from backend.store import Store, migrate
    from v3_tests.test_offer_telegram import DAY

    path = tmp_path / "db"
    migrate(path)
    store = Store(path)
    spec = TaskSpec(name="trip", origin="TPE", destination="NRT", start_date=DAY,
                    end_date=DAY, enrichment=policy, notify_baggage=True)
    key = store.create_task(spec, NOW)["id"]
    assert _effective_notify_baggage(store, key, spec)
    store.update_task(key, spec.model_copy(update={"notify_baggage": False}), 1, NOW)
    assert not _effective_notify_baggage(store, key, spec)
    assert not _effective_notify_baggage(store, "missing", spec)
    broken = Mock()
    broken.engine.connect.side_effect = OSError("unavailable")
    assert not _effective_notify_baggage(broken, key, spec)
