"""Project provider fare terms into bounded facts, never free-form descriptions."""

import re
from decimal import Decimal

from pydantic import ValidationError

from .contracts import PENALTY_PERIOD, Baggage, FareOffer, Penalty


TERM_FIELDS = frozenset("""
    baggageTag refundTag rebookTag baggageFormats passengerType segmentNo sequenceNo
    checkIn carryOn personal weightPieceText text penaltyFormat ticketUsagePenalties
    usageDesc serviceFees desc title penaltyDetails paxType refundPenalties
    reissuePenalties penaltyFees timeDesc penaltyDesc allow
""".split())


def bounded_terms(value, depth=0):
    """Keep only bounded inputs used by conditions; reject oversized lists."""
    if depth > 12:
        return None
    if isinstance(value, dict):
        return {k: bounded_terms(v, depth + 1) for k, v in value.items() if k in TERM_FIELDS}
    if isinstance(value, list):
        if len(value) > 32:
            raise ValueError("oversized fare terms")
        return [bounded_terms(v, depth + 1) for v in value]
    if type(value) in (int, bool) or isinstance(value, str) and len(value) <= 128:
        return value


def _items(value):
    return [x for x in value[:32] if isinstance(x, dict)] if isinstance(value, list) else []


def _label(value):
    if not isinstance(value, str) or len(value) > 128:
        return ""
    return value.strip().replace(" ", "").replace("，", ",")


def _passenger(value):
    return {
        "成人": "adult", "大人": "adult", "ADT": "adult", "ADULT": "adult",
        "兒童": "child", "小孩": "child", "CHD": "child", "CHILD": "child",
        "嬰兒": "infant", "INF": "infant", "INFANT": "infant",
    }.get(_label(value).upper())


def _allowance(value, passenger, field):
    if not isinstance(value, dict):
        return None
    text = _label(value.get(field)).upper().replace("公斤", "KG")
    text = text.removesuffix("。")
    match = re.fullmatch(
        r"每人([1-9][0-9]?(?:件|KG))(?:,(每件[1-9][0-9]?KG))?"
        r"(?:,(?:每件)?長寬高不可超過[1-9][0-9]{0,2}(?:[*][1-9][0-9]{0,2}){2}公分)?", text
    )
    if match:
        return match[1] + (match[2] or "")
    if text in ("無", "無免費託運行李", "不含免費託運行李", "不提供", "無免費託運"):
        return "無"
    match = re.fullmatch(r"(行李每成人|每成人|成人)?([1-9][0-9]?(?:件(?:每件[1-9][0-9]?KG)?|KG))", text)
    if match and (not match[1] or passenger == "adult"):
        return match[2]
    return None


def _combined_weights(item, field):
    for bag in (item.get("carryOn"), item.get("personal"), item):
        if isinstance(bag, dict):
            match = re.fullmatch(
                r"個人物品和手提行李的總重量不可超過([1-9][0-9]?)(?:公斤|KG)。?",
                _label(bag.get(field)),
            )
            if match:
                yield int(match[1])


def _baggage_rows(item, field):
    passenger = _passenger(item.get("passengerType"))
    try:
        row = Baggage(
            segment=item.get("segmentNo"), sequence=item.get("sequenceNo"),
            passenger=passenger,
            check_in=_allowance(item.get("checkIn"), passenger, field),
            carry_on=_allowance(item.get("carryOn"), passenger, field),
            personal=_allowance(item.get("personal"), passenger, field),
        ).model_dump(exclude_none=True)
    except ValidationError:
        return
    if row.keys() & {"check_in", "carry_on", "personal"}:
        yield row
    # Even contradictory weights are evidence for the group reconciliation.
    for weight in _combined_weights(item, field):
        yield dict(row, combined_kg=weight)


