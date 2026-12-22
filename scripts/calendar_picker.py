"""Read a public two-month date-picker window in a fresh guarded browser."""

import re
from datetime import UTC, date, datetime
from time import monotonic

from backend.calendar import MAX_CALENDAR_NEXT_CLICKS, Export, advance_month

HOME = "https://flight.eztravel.com.tw/"
_DAY = re.compile(r"(Choose|Not available) (\d{4})年(\d{1,2})月(\d{1,2})日 星期[一二三四五六日]")


class PickerError(ValueError):
    """The public UI did not establish the requested calendar conditions."""


def _snapshot(criteria, cells, now):
    rows = []
    dates = []
    for label, text in cells:
        match = _DAY.fullmatch(label or "")
        if not match:
            raise PickerError("unknown day label")
        day = date(*map(int, match.groups()[1:]))
        dates.append(day)
        if match[1] == "Not available":
            continue
        pieces = text.split()
        if not pieces or len(pieces) > 2 or (
            pieces[0] != str(day.day) and not re.fullmatch("[一-鿿]+", pieces[0])
        ):
            raise PickerError("ambiguous calendar cell")
        rows.append(dict(date=day, display_twd=pieces[1] if len(pieces) == 2 else ""))
    if not dates or dates[0].day != 1 or len(dates) != (advance_month(dates[0], 2) - dates[0]).days:
        raise PickerError("incomplete calendar window")
    if any((d - dates[0]).days != i for i, d in enumerate(dates)):
        raise PickerError("unexpected day sequence")
    result = Export.model_validate(dict(
        criteria=criteria, first_month=dates[0], observed_at=now,
        currency="TWD", verified=False, days=rows,
    ))
    return result


def _export(criteria, cells, now):
    result = _snapshot(criteria, cells, now)
    if not any(day.status == "price" for day in result.days):
        raise PickerError("no exact displayed prices")
    return result


def _city(field, code, main, *, page=None):
    if field.input_value().startswith(code + " "):
        return
    field.click()
    choices = main.get_by_role("listitem")
    # Public shortcuts list city names without codes. TPE is the city,
    # distinct from the adjacent 台北(松山) option.
    shortcuts = {"SPK": ("日韓", "札幌"), "TPE": ("台灣", "台北(任何)")}
    if code in shortcuts:
        region, city = shortcuts[code]
        option = choices.filter(has_text=re.compile(rf"^{re.escape(city)}$"))
        if not option.is_visible():
            choices.filter(has_text=re.compile(rf"^{region}$")).click()
    else:
        field.fill(code)
        option = choices.filter(has_text=re.compile(rf"\b{code}\b"))
    baseline = None
    if page is not None:
        # A city suggestion response is not evidence of a price refresh.
        option.wait_for(state="visible")
        page.wait_for_load_state("networkidle", timeout=10000)
        baseline = _generation(page)
    option.click()
    if not field.input_value().startswith(code + " "):
        raise PickerError("route not confirmed")
    return baseline


def _direct(label):
    state = label.evaluate("""el => {
      const root = el.closest('label') || el.parentElement;
      const controls = root.querySelectorAll('input[type=checkbox], [role=checkbox]');
      if (controls.length !== 1) return null;
      const c = controls[0];
      if (c instanceof HTMLInputElement) return c.indeterminate ? null : c.checked;
      const value = c.getAttribute('aria-checked');
      return value === 'true' ? true : value === 'false' ? false : null;
    }""")
    if type(state) is not bool:
        raise PickerError("direct filter not observable")
    return state


def _generation(page):
    # Only the guarded browser knows when a complete flight response arrived.
    counter = getattr(page, "_calendar_generation", None)
    value = counter() if counter else None
    return value if type(value) is int and value >= 0 else None


