"""Synthetic, offline conditions. No credentials or provider-issued handles."""

import json

import pytest
from pydantic import ValidationError

from backend.conditions import merge_conditions
from backend.contracts import FareOffer

OFFER = dict(price_minor=312300, source="Ct", baggage_code=3)


def test_tag_only_and_null_details():
    prices = dict(baggageTag="無免費託運行李", refundTag="不可退票", rebookTag="", rebookFlag=2)
    assert merge_conditions(OFFER, prices, None) == {
        **OFFER, "checked_baggage": False, "refundable": False,
    }
    prices = dict(baggageTag="行李每成人20KG", refundTag=None, refundFlag=0)
    detail = dict(baggageFormats=None, rebookTag="更改費TWD 1,234起", refundTag="不可退票")
    result = merge_conditions(OFFER, prices, detail)
    assert result == {
        **OFFER, "checked_baggage": True, "baggage_kg": 20, "refundable": False,
        "change_tag": "TWD1234起", "change_fee_minor": 123400, "change_currency": "TWD",
    }
    assert merge_conditions(result, None, None) == result


def test_bags_by_traveler_and_segment():
    terms = {"baggageFormats": [
        dict(segmentNo=1, passengerType="成人", sequenceNo=None,
             checkIn={"weightPieceText": "20 KG"}, carryOn={"text": "7公斤"},
             personal={"weightPieceText": "1件"}),
        dict(segmentNo=1, passengerType="CHD", checkIn={"weightPieceText": "10KG"}),
        dict(segmentNo=2, passengerType="ADT", checkIn={"weightPieceText": "1件每件23KG"}),
    ]}
    result = merge_conditions(OFFER, terms, None)
    assert result["baggage"] == [
        dict(segment=1, passenger="adult", check_in="20KG", carry_on="7KG", personal="1件"),
        dict(segment=1, passenger="child", check_in="10KG"),
        dict(segment=2, passenger="adult", check_in="1件每件23KG"),
    ]
    assert "baggage_kg" not in result


def test_service_fees_separate_from_timed_change_and_refund():
    usage = dict(
        usageDesc="部分使用",
        serviceFees=[{"desc": "服務費TWD 200"}],
        penaltyDetails=[dict(
            paxType="ADT",
            reissuePenalties=[dict(penaltyFees=[
                dict(timeDesc="起飛前24小時內", penaltyDesc="TWD 1,000起", allow=True),
                dict(timeDesc="起飛後", penaltyDesc="不可更改", allow=False),
            ])],
            refundPenalties=[dict(penaltyFees=[
                dict(timeDesc="出發前", penaltyDesc="USD 50", allow=True),
            ])],
        )],
    )
    terms = dict(penaltyFormat={"ticketUsagePenalties": [usage]}, rebookTag="更改費USD 23.40起")
    result = merge_conditions(OFFER, None, terms)
    assert result["change_tag"] == "USD23.40起"
    assert "change_fee_minor" not in result and "refundable" not in result
    assert result["penalties"] == [
        dict(kind="service", usage="部分使用", fee="TWD200"),
        dict(kind="refund", usage="部分使用", passenger="adult", period="出發前", fee="USD50", allowed=True),
        dict(kind="change", usage="部分使用", passenger="adult", period="起飛前24小時內", fee="TWD1000起", allowed=True),
        dict(kind="change", usage="部分使用", passenger="adult", period="起飛後", allowed=False),
    ]


@pytest.mark.parametrize("bad", [[], 1, True, None, "bad", {}, {"id": "not-for-display"}])
def test_malformed_terms_and_untrusted_text_never_persist(bad):
    terms = dict(
        baggageTag=bad, refundTag=bad, rebookTag=bad, penaltyFormat=bad,
        baggageFormats=[bad, dict(segmentNo=1, passengerType="ADT", checkIn={"text": bad})],
    )
    assert merge_conditions(OFFER, bad, terms) == OFFER
    with pytest.raises(ValidationError):
        FareOffer.model_validate(OFFER | {"refund_tag": "not-for-display"})