def _fee(value, kind):
    text = _label(value).replace("NT$", "TWD")
    if text in ("免費", "免收"):
        return "免費"
    prefix = {"change": "更改費|改票費", "refund": "退票費", "service": "服務費|手續費"}[kind]
    match = re.fullmatch(
        rf"(?:{prefix}|收取)?"
        r"(TWD|USD|JPY|HKD|EUR|CNY|GBP|SGD|AUD)"
        r"([0-9]{1,8}|[0-9]{1,3}(?:,[0-9]{3}){1,2})([.][0-9]{1,2})?(起?)",
        text,
    )
    if match:
        currency, amount, fraction, suffix = match.groups()
        amount = amount.replace(",", "") + (fraction or "")
        if Decimal(amount) > 0:
            return currency + amount + suffix


def _penalties(formats):
    if not isinstance(formats, dict):
        return
    for usage in _items(formats.get("ticketUsagePenalties")):
        desc = _label(usage.get("usageDesc"))
        scope = desc if re.fullmatch(r"(?:機票|客票|全程)?(?:完全未使用|全部未使用|部分使用|已使用|未使用)", desc) else None
        for service in _items(usage.get("serviceFees")):
            desc = _label(service.get("desc")).removeprefix("易遊網").removesuffix("元。")
            fee = _fee(desc, "service")
            action = {"改期": "change", "退票": "refund"}.get(_label(service.get("title")))
            if fee:
                yield Penalty(kind="service", usage=scope, fee=fee, service_for=action)
        for detail in _items(usage.get("penaltyDetails")):
            passenger = _passenger(detail.get("paxType"))
            if not passenger:
                continue
            for key, kind in (("refundPenalties", "refund"), ("reissuePenalties", "change")):
                for group in _items(detail.get(key)):
                    for term in _items(group.get("penaltyFees")):
                        period = _label(term.get("timeDesc"))
                        if not re.fullmatch(PENALTY_PERIOD, period):
                            period = None
                        desc = _label(term.get("penaltyDesc"))
                        fee = _fee(desc.removesuffix("/人"), kind)
                        if fee and desc.endswith("/人"):
                            fee += "/人"
                        restrictions = ("不可退票及退稅", "不可退票") if kind == "refund" else ("不可改期",)
                        restriction = desc if desc in restrictions else None
                        allowed = term.get("allow")
                        if type(allowed) is not bool:
                            allowed = None
                        if restriction or (kind == "change" and desc in ("不可改票", "不可更改", "不可變更")):
                            if allowed is True:
                                continue
                            allowed = False
                        if fee or allowed is not None:
                            yield Penalty(kind=kind, usage=scope, passenger=passenger,
                                          period=period, fee=fee, allowed=allowed, restriction=restriction)


def _unique(values):
    known = {value for value in values if value is not None}
    return next(iter(known)) if len(known) == 1 else None


def _bag_tag(terms):
    tag = _label(terms.get("baggageTag")).upper().replace("公斤", "KG")
    if tag in ("無免費託運行李", "無免費託運", "不含免費託運行李"):
        return "無"
    if match := re.fullmatch(r"(?:行李)?(?:每)?成人([1-9][0-9]?KG)", tag):
        return match[1]


def _allowance_value(values):
    known = {value for value in values if value is not None}
    # A piece count alone is compatible with a more precise per-piece limit.
    for value in tuple(known):
        if isinstance(value, str) and "每件" in value:
            known.discard(value.split("每件", 1)[0])
    return next(iter(known)) if len(known) == 1 else None


def _weight_conflict(value, tag):
    if "件" not in value:
        return tag != value
    if tag == "無":
        return True
    # The product only bounds the total. It never grants a weight allowance.
    pieces, _, limit = value.partition("件每件")
    return bool(limit) and int(pieces) * int(limit[:-2]) < int(tag[:-2])


def _consistent_check_in(result, value):
    if value == "無":
        return "baggage_kg" not in result and result.get("checked_baggage") is not True
    if result.get("checked_baggage") is False:
        return False
    return "baggage_kg" not in result or not _weight_conflict(value, f"{result['baggage_kg']}KG")


