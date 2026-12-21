from backend.conditions import merge_conditions


OFFER = {"price_minor": 420100, "source": "Ct"}


def test_scoped_baggage_and_null_penalties_preserve_prices():
    terms = {"baggageFormats": [
        {"segmentNo": 1, "passengerType": "成人", "checkIn": {"text": "每人1件,每件23公斤"},
         "carryOn": {"text": "個人物品和手提行李的總重量不可超過7公斤"}},
        {"segmentNo": 2, "passengerType": "兒童", "checkIn": {"text": "每人20公斤"}},
    ], "refundTag": "不可退票", "rebookTag": "更改費TWD2626起"}
    result = merge_conditions(OFFER, terms, None, penalties_status="unavailable", legacy_leg_count=2)
    assert result["baggage"] == [
        {"segment": 1, "passenger": "adult", "check_in": "1件每件23KG", "combined_kg": 7},
        {"segment": 2, "passenger": "child", "check_in": "20KG"},
    ]
    assert result["refundable"] is False
    assert result["change_tag"] == "TWD2626起"
    assert result["penalties_status"] == "unavailable"
    assert "baggage_kg" not in result


def test_conflicting_combined_weights_are_not_selected():
    terms = {"baggageFormats": [{"segmentNo": 1, "passengerType": "成人",
        "carryOn": {"text": "個人物品和手提行李的總重量不可超過7公斤",
                    "weightPieceText": "個人物品和手提行李的總重量不可超過10公斤"}}]}
    result = merge_conditions(OFFER, terms, None, penalties_status="unavailable", legacy_leg_count=1)
    assert result["condition_status"] == "conflict"
    assert result["baggage_evidence"] == "unavailable"
    assert "baggage" not in result