def test_bounds_and_partial_merge():
    bags = [dict(segmentNo=i, passengerType="成人", checkIn={"text": "20KG"}) for i in range(30)]
    terms = dict(
        baggageFormats=bags,
        penaltyFormat={"ticketUsagePenalties": [
            {"penaltyDetails": [dict(paxType="ADT", reissuePenalties=[dict(
                penaltyFees=[dict(timeDesc=f"起飛前{i}小時", penaltyDesc=f"TWD{i}") for i in range(1, 25)]
            )])]},
        ]},
    )
    result = merge_conditions(OFFER, terms, terms)
    assert len(result["baggage"]) == 8
    assert len(result["penalties"]) == 12
    assert result["baggage_kg"] == 20
    assert len(json.dumps([result] * 3, ensure_ascii=False).encode()) < 32768


def test_detailed_baggage_and_shared_weight():
    prices = dict(baggageFormats=[
        dict(segmentNo=1, passengerType="Adult", checkIn={"weightPieceText": "無免費託運行李。"},
             carryOn={"weightPieceText": "每人1件，每件9公斤，長寬高不可超過50*40*20公分。"},
             personal={"weightPieceText": "每人1件。", "text": "個人物品和手提行李的總重量不可超過9公斤。"}),
        dict(segmentNo=2, passengerType="Adult", checkIn={"weightPieceText": "每人18公斤。"},
             carryOn={"text": "每人1件，每件長寬高不可超過50*40*20公分。"},
             text="個人物品和手提行李的總重量不可超過8公斤。"),
    ])
    assert merge_conditions(OFFER, prices, None)["baggage"] == [
        dict(segment=1, passenger="adult", check_in="無", carry_on="1件每件9KG", personal="1件", combined_kg=9),
        dict(segment=2, passenger="adult", check_in="18KG", carry_on="1件", combined_kg=8),
    ]


def test_scoped_rules():
    usage = dict(
        usageDesc="全程未使用",
        serviceFees=[dict(desc="易遊網 TWD 450元。", title="改期"), dict(desc="TWD 350", title="退票")],
        penaltyDetails=[dict(
            paxType="ADULT",
            reissuePenalties=[dict(penaltyFees=[
                dict(timeDesc="起飛前48小時或之前", penaltyDesc="TWD 2,345/人", allow=True),
                dict(timeDesc="起飛前48小時內", penaltyDesc="不可改期", allow=False),
            ])],
            refundPenalties=[dict(penaltyFees=[
                dict(timeDesc="起飛前24小時或之前", penaltyDesc="不可退票及退稅", allow=False),
            ])],
        )],
    )
    terms = dict(penaltyFormat={"ticketUsagePenalties": [usage]})
    assert merge_conditions(OFFER, None, terms)["penalties"] == [
        dict(kind="service", usage="全程未使用", fee="TWD450", service_for="change"),
        dict(kind="service", usage="全程未使用", fee="TWD350", service_for="refund"),
        dict(kind="refund", usage="全程未使用", passenger="adult", period="起飛前24小時或之前",
             allowed=False, restriction="不可退票及退稅"),
        dict(kind="change", usage="全程未使用", passenger="adult", period="起飛前48小時或之前",
             allowed=True, fee="TWD2345/人"),
        dict(kind="change", usage="全程未使用", passenger="adult", period="起飛前48小時內",
             allowed=False, restriction="不可改期"),
    ]


def test_large_valid_offers_round_trip():
    from backend.schema import _OfferData

    offers = [
        dict(OFFER, price_minor=100 + index, refundable=False,
             baggage=[dict(segment=i, sequence=1, passenger="adult", check_in="1件每件23KG",
                           carry_on="1件", personal="1件", combined_kg=7) for i in range(8)],
             penalties=[dict(kind="change", usage="全程未使用", passenger="adult",
                             period=f"起飛前{i}小時或之前", allowed=True,
                             fee="TWD1234/人") for i in range(12)])
        for index in range(3)
    ]
    column = _OfferData()
    raw = column.process_bind_param(offers, None)
    assert len(raw) > 8192
    assert column.process_result_value(raw, None) == offers


