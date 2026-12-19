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
            {"serviceFees": [{"desc": f"TWD{i}"} for i in range(24)]},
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
