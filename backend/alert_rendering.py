"""Presentation of a fare alert for supported notification providers."""

import json
from html import escape

from notification_util import RichMessage

CTA = "查看訂購頁"


def _units(value):
    return len(value.encode("utf-16-le")) // 2


def fits_telegram(text):
    return len(text) <= 4000 and _units(text) <= 4096


def _telegram(view, text):
    prefix = text[: -len(view.url)]
    rendered = prefix + CTA
    header = view.route_date + "\n" + view.price + "\n"
    if not fits_telegram(rendered) or not rendered.startswith(header):
        return None
    entities = []
    for value, pos in ((view.route_date, 0), (view.price, len(view.route_date) + 1)):
        entities.append(
            {"type": "bold", "offset": _units(rendered[:pos]), "length": _units(value)}
        )
    entities.append(
        {
            "type": "text_link",
            "offset": _units(prefix),
            "length": _units(CTA),
            "url": view.url,
        }
    )
    return RichMessage(telegram_text=rendered, telegram_entities=entities)


def _email(view):
    details = "".join(
        '<p style="margin:8px 0">' + escape(item) + "</p>" for item in view.details
    )
    html = (
        '<div style="font-family:Arial,sans-serif;max-width:600px;margin:auto;color:#17233b">'
        '<h2 style="margin:0 0 12px">' + escape(view.route_date) + "</h2>"
        '<div style="background:#eff6ff;padding:16px;border-radius:12px">'
        '<p style="font-size:24px;font-weight:bold;color:#2563eb;margin:0 0 8px">'
        + escape(view.amount)
        + "</p>"
        + '<p style="margin:0">' + escape(view.source_mode) + "</p></div>"
        + details
        + '<p style="color:#64748b;font-size:13px">'
        + escape(view.disclaimer)
        + "</p>"
        '<p><a style="display:inline-block;background:#2563eb;color:white;padding:12px 20px;border-radius:8px;text-decoration:none" href="'
        + escape(view.url, quote=True)
        + '">'
        + CTA
        + "</a></p></div>"
    )
    return RichMessage(email_html=html)


def _line(view):
    contents = [
        {
            "type": "text",
            "text": view.route_date,
            "weight": "bold",
            "size": "lg",
            "wrap": True,
        },
        {
            "type": "box",
            "layout": "horizontal",
            "spacing": "sm",
            "contents": [
                {
                    "type": "text",
                    "text": view.amount,
                    "weight": "bold",
                    "color": "#2563EB",
                    "wrap": True,
                    "size": "md",
                    "flex": 2,
                },
                {
                    "type": "text",
                    "text": view.source_mode,
                    "wrap": True,
                    "size": "sm",
                    "flex": 1,
                },
            ],
        },
    ]
    contents.extend(
        {"type": "text", "text": item, "wrap": True, "size": "sm", "color": "#475569"}
        for item in view.details
        if item
    )
    contents.append(
        {
            "type": "text",
            "text": view.disclaimer,
            "wrap": True,
            "size": "xs",
            "color": "#64748B",
        }
    )
    bubble = {
        "type": "bubble",
        "body": {
            "type": "box",
            "layout": "vertical",
            "spacing": "md",
            "contents": contents,
        },
        "footer": {
            "type": "box",
            "layout": "vertical",
            "contents": [
                {
                    "type": "button",
                    "style": "primary",
                    "action": {"type": "uri", "label": CTA, "uri": view.url},
                }
            ],
        },
    }
    message = {
        "type": "flex",
        "altText": (view.route_date + " " + view.price)[:390] + " 以訂購頁為準",
        "contents": bubble,
    }
    # requests serializes JSON with ASCII escapes and default separators.
    if len(json.dumps(message).encode("utf-8")) > 30 * 1024:
        return None
    return RichMessage(line_flex=message)


def render_alert(channel, view, text):
    if not text.endswith("\n" + view.url):
        return None
    if channel == "telegram":
        return _telegram(view, text)
    if channel == "email":
        return _email(view)
    if channel == "line":
        return _line(view)
    return None