def _merge_bags(result, sources, legacy_leg_count):
    # Keep disagreements local to one traveler, leg and allowance. In particular,
    # a missing or disputed checked bag says nothing about hand luggage.
    leg_count = len(result.get("itinerary", {}).get("legs", ())) or legacy_leg_count
    groups = {}
    for terms in sources:
        for item in _items(terms.get("baggageFormats")):
            # Both labels can contain independent facts, even on one item.
            # Reconcile them like separate records for the same passenger.
            for field in ("weightPieceText", "text"):
                for bag in _baggage_rows(item, field):
                    if leg_count is not None and not 1 <= bag["segment"] <= leg_count:
                        continue
                    key = (bag["segment"], bag.get("sequence"), bag["passenger"])
                    groups.setdefault(key, []).append(bag)
    bags = []
    adult = []
    checked_segments = set()
    conflict = cabin_conflict = False
    for (segment, sequence, passenger), rows in groups.items():
        allowances = {}
        for field in ("check_in", "carry_on", "personal", "combined_kg"):
            value = _allowance_value(row.get(field) for row in rows)
            if value is None and any(field in row for row in rows):
                if field == "check_in":
                    conflict = True
                else:
                    cabin_conflict = True
            if passenger == "adult" and field == "check_in" and any(field in row for row in rows):
                if value and not _consistent_check_in(result, value):
                    conflict = True
                    value = None
                checked_segments.add(segment)
                adult.append(value)
            if value is not None:
                allowances[field] = value
        if allowances:
            bags.append(dict(segment=segment, sequence=sequence, passenger=passenger, **allowances))
    if bags:
        result["baggage"] = bags[:8]

    # Explicit per-segment detail outranks broad labels. Only summarize an
    # allowance shared by every adult segment, including those beyond the cap.
    tags = {tag for terms in sources if (tag := _bag_tag(terms))}
    if adult:
        summary = _unique(adult) if all(adult) else None
        if any(_weight_conflict(value, tag)
               for value in adult if value for tag in tags):
            conflict = True
        if leg_count and checked_segments != set(range(1, leg_count + 1)):
            summary = None
    else:
        summary = _unique(tags)
    if summary and _consistent_check_in(result, summary):
        result.setdefault("checked_baggage", summary != "無")
        if summary.endswith("KG") and "件" not in summary:
            result.setdefault("baggage_kg", int(summary[:-2]))
    elif summary:
        conflict = True
    if conflict or len(tags) > 1:
        return "conflict", True
    evidence = "detail" if adult else "tag" if summary else "unavailable"
    return evidence, cabin_conflict


def _merge_penalties(result, sources):
    scoped = {}
    for terms in sources:
        for penalty in _penalties(terms.get("penaltyFormat")):
            row = penalty.model_dump(exclude_none=True)
            if penalty.kind == "service":
                key = ("service", penalty.usage, penalty.service_for)
            else:
                key = (penalty.kind, penalty.usage, penalty.passenger, penalty.period)
            if key not in scoped:
                if len(scoped) < 12:
                    scoped[key] = row
                continue
            previous = scoped[key]
            if penalty.kind == "service":
                # An unknown amount stays unknown even if a later row repeats
                # one of the disputed fees. Keep the scope for both displays.
                if previous.get("fee") != penalty.fee:
                    previous.pop("fee", None)
            elif previous:
                if any(previous[k] != row[k] for k in previous.keys() & row.keys()):
                    scoped[key] = None
                else:
                    previous.update(row)

    rows = []
    for row in scoped.values():
        if not row or (row.get("allowed") is False and row.get("fee")):
            continue
        if row.get("passenger") == "adult":
            allowed = row.get("allowed")
            if row["kind"] == "refund" and "refundable" in result:
                if allowed is not None and allowed != result["refundable"]:
                    continue
                if not result["refundable"] and row.get("fee"):
                    continue
            if (row["kind"] == "change" and "change_fee_minor" in result
                    and allowed is False and "period" not in row):
                continue
        rows.append(row)
    if rows:
        result["penalties"] = rows


