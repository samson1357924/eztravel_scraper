from backend.alerts import FareView
from backend.alert_rendering import render_alert


def test_channels_escape_and_link():
    view = FareView(
        "🛫 A → B",
        "test & source",
        "TWD 100",
        ("detail <tag>",),
        "disclaimer",
        "https://example.com/?a=1&b=2",
    )
    text = view.plain_text()
    email = render_alert("email", view, text).email_html
    assert "detail &lt;tag&gt;" in email and "a=1&amp;b=2" in email
    line = render_alert("line", view, text).line_flex
    assert line["contents"]["footer"]["contents"][0]["action"]["uri"] == view.url
    tg = render_alert("telegram", view, text)
    link = tg.telegram_entities[-1]
    assert link["url"] == view.url
    assert link["offset"] == len(tg.telegram_text[:-5].encode("utf-16-le")) // 2
    assert view.url not in tg.telegram_text


def test_long_telegram_falls_back():
    view = FareView(
        "route", "source", "price", ("x" * 4100,), "disclaimer", "https://example.com"
    )
    assert render_alert("telegram", view, view.plain_text()) is None


def test_line_preserves_details_and_disclaimer_and_budget():
    view = FareView(
        "route",
        "source",
        "price",
        ("first\nsecond",),
        "disclaimer",
        "https://example.com",
    )
    contents = render_alert("line", view, view.plain_text()).line_flex["contents"][
        "body"
    ]["contents"]
    assert contents[-2]["text"] == "first\nsecond"
    assert contents[-1]["text"] == view.disclaimer
    large = FareView(
        "route", "source", "price", ("界" * 11000,), "disclaimer", view.url
    )
    assert render_alert("line", large, large.plain_text()) is None


def test_telegram_header_offsets_are_utf16_and_validate_layout():
    view = FareView("🛫 route", "🛫 route", "price", ("detail",), "warning", "https://example.com")
    rich = render_alert("telegram", view, view.plain_text())
    route, price = rich.telegram_entities[:2]
    assert route["offset"] == 0
    assert route["length"] == len(view.route_date.encode("utf-16-le")) // 2
    assert price["offset"] == len((view.route_date + "\n").encode("utf-16-le")) // 2
    assert price["length"] == len(view.price.encode("utf-16-le")) // 2
    assert render_alert("telegram", view, "preface " + view.plain_text()) is None


def test_line_budget_includes_envelope_and_json_escaping():
    import json

    def make_view(size):
        return FareView("航線", "source", "price", ("界" * size,), "warning", "https://example.com")

    small, large = 0, 6000
    while small + 1 < large:
        mid = (small + large) // 2
        view = make_view(mid)
        if render_alert("line", view, view.plain_text()) is None:
            large = mid
        else:
            small = mid
    view = make_view(small)
    message = render_alert("line", view, view.plain_text()).line_flex
    assert len(json.dumps(message).encode("utf-8")) <= 30 * 1024
    assert "以訂購頁為準" in message["altText"]
    oversized = make_view(large)
    assert render_alert("line", oversized, oversized.plain_text()) is None
    # The bubble alone fits, so this exercises the envelope boundary.
    oversized_message = dict(message)
    oversized_message["contents"]["body"]["contents"][-2]["text"] = "界" * large
    assert len(json.dumps(oversized_message["contents"]).encode("utf-8")) <= 30 * 1024
    assert len(json.dumps(oversized_message).encode("utf-8")) > 30 * 1024
