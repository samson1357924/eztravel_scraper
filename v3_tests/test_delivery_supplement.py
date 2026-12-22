"""Offline recipient and freshness guards around optional delivery-time lookups."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from backend.alerts import deliver_due
from backend.channels import Channels
from v3_tests.test_channels import LINE
from v3_tests.test_scope_alerts import DAY, NOW, collect, setup


def prepare(tmp_path, policy="notify"):
    store, key, spec = setup(tmp_path, notify_first=True, target_price_minor=500000, enrichment=policy, alert_ttl_minutes=10)
    sender = Channels(tmp_path)
    sender.update("line", True, LINE)
    event, = collect(store, key, spec, 0, 408200, 300000, channels=sender.enabled_revisions())
    return store, key, sender, event["run_id"]


@pytest.mark.parametrize("policy", ["notify", "manual", "always", "never", None])
def test_optional_failure_cannot_block_eligible_delivery(tmp_path, monkeypatch, policy):
    store, key, sender, rid = prepare(tmp_path, policy)
    seen = []

    def supplement(task_id, run_id, day, *, guard):
        # A separate writer must be able to acquire SQLite during provider I/O.
        with store.engine.connect() as conn:
            conn.exec_driver_sql("BEGIN IMMEDIATE")
            conn.rollback()
        seen.append((task_id, run_id, day, guard()))
        raise OSError("private-marker")

    send = Mock(return_value=SimpleNamespace(line="sent"))
    monkeypatch.setattr("backend.channels.send_notification", send)
    delivery, = deliver_due(store, NOW, sender, supplement=supplement)
    assert seen == ([(key, rid, DAY, True)] if policy == "notify" else [])
    assert delivery["status"] == "sent" and len(store.list_events(key)) == 1
    send.assert_called_once()
    assert "private-marker" not in send.call_args.args[1]
    assert not deliver_due(store, NOW, sender, supplement=supplement)


@pytest.mark.parametrize("during", [True, False])
@pytest.mark.parametrize("reason", ["recipient_changed", "expired"])
def test_enrichment_gate_before_and_after_io(tmp_path, monkeypatch, during, reason):
    store, _, sender, _ = prepare(tmp_path)
    monkeypatch.setattr("backend.channels.send_notification", lambda *_a, **_kw: pytest.fail("unexpected send"))
    now = NOW

    def invalidate(*args, **kwargs):
        nonlocal now
        if reason == "recipient_changed":
            sender.update("line", True, dict(LINE, LINE_USER_ID="replacement"))
        else:
            now += timedelta(minutes=10)

    if not during:
        invalidate()
    supplement = Mock(side_effect=invalidate)
    result, = deliver_due(store, NOW, sender, clock=lambda: now, supplement=supplement)
    assert result["failure_reason"] == reason
    assert supplement.call_count == int(during)


def test_all_channels_show_evidence_for_correct_offer(tmp_path):
    from v3_tests.test_offer_telegram import collect as fare_round, NOW as observed

    store = fare_round(tmp_path, notify_baggage=True, channels=("line", "email", "telegram"), terms=[
        dict(condition_status="partial", baggage_evidence="detail", penalties_status="unavailable",
             baggage=[dict(segment=1, passenger="adult", check_in="無", carry_on="1件", combined_kg=7)]),
        dict(condition_status="unmatched", baggage_code=3),
        dict(condition_status="conflict", baggage_evidence="conflict"),
    ])
    sent = {}
    deliver_due(store, observed, lambda ch, text: sent.setdefault(ch, text) == text)
    assert set(sent) == {"line", "email", "telegram"}
    for channel, body in sent.items():
        assert "取得部分條件" in body and "航段 1 · 成人" in body
        assert "不含免費託運行李" in body and "不可退票" in body
        assert "手提與個人物品合計上限 7 kg" in body
        assert "供應商未提供可核對的補充條件" in body
        assert ("無法配對方案" in body) == (channel == "telegram")
        assert ("條件證據衝突" in body) == (channel == "telegram")
    assert "額度未確認" in sent["telegram"].split("#2")[1].split("#3")[0]


@pytest.mark.parametrize("status,label", [
    ("skipped", "已略過補查"), ("matched", "已核對方案"), ("failed", "補查失敗"),
    ("unavailable", "未取得可核對條件"),
])
def test_per_source_notification_conditions_not_taken_from_cheaper_companion(tmp_path, status, label):
    from v3_tests.test_offer_telegram import collect as fare_round, NOW as observed
    from backend.alerts import _winner_view, fare_view

    store = fare_round(tmp_path, terms=[
        dict(condition_status="failed"), dict(condition_status=status, baggage_code=1),
        dict(condition_status="matched"),
    ])
    event, = store.list_events(store.list_tasks()[0]["id"])
    event["payload"].update(source="EzTravel", price_minor=51000)
    stamp = datetime.fromisoformat(event["payload"]["observed_at"])
    event["payload"]["observed_at"] = stamp.astimezone(timezone(timedelta(hours=8))).isoformat()
    view = fare_view(event["payload"])
    body = _winner_view(store, event, observed, view).plain_text()
    unconfirmed = "託運未確認（清單代碼 1，僅供參考，請向供應商核對）"
    assert label in body and unconfirmed in body
    assert "不含免費託運行李" not in body
    event["payload"]["price_minor"] += 1
    mismatch = _winner_view(store, event, observed, view).plain_text()
    assert "無法核對本次報價" in mismatch and "退改條件未知 · 行李資訊未知" in mismatch
    assert label not in mismatch and unconfirmed not in mismatch


@pytest.mark.parametrize("checked,detail", [
    (dict(checked_baggage=False), "30公斤"),
    (dict(checked_baggage=True, baggage_kg=30), "不含免費託運行李"),
])
def test_conflicting_baggage_never_promises_a_checked_allowance(checked, detail):
    from backend.alerts import _condition_lines, _condition_summary
    from backend.conditions import merge_conditions

    offer = merge_conditions(
        dict(source="Ct", price_minor=100, **checked),
        dict(baggageFormats=[dict(segmentNo=1, passengerType="成人",
                                  checkIn={"text": detail}, carryOn={"text": "7公斤"})]),
        None, penalties_status="unavailable",
    )
    baggage, _, status = _condition_summary(offer)
    assert baggage == "行李資訊未知"
    assert "證據衝突" in status
    assert "手提 7KG" in "\n".join(_condition_lines(offer, True))


def test_displaced_source_cannot_borrow_top_three_conditions(tmp_path, monkeypatch):
    store, _, sender, _ = prepare(tmp_path)
    comparison = Mock(return_value={
        "covered_sources": ["Ct", "EzTravel"],
        "offers": [dict(source="EzTravel", price_minor=n, baggage_kg=23) for n in (1, 2, 3)],
    })
    monkeypatch.setattr("backend.alerts.comparison", comparison)
    send = Mock(return_value=SimpleNamespace(line="sent"))
    monkeypatch.setattr("backend.channels.send_notification", send)
    supplement = Mock()
    deliver_due(store, NOW, sender, supplement=supplement)
    supplement.assert_called_once()
    comparison.assert_called_once()
    body = send.call_args.args[1]
    assert "未列入同輪前三名" in body and "退改條件未知 · 行李資訊未知" in body
    assert "23 kg" not in body