def _change_tag(terms):
    change = _label(terms.get("rebookTag"))
    if change in ("不可改票", "不可更改", "不可變更"):
        return "不可改票"
    return _fee(change, "change")


def _merge_tags(result, sources):
    adult = [p for p in result.get("penalties", ()) if p.get("passenger") == "adult"]
    refunds = [_label(terms.get("refundTag")) for terms in sources]
    refundable = _unique(tag == "可退票" for tag in refunds if tag in ("可退票", "不可退票", "不得退票"))
    fees = _unique(_fee(tag, "refund") for tag in refunds)
    refund_rules = [p for p in adult if p["kind"] == "refund"]
    prohibited = any(p.get("allowed") is False for p in refund_rules)
    if refundable is True and not prohibited:
        result.setdefault("refundable", True)
    if refundable is False and not fees and not any(p.get("allowed") or p.get("fee") for p in refund_rules):
        result.setdefault("refundable", False)
    if fees and not prohibited and refundable is not False and result.get("refundable") is not False:
        result.setdefault("refund_tag", fees)

    change = _unique(_change_tag(terms) for terms in sources)
    if not change or "change_tag" in result or "change_fee_minor" in result:
        return
    for row in adult:
        if row["kind"] != "change":
            continue
        if change == "不可改票" and (row.get("allowed") or row.get("fee")):
            return
        if change != "不可改票" and row.get("allowed") is False and "period" not in row:
            return
    result["change_tag"] = change
    if change.startswith("TWD") and change.endswith("起"):
        result.update(change_fee_minor=int(Decimal(change[3:-1]) * 100), change_currency="TWD")


class _UnattributedQuote(FareOffer):
    source: None = None


def unattributed_conditions(offer, prices_terms, leg_count):
    """A mixed prices response can prove terms without proving a supplier."""
    return _project(_UnattributedQuote, offer, prices_terms, None, "skipped", leg_count)


def merge_conditions(offer, prices_terms, penalties_terms, *, penalties_status=None, legacy_leg_count=None):
    return _project(FareOffer, offer, prices_terms, penalties_terms, penalties_status, legacy_leg_count)


def _project(model, offer, prices_terms, penalties_terms, penalties_status, legacy_leg_count):
    """Keep list facts, then prefer scoped details over supplemental summaries."""
    result = {k: v for k, v in offer.items() if v is not None}
    sources = [terms for terms in (prices_terms, penalties_terms) if isinstance(terms, dict)]
    evidence, bag_conflict = _merge_bags(result, sources, legacy_leg_count)
    _merge_penalties(result, sources)
    _merge_tags(result, sources)
    if penalties_status is not None:
        if penalties_status == "provided":
            # Verify the endpoint independently, including rules that repeat
            # list facts. Baggage alone cannot confirm refund/change terms.
            rules = {}
            terms = [penalties_terms] if isinstance(penalties_terms, dict) else []
            _merge_penalties(rules, terms)
            _merge_tags(rules, terms)
            details = rules.pop("penalties", ())
            rules.pop("change_currency", None)  # Currency alone confirms no fee.
            if not (any(result.get(k) == v for k, v in rules.items())
                    or any(row.items() <= saved.items() for row in details
                           if "fee" in row or "allowed" in row
                           for saved in result.get("penalties", ()))):
                penalties_status = "unavailable"
        if bag_conflict:
            status = "conflict"
        elif penalties_status == "failed":
            status = "partial" if result != offer else "failed"
        elif penalties_status == "provided":
            status = "matched"
        elif result == offer:
            status = "unavailable"
        else:
            status = "partial"
        result.update(condition_status=status, baggage_evidence=evidence, penalties_status=penalties_status)
    return model.model_validate(result).model_dump(exclude_none=True)