def test_conflicting_fee_type_is_not_reassigned():
    usage = dict(
        serviceFees=[dict(desc="退票費TWD 450")],
        penaltyDetails=[dict(paxType="ADT", reissuePenalties=[
            dict(penaltyFees=[dict(penaltyDesc="服務費TWD 900/人")]),
        ])],
    )
    terms = dict(rebookTag="服務費TWD 350起", refundTag="更改費TWD 250起",
                 penaltyFormat={"ticketUsagePenalties": [usage]})
    assert merge_conditions(OFFER, terms, None) == OFFER


def bag(passenger="ADT", check="20KG", **extra):
    return dict(segmentNo=1, passengerType=passenger, checkIn={"text": check}, **extra)


@pytest.mark.parametrize("passenger", ["ADT", "CHD", "INF"])
def test_allowance_respects_explicit_passenger(passenger):
    terms = dict(baggageFormats=[bag(passenger, "行李每成人20KG", carryOn={"text": "每人7公斤"})])
    row, = merge_conditions(OFFER, terms, None)["baggage"]
    assert row.get("check_in") == ("20KG" if passenger == "ADT" else None)
    assert row["carry_on"] == "7KG"


@pytest.mark.parametrize("base,check", [
    (dict(checked_baggage=False), "20KG"),
    (dict(checked_baggage=True), "無"),
    (dict(baggage_kg=23), "20KG"),
    (dict(baggage_kg=23), "無"),
])
def test_list_baggage_takes_precedence_without_losing_other_fields(base, check):
    terms = dict(baggageFormats=[bag(check=check, carryOn={"text": "7KG"}), bag("CHD", "10KG")])
    result = merge_conditions(OFFER | base, terms, None)
    assert result == OFFER | base | {"baggage": [
        dict(segment=1, passenger="adult", carry_on="7KG"),
        dict(segment=1, passenger="child", check_in="10KG"),
    ]}


@pytest.mark.parametrize("reverse", [True, False])
def test_baggage_conflict_is_scoped_and_order_independent(reverse):
    a = dict(baggageFormats=[bag(sequenceNo=1, carryOn={"text": "7KG"})])
    b = dict(baggageFormats=[
        bag(check="無", sequenceNo=1, personal={"text": "1件"}), bag(sequenceNo=2),
    ])
    result = merge_conditions(OFFER, *([b, a] if reverse else [a, b]))
    assert result == OFFER | {"baggage": [
        dict(segment=1, passenger="adult", sequence=1, carry_on="7KG", personal="1件"),
        dict(segment=1, passenger="adult", sequence=2, check_in="20KG"),
    ]}


def test_baggage_tag_cannot_override_conflicting_detail():
    terms = dict(baggageTag="成人20KG", baggageFormats=[bag(check="無")])
    result = merge_conditions(OFFER, terms, None)
    assert "baggage_kg" not in result
    assert result.get("checked_baggage") is not True


def rules(*refunds, changes=()):
    usage = dict(penaltyDetails=[dict(
        paxType="ADT",
        refundPenalties=[dict(penaltyFees=list(refunds))],
        reissuePenalties=[dict(penaltyFees=list(changes))],
    )])
    return dict(penaltyFormat={"ticketUsagePenalties": [usage]})


@pytest.mark.parametrize("amount", ["TWD0", "TWD0起", "USD0.00", "NT$0,000.0起"])
def test_zero_fees_are_unknown_unless_explicitly_free(amount):
    terms = rules(dict(penaltyDesc=amount + "/人"))
    terms.update(refundTag=amount, rebookTag=amount)
    assert merge_conditions(OFFER, terms, None) == OFFER
    assert merge_conditions(OFFER, dict(refundTag="免收", rebookTag="免費"), None) == (
        OFFER | dict(refund_tag="免費", change_tag="免費")
    )


@pytest.mark.parametrize("period", ["起飛前24小時以外", "起飛前24小時之前"])
def test_additional_periods_survive_validation(period):
    terms = rules(dict(penaltyDesc="TWD200/人", timeDesc=period))
    row, = merge_conditions(OFFER, terms, None)["penalties"]
    assert row["period"] == period


