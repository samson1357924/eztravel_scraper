"""Offline evidence states never infer entitlements or retry unidentified quotes."""

from unittest.mock import Mock

import pytest
from pydantic import ValidationError

from backend.conditions import merge_conditions
from backend.contracts import FareOffer
from backend.fare_matching import FareMatching, NO_REQUEST, REQUEST_FAILED
from v3_tests.test_conditions import OFFER
from v3_tests.test_fare_matching import collect, expanded, offer, route


@pytest.mark.parametrize("code", [0, 1, 3, 99])
@pytest.mark.parametrize("allowance", [None, "無免費託運行李", "30公斤", "1件每件20KG"])
def test_explicit_evidence_independent_of_code(code, allowance):
    terms = {"baggageFormats": [
        dict(segmentNo=1, passengerType="成人", checkIn={"weightPieceText": allowance}),
    ]}
    row = merge_conditions(dict(OFFER, baggage_code=code), terms, None, penalties_status="unavailable")
    if allowance is None:
        assert row["condition_status"] == row["baggage_evidence"] == "unavailable"
        assert "checked_baggage" not in row
    else:
        assert row["baggage_evidence"] == "detail"
        assert row["checked_baggage"] == (allowance != "無免費託運行李")
    assert row.get("baggage_kg") == (30 if allowance == "30公斤" else None)


def test_conflict_preserves_direct_evidence_and_scoped_bags():
    terms = {"baggageTag": "無免費託運行李", "baggageFormats": [
        dict(segmentNo=1, passengerType="成人", checkIn={"text": "30公斤"},
             carryOn={"text": "個人物品和手提行李的總重量不可超過7公斤"}),
        dict(segmentNo=1, passengerType="兒童", checkIn={"text": "無"}),
    ]}
    row = merge_conditions(OFFER, terms, None, penalties_status="unavailable")
    assert row["condition_status"] == row["baggage_evidence"] == "conflict"
    assert row["baggage_kg"] == 30 and row["baggage"][0]["combined_kg"] == 7
    assert row["baggage"][1]["check_in"] == "無"
    with pytest.raises(ValidationError):
        FareOffer.model_validate(dict(row, condition_status="private-marker"))


@pytest.mark.parametrize("reply,expected", [
    (NO_REQUEST, "skipped"), (REQUEST_FAILED, "failed"), (None, "unavailable"),
    ([], "unmatched"), ("changed", "unmatched"), ("matched", "partial"),
])
def test_compact_only_selected_routes_and_match_once(monkeypatch, reply, expected):
    match = FareMatching()
    item = offer(90)
    rows = {"Ct": collect(monkeypatch, match, "Ct", route("AB1", item),
                          route("AB2", offer(130)), route("AB3", offer(120)),
                          route("AB4", offer(150)))}
    match.compact(rows)
    assert len(match._tokens) == len(match._source_remarks) == 3
    if reply in ("changed", "matched"):
        reply = [expanded(dict(item, price=91 if reply == "changed" else 90))]
    post = Mock(side_effect=[reply, None, None, None])
    match.enrich(rows, post)
    first = rows["Ct"]["offers"][0]
    assert first["condition_status"] == expected
    if expected == "partial":
        assert first["penalties_status"] == "unavailable" and first["baggage_evidence"] == "tag"
    else:
        assert "checked_baggage" not in first
    persisted = first.copy()
    match.enrich(rows, post)
    assert first == persisted and not match._tokens


def test_compact_keeps_hidden_collisions(monkeypatch):
    match = FareMatching()
    item = offer(90)
    other = dict(offer(400), remarkId=item["remarkId"])
    rows = {"Ct": collect(monkeypatch, match, "Ct", route("AB1", item, offer(200), offer(300)),
                          route("AB2", other))}
    match.compact(rows)
    post = Mock(return_value=[expanded(item)])
    match.enrich(rows, post)
    assert post.call_count == 1
    assert rows["Ct"]["offers"][0]["penalties_status"] == "skipped"


@pytest.mark.parametrize("reverse", [True, False])
@pytest.mark.parametrize("other", ["無免費託運行李", "20KG", "private-marker", "30 KG"])
def test_reconcile_both_allowance_labels_on_same_segment(reverse, other):
    labels = ["30公斤", other]
    if reverse:
        labels.reverse()
    terms = {"baggageTag": "成人30KG", "baggageFormats": [
        dict(segmentNo=1, passengerType="成人", carryOn={"text": "7KG"},
             checkIn=dict(weightPieceText=labels[0], text=labels[1])),
    ]}
    row = merge_conditions(OFFER, terms, None, penalties_status="unavailable")
    assert row["baggage"][0]["carry_on"] == "7KG"
    if other in ("無免費託運行李", "20KG"):
        assert row["baggage_evidence"] == row["condition_status"] == "conflict"
        assert not row.keys() & {"checked_baggage", "baggage_kg"}
        assert "check_in" not in row["baggage"][0]
    else:
        assert row["baggage_evidence"] == "detail"
        assert row["baggage_kg"] == 30


