"""Synthetic public picker, no browser installation or HTTP needed."""

from datetime import UTC, date, datetime, timedelta
from unittest.mock import MagicMock

import pytest

from backend.calendar import Criteria
from scripts.calendar_picker import HOME, PickerError, _export, read_calendar

NOW = datetime(2026, 12, 22, tzinfo=UTC)
DIRECT = Criteria(origin="TPE", destination="SPK", direct_only=True)


def window():
    cells = []
    for index in range(62):
        day = date(2026, 12, 1) + timedelta(days=index)
        prefix = "Not available" if index < 21 else "Choose"
        label = f"{prefix} {day.year}年{day.month}月{day.day}日 星期{'一二三四五六日'[day.weekday()]}"
        text = {24: "行憲 6,314", 31: "元旦 1.25萬", 32: "2 查價"}.get(index, str(day.day))
        cells.append((label, text))
    return cells


@pytest.mark.parametrize("bad", ["duplicate", "short", "unknown", "no_price", "mismatch"])
def test_reject_calendar(bad):
    cells = window()
    if bad == "duplicate":
        cells[-1] = cells[-2]
    if bad == "short":
        cells.pop()
    if bad == "unknown":
        cells[-1] = (None, "31 123")
    if bad == "no_price":
        cells[24] = (cells[24][0], "行憲")
    if bad == "mismatch":
        cells[-1] = (cells[-1][0], "30 555")
    with pytest.raises(PickerError):
        _export(DIRECT, cells, NOW)


def browser():
    page = MagicMock(url=HOME)
    main = MagicMock()
    dialog = MagicMock()
    page.get_by_role.side_effect = lambda role, **kw: main if role == "main" else dialog
    origin = MagicMock()
    origin.input_value.return_value = "TPE 台北(任何)"
    destination = MagicMock()
    destination.input_value.return_value = ""
    option = MagicMock()
    option.filter.return_value.click.side_effect = lambda: setattr(
        destination.input_value, "return_value", "SPK 札幌"
    )
    direct = main.get_by_text.return_value
    direct.evaluate.return_value = False
    direct.click.side_effect = lambda: setattr(direct.evaluate, "return_value", True)
    main.inner_text.return_value = "人數 1 成人・0 孩童・0 嬰兒"
    main.get_by_role.side_effect = lambda role, **kw: {
        "出發地": origin, "目的地": destination, "listitem": option,
    }.get(kw.get("name", role), MagicMock())
    old = window()
    old[24] = (old[24][0], "行憲 7,200")
    dialog.get_by_role.return_value.evaluate_all.side_effect = [old, old, window(), window()]
    dialog.locator.return_value.count.return_value = 0
    return page, main, direct


@pytest.mark.parametrize("direct_only", [True, False])
def test_picker(direct_only):
    page, _, direct = browser()
    criteria = Criteria(origin="TPE", destination="SPK", direct_only=direct_only)
    result = read_calendar(page, criteria)
    page.goto.assert_called_once_with(HOME, wait_until="domcontentloaded")
    assert direct.click.call_count == int(direct_only)
    assert result.criteria == criteria and not result.verified
    assert result.days[0].date == NOW.date() and result.days[0].status == "blank"
    assert result.days[3].price_minor == 631400
    assert result.days[10].status == result.days[11].status == "not_loaded"


@pytest.mark.parametrize("bad", ["unknown", "reset", "people", "redirect"])
def test_reject_filter_changes(bad):
    page, main, direct = browser()
    if bad == "unknown":
        direct.evaluate.return_value = None
    if bad == "reset":
        direct.evaluate.side_effect = [False, True, True, False]
    if bad == "people":
        main.inner_text.return_value = "人數 11 成人・0 孩童・0 嬰兒"
    if bad == "redirect":
        page.url = "https://example.com/"
    with pytest.raises(PickerError):
        read_calendar(page, DIRECT)