def test_list_refund_and_change_evidence_outrank_conflicting_rules():
    base = OFFER | dict(refundable=True, change_currency="TWD", change_fee_minor=50000)
    terms = rules(dict(penaltyDesc="不可退票及退稅"), changes=[dict(penaltyDesc="不可改期")])
    terms.update(refundTag="不可退票", rebookTag="不可改票")
    assert merge_conditions(base, terms, None) == base
    assert merge_conditions(OFFER | dict(refundable=False),
                            rules(dict(allow=True, penaltyDesc="TWD500")), None) == OFFER | dict(refundable=False)


def test_opposite_penalty_evidence_drops_only_same_scope():
    a = rules(dict(timeDesc="起飛前", allow=True, penaltyDesc="TWD200"))
    b = rules(dict(timeDesc="起飛前", allow=False), dict(timeDesc="起飛後", allow=False))
    assert merge_conditions(OFFER, a, b)["penalties"] == [
        dict(kind="refund", passenger="adult", allowed=False, period="起飛後")
    ]


def test_conflicting_tags_do_not_become_facts():
    a = dict(rebookTag="TWD500起", refundTag="不可退票", baggageTag="成人20KG")
    b = dict(rebookTag="不可改票", refundTag="可退票", baggageTag="無免費託運")
    assert merge_conditions(OFFER, a, b) == merge_conditions(OFFER, b, a) == OFFER


def test_carry_only_detail_preserves_known_checked_bag_tag():
    terms = dict(baggageTag="成人20KG", baggageFormats=[bag(check="", carryOn={"text": "7KG"})])
    result = merge_conditions(OFFER, terms, None)
    assert result["baggage_kg"] == 20
    assert result["baggage"] == [dict(segment=1, passenger="adult", carry_on="7KG")]


def test_refund_fee_evidence_cannot_coexist_with_prohibition():
    terms = rules(dict(penaltyDesc="TWD200/人"))
    result = merge_conditions(OFFER, terms, dict(refundTag="不可退票"))
    assert "refundable" not in result
    assert result["penalties"][0]["fee"] == "TWD200/人"
    conflict = rules(dict(penaltyDesc="不可退票"))
    assert merge_conditions(OFFER, terms, conflict) == OFFER


@pytest.mark.parametrize("reverse", [False, True])
def test_service_fee_conflicts_remain_unknown_by_usage_and_action(reverse):
    def terms(change):
        return dict(penaltyFormat={"ticketUsagePenalties": [
            dict(usageDesc="全程未使用", serviceFees=[
                dict(title="改期", desc=change), dict(title="退票", desc="TWD300"),
            ]),
            dict(usageDesc="部分使用", serviceFees=[dict(title="改期", desc="TWD400")]),
        ]})

    sources = [terms("免費"), terms("TWD500")]
    if reverse:
        sources.reverse()
    rows = merge_conditions(OFFER, *sources)["penalties"]
    assert rows == [
        dict(kind="service", usage="全程未使用", service_for="change"),
        dict(kind="service", usage="全程未使用", service_for="refund", fee="TWD300"),
        dict(kind="service", usage="部分使用", service_for="change", fee="TWD400"),
    ]


@pytest.mark.parametrize("other_rule", [False, True])
@pytest.mark.parametrize("split", [False, True])
def test_service_scope_without_fee_does_not_confirm_penalties(split, other_rule):
    def terms(fees):
        return dict(penaltyFormat={"ticketUsagePenalties": [dict(serviceFees=fees)]})

    fees = [dict(title="退票", desc=amount) for amount in ("TWD100", "TWD200")]
    prices = terms([fees.pop()]) if split else None
    if other_rule:
        fees.append(dict(title="改期", desc="免費"))
    row = merge_conditions(OFFER, prices, terms(fees), penalties_status="provided")
    assert row["penalties"][0] == dict(kind="service", service_for="refund")
    assert row["penalties_status"] == ("provided" if other_rule else "unavailable")
    assert row["condition_status"] == ("matched" if other_rule else "partial")