@pytest.mark.parametrize("segments,expected", [([1, 2], 20), ([1, 99], None), ([1], None)])
def test_aggregate_requires_exact_leg_coverage(segments, expected):
    from v3_tests.test_itinerary_contract import LEG, NEXT, OFFER as base

    quote = dict(base, itinerary=dict(kind="connecting", legs=[LEG, NEXT]))
    terms = {"baggageFormats": [
        dict(segmentNo=n, passengerType="成人", checkIn={"text": "20KG"}) for n in segments
    ]}
    row = merge_conditions(quote, terms, None, penalties_status="unavailable")
    assert row.get("baggage_kg") == expected
    assert all(1 <= bag["segment"] <= 2 for bag in row["baggage"])
    assert ("checked_baggage" in row) == bool(expected)


@pytest.mark.parametrize("other", [None, 8])
@pytest.mark.parametrize("same_field", [True, False])
def test_combined_weight_disagreement_survives_grouping(other, same_field):
    def label(kg):
        return f"個人物品和手提行李的總重量不可超過{kg}公斤"

    item = dict(segmentNo=1, passengerType="成人", carryOn={"weightPieceText": label(7)})
    if same_field:
        item["personal"] = {"weightPieceText": label(9)}
    else:
        item["carryOn"]["text"] = label(9)
    penalties = None if other is None else {"baggageFormats": [
        dict(segmentNo=1, passengerType="成人", carryOn={"text": label(other)},
             checkIn={"text": "20KG"}),
    ]}
    row = merge_conditions(OFFER, {"baggageFormats": [item]}, penalties,
                           penalties_status="provided" if penalties else "unavailable")
    assert row["condition_status"] == "conflict"
    assert row["baggage_evidence"] == ("detail" if penalties else "unavailable")
    if penalties:
        assert row["baggage"] == [dict(segment=1, passenger="adult", check_in="20KG")]
    else:
        assert "baggage" not in row


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("label, conflict", [("1件", False), ("2件", True), ("1件每件30KG", True)])
def test_piece_evidence(reverse, label, conflict):
    labels = [label, "每人1件，每件20公斤。"]
    if reverse:
        labels.reverse()
    terms = {"baggageFormats": [dict(segmentNo=1, passengerType="成人",
                                    checkIn=dict(text=labels[0], weightPieceText=labels[1]))]}
    row = merge_conditions(OFFER, None, terms, penalties_status="provided")
    assert row["penalties_status"] == "unavailable"
    if conflict:
        assert row["condition_status"] == "conflict" and "baggage" not in row
    else:
        assert row["condition_status"] == "partial"
        assert row["baggage"][0]["check_in"] == "1件每件20KG"
    row = merge_conditions(OFFER, {"baggageTag": "成人30KG"}, terms, penalties_status="provided")
    assert row["condition_status"] == "conflict"
    if not conflict:
        assert row["baggage"][0]["check_in"] == "1件每件20KG"


def test_repeated_rule_counts_as_evidence():
    row = merge_conditions(dict(OFFER, refundable=False), None, {"refundTag": "不可退票"},
                           penalties_status="provided")
    assert row["condition_status"] == "matched"
    assert row["penalties_status"] == "provided"


def test_same_currency_is_not_confirmation_of_an_existing_fee():
    quote = dict(OFFER, change_fee_minor=1000, change_currency="TWD")
    row = merge_conditions(quote, None, {"rebookTag": "TWD20起"}, penalties_status="provided")
    assert row["penalties_status"] == "unavailable"


@pytest.mark.parametrize("limit, conflict", [("2件每件7KG", True), ("2件每件10KG", False),
                                              ("2件每件12KG", False), ("2件", False)])
def test_piece_cap_is_only_a_consistency_check(limit, conflict):
    terms = {"baggageFormats": [dict(segmentNo=1, passengerType="成人", checkIn={"text": limit})]}
    for tag in (None, {"baggageTag": "成人20KG"}):
        row = merge_conditions(OFFER, tag, terms, penalties_status="unavailable")
        assert (row["condition_status"] == "conflict") == (bool(tag) and conflict)
        assert row["baggage"][0]["check_in"] == limit
        assert "baggage_kg" not in row
    row = merge_conditions(dict(OFFER, checked_baggage=True, baggage_kg=20), None, terms,
                           penalties_status="unavailable")
    assert (row["condition_status"] == "conflict") == conflict