def test_stable_old_prices_are_not_an_update(monkeypatch):
    page, _, _ = browser()
    dialog = page.get_by_role("dialog")
    dialog.get_by_role.return_value.evaluate_all.side_effect = None
    dialog.get_by_role.return_value.evaluate_all.return_value = window()
    clock = iter(range(20))
    monkeypatch.setattr("scripts.calendar_picker.monotonic", lambda: next(clock))
    with pytest.raises(PickerError, match="update not confirmed"):
        read_calendar(page, DIRECT)


def picker_html() -> str:
    cells = "".join(
        f'<div role="gridcell" aria-label="{label}">{text}</div>' for label, text in window()
    )
    return """
    <main>
      <label><input type="radio" style="width:0;height:0"><span>單程</span></label>
      <label>出發地<input value="TPE 台北(任何)"></label>
      <label>目的地<input id="dest"></label>
      <ul><li onclick="document.querySelector('#dest').value='SPK 札幌'">札幌</li></ul>
      <label>日期<input onclick="document.querySelector('dialog').showModal();setTimeout(()=>document.querySelector('dialog').innerHTML=document.querySelector('dialog').innerHTML.replace('7,200','6,314'),1100)"></label>
      <p>人數 1 成人・0 孩童・0 嬰兒</p>
      <button>航空公司偏好</button><button>艙等</button>
      <label><input type="checkbox">直飛</label>
      <dialog aria-label="Choose Date"><span>幣別：TWD，每位成人票價</span>
    """ + cells.replace("6,314", "7,200") + "</dialog></main>"


def test_local_browser_picker():
    """Optional integration test, with all requests handled inside the browser."""
    pw = pytest.importorskip("playwright.sync_api")
    html = picker_html()
    with pw.sync_playwright() as runtime:
        browser_instance = runtime.chromium.launch()
        try:
            page = browser_instance.new_page(offline=True)
            page.set_default_timeout(2000)
            page.route("**/*", lambda route: route.fulfill(content_type="text/html; charset=utf-8", body=html))
            assert read_calendar(page, DIRECT).days[3].price_minor == 631400
        finally:
            browser_instance.close()


def test_mid_refresh_must_not_publish_other_old_prices():
    page, _, _ = browser()
    old = window()
    old[25] = old[25][0], "26 5,000"
    mid = old.copy()
    mid[24] = mid[24][0], "行憲 5,999"
    final = mid.copy()
    final[25] = final[25][0], "26 7,000"
    page.get_by_role("dialog").get_by_role.return_value.evaluate_all.side_effect = [
        old, mid, mid, final, final,
    ]
    result = read_calendar(page, DIRECT, date(2026, 12, 1))
    assert [d.price_minor for d in result.days[3:5]] == [599900, 700000]


def later_window(first):
    from backend.calendar import advance_month
    cells = []
    for n in range((advance_month(first, 2) - first).days):
        day = first + timedelta(days=n)
        cells.append((
            f"Choose {day.year}年{day.month}月{day.day}日 星期{'一二三四五六日'[day.weekday()]}",
            str(day.day),
        ))
    return cells


def test_next_month_waits_for_target_prices():
    page, _, _ = browser()
    dialog = page.get_by_role("dialog")
    jan = later_window(date(2027, 1, 1))
    feb = jan.copy()
    feb[31] = feb[31][0], "1 5,555"
    dialog.get_by_role.return_value.evaluate_all.side_effect = [
        window(), window(), jan, feb, feb,
    ]
    result = read_calendar(page, DIRECT, date(2027, 2, 1))
    assert result.first_month == date(2027, 1, 1)
    assert result.days[31].price_minor == 555500
    dialog.get_by_role.return_value.click.assert_called_once()


def test_max_month_navigation():
    page, _, _ = browser()
    dialog = page.get_by_role("dialog")
    dialog.get_by_role.return_value.evaluate_all.side_effect = [
        window(), *(later_window(date(2027, m, 1)) for m in range(1, 13)),
    ]
    with pytest.raises(PickerError, match="navigation limit"):
        read_calendar(page, DIRECT, date(2028, 3, 1))
    assert dialog.get_by_role.return_value.click.call_count == 12


