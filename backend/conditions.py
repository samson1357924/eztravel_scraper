"""Project provider fare terms into bounded facts, never free-form descriptions."""

import re
from decimal import Decimal

from pydantic import ValidationError

from .contracts import Baggage, FareOffer, Penalty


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


def _allowance(value):
    if not isinstance(value, dict):
        return None
    for field in ("weightPieceText", "text"):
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
        if re.fullmatch(r"(?:每成人|成人|行李每成人)?[1-9][0-9]?(?:件|KG)(?:每件[1-9][0-9]?KG)?", text):
            return re.sub(r"^(?:行李每成人|每成人|成人)", "", text)
    return None


def _combined_kg(item):
    weights = set()
    for field in ("carryOn", "personal", None):
        bag = item.get(field) if field else item
        if isinstance(bag, dict):
            for key in ("weightPieceText", "text"):
                match = re.fullmatch(
                    r"個人物品和手提行李的總重量不可超過([1-9][0-9]?)(?:公斤|KG)。?",
                    _label(bag.get(key)),
                )
                if match:
                    weights.add(int(match[1]))
    return weights.pop() if len(weights) == 1 else None


def _baggage(item):
    try:
        row = Baggage(
            segment=item.get("segmentNo"), sequence=item.get("sequenceNo"),
            passenger=_passenger(item.get("passengerType")),
            check_in=_allowance(item.get("checkIn")),
            carry_on=_allowance(item.get("carryOn")),
            personal=_allowance(item.get("personal")),
            combined_kg=_combined_kg(item),
        ).model_dump(exclude_none=True)
        if row.keys() & {"check_in", "carry_on", "personal", "combined_kg"}:
            return row
    except ValidationError:
        pass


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
        return currency + amount.replace(",", "") + (fraction or "") + suffix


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
                        if not re.fullmatch(
                            r"(?:航班|班機)?(?:起飛|出發)(?:前|後)(?:[0-9]{1,4}(?:小時|天|分鐘)(?:內|外|以上|或之前)?)?", period
                        ):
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
                        if restriction:
                            if allowed is True:
                                continue
                            allowed = False
                        if fee or allowed is not None:
                            yield Penalty(kind=kind, usage=scope, passenger=passenger,
                                          period=period, fee=fee, allowed=allowed, restriction=restriction)


def merge_conditions(offer, prices_terms, penalties_terms):
    """Use only positive evidence from prices.farePenalties and penalties.data."""
    result = {k: v for k, v in offer.items() if v is not None}
    bags = list(result.get("baggage", []))
    penalties = list(result.get("penalties", []))
    for terms in (prices_terms, penalties_terms):
        if not isinstance(terms, dict):
            continue
        for item in _items(terms.get("baggageFormats")):
            bag = _baggage(item)
            if bag and bag not in bags and len(bags) < 8:
                bags.append(bag)
        for penalty in _penalties(terms.get("penaltyFormat")):
            if len(penalties) >= 12:
                break
            row = penalty.model_dump(exclude_none=True)
            if row not in penalties:
                penalties.append(row)
        refund = _label(terms.get("refundTag"))
        if refund in ("可退票", "不可退票", "不得退票"):
            result.setdefault("refundable", refund == "可退票")
        refund_fee = _fee(refund, "refund")
        if refund_fee:
            result.setdefault("refund_tag", refund_fee)
        change = _label(terms.get("rebookTag"))
        tag = _fee(change, "change")
        if change in ("不可改票", "不可更改", "不可變更"):
            tag = "不可改票"
        if tag and "change_tag" not in result and "change_fee_minor" not in result:
            result["change_tag"] = tag
            if tag.startswith("TWD") and tag.endswith("起"):
                amount = int(Decimal(tag[3:-1]) * 100)
                if amount:
                    result.update(change_fee_minor=amount, change_currency="TWD")
        tag = _label(terms.get("baggageTag")).upper().replace("公斤", "KG")
        if tag in ("無免費託運行李", "無免費託運", "不含免費託運行李") and "baggage_kg" not in result:
            result.setdefault("checked_baggage", False)
        elif match := re.fullmatch(r"(?:行李)?(?:每)?成人([1-9][0-9]?)KG", tag):
            if result.setdefault("checked_baggage", True):
                result.setdefault("baggage_kg", int(match[1]))
    if bags:
        result["baggage"] = bags
        adult = [b.get("check_in") for b in bags if b["passenger"] == "adult"]
        if adult and len(set(adult)) == 1 and adult[0]:
            if adult[0] == "無" and "baggage_kg" not in result:
                result.setdefault("checked_baggage", False)
            elif result.setdefault("checked_baggage", True) and adult[0].endswith("KG") and "件" not in adult[0]:
                result.setdefault("baggage_kg", int(adult[0][:-2]))
    if penalties:
        result["penalties"] = penalties
    return FareOffer.model_validate(result).model_dump(exclude_none=True)