def _updated_grid(page, dialog, criteria, month, baseline):
    """New pages may already have prices by the first DOM read."""
    first = previous_month = previous_cells = original = None
    previous_generation = None
    fast_response = False
    clicks = 0
    saw_busy = False
    end = monotonic() + 10
    while monotonic() < end:
        cells = dialog.get_by_role("gridcell").evaluate_all("""nodes =>
          nodes.filter(n => !n.classList.contains('dpicker__day--outside-month'))
               .map(n => [n.getAttribute('aria-label'), n.innerText])""")
        generation = _generation(page)
        if not cells:
            previous_cells = None
            page.wait_for_timeout(200)
            continue
        current = _snapshot(criteria, cells, datetime.now(UTC))
        if current.first_month == previous_month:
            page.wait_for_timeout(200)
            continue
        if first is None:
            first = current.first_month
            if previous_month and first not in (
                advance_month(previous_month, 1), advance_month(previous_month, 2)
            ):
                raise PickerError("unexpected calendar navigation")
        if current.first_month != first or (month and month < first):
            raise PickerError("unexpected calendar month")

        # A single row spinner does not certify other prices in this window.
        busy = dialog.get_attribute("aria-busy") == "true"
        saw_busy |= busy
        if busy or dialog.locator('[aria-busy=true], [role=progressbar]').count():
            previous_cells = None
        elif month and month >= advance_month(first, 2):
            if clicks >= MAX_CALENDAR_NEXT_CLICKS:
                raise PickerError("calendar navigation limit")
            # Drain this window before arming the response counter for the
            # next one. Never reuse the previous month's network activity.
            page.wait_for_load_state("networkidle", timeout=10000)
            baseline = _generation(page)
            dialog.get_by_role("button", name="Next Month", exact=True).click()
            clicks += 1
            previous_month, first = first, None
            saw_busy = False
            end = monotonic() + 10
        else:
            # A one-month step retains an entire month of correct prices.
            # Only NEW dates can establish that the requested month loaded.
            new_start = advance_month(previous_month, 2) if previous_month else first
            prices = {d.date: d.price_minor for d in current.days
                      if d.date >= new_start and d.status == "price"}
            if original is None:
                original = prices
                fast_response = (baseline is not None and generation is not None
                                 and generation > baseline)
            # If we saw a partial refresh, don't let a single changed day
            # certify other old prices on the same dates.
            if prices != original:
                fast_response = False
            refreshed = saw_busy or fast_response or all(
                d in prices and prices[d] != value for d, value in original.items()
            )
            in_month = any(month is None or d.replace(day=1) == month for d in prices)
            if refreshed and in_month:
                if cells == previous_cells and previous_generation == generation:
                    return cells
                page.wait_for_load_state("networkidle", timeout=10000)
                previous_generation = generation
                previous_cells = cells
            else:
                previous_cells = None
        page.wait_for_timeout(200 if previous_cells is None else 600)
    raise PickerError("calendar price update not confirmed")


def read_calendar(page, criteria, month=None):
    """Use only visible one-way prices. Never follow a fare or search link."""
    if month is not None and (type(month) is not date or month.day != 1):
        raise PickerError("expected first of month")
    page._calendar_stage = "home"
    page.goto(HOME, wait_until="domcontentloaded")
    main = page.get_by_role("main")
    page._calendar_stage = "journey"
    one_way = main.get_by_role("radio", name="單程", exact=True)
    if not one_way.is_checked(timeout=90000):
        main.get_by_text("單程", exact=True).click()
    if not one_way.is_checked():
        raise PickerError("one way not confirmed")
    origin = main.get_by_role("textbox", name="出發地", exact=True)
    destination = main.get_by_role("textbox", name="目的地", exact=True)
    if destination.input_value():
        raise PickerError("expected fresh flight form")
    page._calendar_stage = "filter"
    direct = main.get_by_text("直飛", exact=True)
    if _direct(direct) != criteria.direct_only:
        direct.click()
    if _direct(direct) != criteria.direct_only:
        raise PickerError("direct filter not applied")
    page._calendar_stage = "origin"
    _city(origin, criteria.origin, main)
    if destination.input_value() or _direct(direct) != criteria.direct_only:
        raise PickerError("unexpected form reset")
    page._calendar_stage = "destination"
    baseline = _city(destination, criteria.destination, main, page=page)
    page._calendar_stage = "dialog"
    dialog = page.get_by_role("dialog", name="Choose Date", exact=True)
    if not dialog.is_visible():
        main.get_by_role("textbox", name="日期", exact=True).click()
    page._calendar_stage = "grid"
    cells = _updated_grid(page, dialog, criteria, month, baseline)
    page._calendar_stage = "verify"
    if (
        page.url != HOME or not one_way.is_checked()
        or _direct(direct) != criteria.direct_only
        or not origin.input_value().startswith(criteria.origin + " ")
        or not destination.input_value().startswith(criteria.destination + " ")
        or not re.search(r"(?<!\d)1\s*成人\s*・\s*0\s*孩童\s*・\s*0\s*嬰兒", main.inner_text())
        or not main.get_by_role("button", name="艙等", exact=True).is_visible()
        or not main.get_by_role("button", name="航空公司偏好", exact=True).is_visible()
        or not dialog.get_by_text("幣別：TWD，每位成人票價", exact=True).is_visible()
    ):
        raise PickerError("calendar conditions changed")
    return _export(criteria, cells, datetime.now(UTC))