def test_month_not_updated(monkeypatch):
    page, _, _ = browser()
    dialog = page.get_by_role("dialog")
    dialog.get_by_role.return_value.evaluate_all.side_effect = None
    dialog.get_by_role.return_value.evaluate_all.return_value = window()
    clock = iter(range(20))
    monkeypatch.setattr("scripts.calendar_picker.monotonic", lambda: next(clock))
    with pytest.raises(PickerError, match="update not confirmed"):
        read_calendar(page, DIRECT, date(2027, 1, 1))


def test_fast_march_response_may_preserve_overlap():
    page, _, _ = browser()
    feb_march = later_window(date(2027, 2, 1))
    feb_march[3] = feb_march[3][0], "4 8,895"
    feb_march[51] = feb_march[51][0], "24 5,634"
    page._calendar_generation.side_effect = [0, 1, 1, 2, 2, 3, 3]
    page.get_by_role("dialog").get_by_role.return_value.evaluate_all.side_effect = [
        window(), later_window(date(2027, 1, 1)), feb_march, feb_march,
    ]
    result = read_calendar(page, DIRECT, date(2027, 3, 1))
    assert result.first_month == date(2027, 2, 1)
    assert result.days[51].price_minor == 563400


def test_unchanged_overlap_alone_cannot_certify_march(monkeypatch):
    page, _, _ = browser()
    feb_march = later_window(date(2027, 2, 1))
    feb_march[3] = feb_march[3][0], "4 8,895"
    page._calendar_generation.side_effect = [0, 1, 1, 2, 2] + [3] * 20
    page.get_by_role("dialog").get_by_role.return_value.evaluate_all.side_effect = [
        window(), later_window(date(2027, 1, 1)), *([feb_march] * 20),
    ]
    clock = iter(range(30))
    monkeypatch.setattr("scripts.calendar_picker.monotonic", lambda: next(clock))
    with pytest.raises(PickerError, match="update not confirmed"):
        read_calendar(page, DIRECT, date(2027, 3, 1))


def test_realistic_city_shortcuts_and_hidden_adjacent_days():
    pw = pytest.importorskip("playwright.sync_api")
    html = picker_html().replace(
        '<label>出發地<input value="TPE 台北(任何)"></label>',
        """<label>出發地<input id="origin" value="TPE 台北(任何)"></label>""",
    ).replace(
        """<ul><li onclick="document.querySelector('#dest').value='SPK 札幌'">札幌</li></ul>""",
        """
        <ul>
          <li onclick="document.querySelector('#spk').hidden=false">日韓</li>
          <li onclick="document.querySelector('#tpe').hidden=false">台灣</li>
          <li id="spk" hidden onclick="document.querySelector('#origin').value='SPK 札幌'">札幌</li>
          <li id="tpe" hidden onclick="document.querySelector('#dest').value='TPE 台北(任何)'">台北(任何)</li>
          <li>台北(松山)</li>
        </ul>""",
    ).replace(
        '<label><input type="checkbox">直飛</label>',
        '<label class="ez-checkbox"><span>直飛</span><input id="check-isDirectfly" '
        'type="checkbox" style="width:0;height:0"></label>',
    ).replace(
        "</dialog>", '<div role="gridcell" class="dpicker__day--outside-month">1</div></dialog>',
    )
    with pw.sync_playwright() as runtime:
        instance = runtime.chromium.launch()
        try:
            page = instance.new_page(offline=True)
            page.set_default_timeout(2000)
            page.route("**/*", lambda route: route.fulfill(content_type="text/html; charset=utf-8", body=html))
            criteria = Criteria(origin="SPK", destination="TPE", direct_only=True)
            assert read_calendar(page, criteria).criteria == criteria
            assert page.locator("#check-isDirectfly").is_checked()
        finally:
            instance.close()
