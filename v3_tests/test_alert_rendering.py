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
