"""Only bounded, internally consistent itinerary facts may reach cached offers."""

import pytest

from backend.contracts import FareOffer, validate_offers
from backend.schema import _OfferData


LEG = dict(
    departure_city="TPE", departure_airport="TPE", arrival_city="TYO", arrival_airport="NRT",
    departure="2027-01-25T18:00:00+08:00", arrival="2027-01-25T22:00:00+09:00",
    stop_count=0, flight_number="AB123", airline="AB",
)
NEXT = dict(
    departure_city="TYO", departure_airport="NRT", arrival_city="SPK", arrival_airport="CTS",
    departure="2027-01-26T01:00:00+09:00", arrival="2027-01-26T03:00:00+09:00",
    stop_count=1, transfer_minutes=180,
)
OFFER = dict(price_minor=123400, source="Ct")


def test_matching_transfer_legs_cannot_contradict_known_city_airports():
    legs = [dict(LEG, arrival_airport="KUL"), dict(NEXT, departure_airport="KUL")]
    with pytest.raises(ValueError, match="city and airport"):
        FareOffer.model_validate(dict(OFFER, itinerary=dict(kind="connecting", legs=legs)))


def test_roundtrip_itineraries_and_legacy_offers():
    offers = [
        OFFER,
        dict(OFFER, itinerary=dict(kind="connecting", legs=[LEG, NEXT])),
        dict(OFFER, itinerary=dict(kind="connecting", legs=[dict(LEG, flight_number="AB456"), NEXT])),
    ]
    checked = validate_offers(offers, "Ct", OFFER["price_minor"])
    storage = _OfferData()
    data = storage.process_bind_param(checked, None)
    assert storage.process_result_value(data, None) == offers
    for kind, legs in [("unknown", []), ("direct", [LEG]), ("stopover", [dict(LEG, stop_count=1)])]:
        item = dict(OFFER, itinerary=dict(kind=kind, legs=legs))
        assert FareOffer.model_validate(item).model_dump(exclude_none=True) == item


@pytest.mark.parametrize("changes", [
    dict(token="not-public"), dict(airline="ABC\n"), dict(flight_number="http://x"),
    dict(arrival_city="トウキョウ"), dict(departure_airport="TPE"), dict(departure_city="OSA"),
    dict(stop_count=True), dict(stop_count=9), dict(transfer_minutes=None), dict(transfer_minutes=100),
    dict(transfer_minutes=4321), dict(arrival="2027-01-26T00:00:00+09:00"),
    dict(arrival="2027-01-26T04:00:00"), dict(departure="2027-02-29T01:00:00+09:00"),
])
def test_invalid_leg(changes):
    with pytest.raises(ValueError):
        validate_offers([dict(OFFER, itinerary=dict(kind="connecting", legs=[LEG, NEXT | changes]))],
                        "Ct", OFFER["price_minor"])


@pytest.mark.parametrize("kind,legs", [
    ("unknown", [LEG]), ("direct", []), ("direct", [LEG, NEXT]), ("stopover", [LEG]),
    ("direct", [dict(LEG, stop_count=1)]), ("connecting", [LEG]), ("connecting", [LEG] * 5),
    ("direct", [dict(LEG, transfer_minutes=10)]),
])
def test_invalid_kind(kind, legs):
    with pytest.raises(ValueError):
        FareOffer.model_validate(dict(OFFER, itinerary=dict(kind=kind, legs=legs)))


@pytest.mark.parametrize("departure,arrival,valid", [
    ("2030-01-01T20:00:00", "2029-12-31T18:00:00", False),
    ("2030-01-01T20:00:00", "2030-01-05T20:01:00", False),
    ("2030-01-01T20:00:00", "2030-01-01T08:00:00", True),
    ("2030-01-01T20:00:00+12:00", "2030-01-01T08:00:00-10:00", True),
    ("2030-01-01T20:00:00+12:00", "2030-01-05T08:00:00-10:00", False),
])
def test_sector_elapsed_bounds(departure, arrival, valid):
    leg = dict(LEG, departure=departure, arrival=arrival, departure_city="NAN",
               departure_airport="NAN", arrival_city="HNL", arrival_airport="HNL")
    item = dict(OFFER, itinerary=dict(kind="direct", legs=[leg]))
    if valid:
        assert FareOffer.model_validate(item).model_dump(exclude_none=True) == item
    else:
        with pytest.raises(ValueError):
            FareOffer.model_validate(item)


def test_reject_impossible_elapsed_time_across_multiple_legs():
    first = dict(LEG, departure="2030-01-01T21:00:00", arrival="2030-01-01T01:00:00")
    second = dict(NEXT, departure="2030-01-01T16:00:00", arrival="2030-01-01T01:00:00",
                  transfer_minutes=900)
    item = dict(OFFER, itinerary=dict(kind="connecting", legs=[first, second]))
    with pytest.raises(ValueError):
        FareOffer.model_validate(item)
