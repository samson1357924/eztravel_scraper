"""Consumer notification regressions use synthetic offers and local delivery only."""

from backend.alert_rendering import render_alert
from backend.alerts import FareView, _offer_line, deliver_due
from backend.contracts import Itinerary
from v3_tests.test_offer_telegram import DAY, NOW, collect


def offer(**updates):
    row = dict(
        price_minor=41000, source="Ct", observed_at=NOW.isoformat(),
        flight=dict(airline="XA", flight_number="XA234",
                    departure=f"{DAY}T06:00:00", arrival=f"{DAY}T10:30:00"),
    )
    row.update(updates)
    return row


def leg(departure_city, departure_airport, arrival_city, arrival_airport,
        number, departure, arrival, **updates):
    return dict(
        departure_city=departure_city, departure_airport=departure_airport,
        arrival_city=arrival_city, arrival_airport=arrival_airport,
        airline="XA", flight_number=number, departure=f"{DAY}T{departure}:00",
        arrival=f"{DAY}T{arrival}:00", stop_count=0, **updates,
    )


def test_offer_displays_actual_airports_and_segment_times():
    legs = [
        leg("TPE", "TSA", "HKG", "HKG", "XA234", "06:00", "08:00"),
        leg("HKG", "HKG", "TYO", "NRT", "XA235", "09:00", "12:00",
            transfer_minutes=60),
    ]
    itinerary = Itinerary.model_validate(dict(kind="connecting", legs=legs))
    text = _offer_line(1, offer(itinerary=itinerary.model_dump()))
    for value in ("TSA", "HKG", "NRT", "XA234", "XA235", "06:00", "08:00", "09:00", "12:00", "轉機"):
        assert value in text
    assert "TPE" not in text


def test_stopover_keeps_flight_times_and_actual_airports():
    first = leg("TPE", "TPE", "TYO", "NRT", "XA234", "06:00", "10:30")
    first["stop_count"] = 1
    itinerary = Itinerary.model_validate(dict(kind="stopover", legs=[first]))
    text = _offer_line(1, offer(itinerary=itinerary.model_dump()))
    for value in ("TPE", "NRT", "XA234", "06:00", "10:30", "經停"):
        assert value in text


def test_same_price_sources_keep_distinct_conditions():
    first = _offer_line(1, offer(checked_baggage=False, refundable=False))
    second = _offer_line(2, offer(source="EzTravel", checked_baggage=True,
                                 baggage_kg=20, refundable=True))
    assert "TWD 410.00" in first and "TWD 410.00" in second
    assert "不含免費託運行李" in first and "不可退票" in first
    assert "含免費託運行李" in second and "可退票" in second
    assert "Ct" in first and "EzTravel" in second


def test_overseas_disclosure_requires_explicit_evidence():
    assert "海外供應商" not in _offer_line(1, offer())
    assert "海外供應商" not in _offer_line(1, offer(overseas=False))
    assert "海外供應商" in _offer_line(1, offer(overseas=True))


def test_multiple_channels_receive_consumer_price(tmp_path):
    store = collect(tmp_path)
    sent = {}
    deliver_due(store, NOW, lambda channel, text: sent.setdefault(channel, text) == text)
    assert set(sent) == {"line", "telegram"}
    for text in sent.values():
        assert text.splitlines()[1].startswith("TWD 410.00")
        assert "XA234" in text
    assert "不含免費託運行李" in sent["telegram"]
    assert "含免費託運行李" in sent["telegram"]


def test_email_price_appears_once_above_multiple_details():
    view = FareView("TSA → HND", "直飛明細價", "TWD 410.00", ("XA234", "不可退票"),
                    "以訂購頁為準", "https://example.invalid/booking")
    html = render_alert("email", view, view.plain_text()).email_html
    assert html.count(view.amount) == html.count(view.source_mode) == 1
    box, details = html.split("</div>", 1)
    assert box.index(view.amount) < box.index(view.source_mode)
    assert all(item in details for item in view.details)
