"""
notifier.py - HTML e-mail alerts over standard SMTP (smtplib + email.mime).

Settings come from the .env file next to this script (editable from the UI):

    SMTP_HOST=smtp.gmail.com
    SMTP_PORT=587
    SMTP_SECURITY=starttls        # starttls | ssl | none
    SMTP_USER=you@gmail.com
    SMTP_PASSWORD=abcdefghijklmnop  # Gmail App Password (16 chars, no spaces)
    ALERT_FROM=you@gmail.com
    ALERT_TO=you@gmail.com, partner@example.com
"""

from __future__ import annotations

import html
import os
import smtplib
import ssl
from datetime import datetime
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.utils import formatdate, make_msgid
from typing import Any, Iterable

from dotenv import load_dotenv, set_key

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
ENV_PATH = os.path.join(BASE_DIR, ".env")

SMTP_KEYS = ["SMTP_HOST", "SMTP_PORT", "SMTP_SECURITY", "SMTP_USER", "SMTP_PASSWORD", "ALERT_FROM", "ALERT_TO"]
SMTP_DEFAULTS = {"SMTP_HOST": "smtp.gmail.com", "SMTP_PORT": "587", "SMTP_SECURITY": "starttls"}


# --------------------------------------------------------------------------- #
# Settings
# --------------------------------------------------------------------------- #
def get_smtp_settings() -> dict[str, str]:
    load_dotenv(ENV_PATH, override=True)
    return {k: os.environ.get(k, SMTP_DEFAULTS.get(k, "")).strip() for k in SMTP_KEYS}


def save_smtp_settings(values: dict[str, str]) -> None:
    if not os.path.exists(ENV_PATH):
        open(ENV_PATH, "a", encoding="utf-8").close()
    for k in SMTP_KEYS:
        if k in values and values[k] is not None:
            set_key(ENV_PATH, k, str(values[k]).strip(), quote_mode="never")
            os.environ[k] = str(values[k]).strip()


def smtp_configured(s: dict[str, str] | None = None) -> bool:
    s = s or get_smtp_settings()
    return bool(s["SMTP_HOST"] and s["SMTP_PORT"] and s["ALERT_TO"] and (s["ALERT_FROM"] or s["SMTP_USER"]))


# --------------------------------------------------------------------------- #
# Sending
# --------------------------------------------------------------------------- #
def send_email(subject: str, html_body: str, text_body: str, settings: dict[str, str] | None = None) -> None:
    s = settings or get_smtp_settings()
    if not smtp_configured(s):
        raise RuntimeError("SMTP is not configured - fill in the Email settings (or .env) first.")
    sender = s["ALERT_FROM"] or s["SMTP_USER"]
    recipients = [r.strip() for r in s["ALERT_TO"].replace(";", ",").split(",") if r.strip()]

    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"] = sender
    msg["To"] = ", ".join(recipients)
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = make_msgid(domain="flight-deal-tracker.local")
    msg.attach(MIMEText(text_body, "plain", "utf-8"))
    msg.attach(MIMEText(html_body, "html", "utf-8"))

    port = int(s["SMTP_PORT"] or 587)
    security = (s["SMTP_SECURITY"] or "starttls").lower()
    ctx = ssl.create_default_context()
    if security == "ssl":
        server = smtplib.SMTP_SSL(s["SMTP_HOST"], port, context=ctx, timeout=30)
    else:
        server = smtplib.SMTP(s["SMTP_HOST"], port, timeout=30)
    try:
        server.ehlo()
        if security == "starttls":
            server.starttls(context=ctx)
            server.ehlo()
        if s["SMTP_USER"] and s["SMTP_PASSWORD"]:
            server.login(s["SMTP_USER"], s["SMTP_PASSWORD"].replace(" ", ""))
        server.sendmail(sender, recipients, msg.as_string())
    finally:
        try:
            server.quit()
        except smtplib.SMTPException:
            pass


# --------------------------------------------------------------------------- #
# Formatting
# --------------------------------------------------------------------------- #
def _e(x: Any) -> str:
    return html.escape("" if x is None else str(x))


def _mins(m: int | None) -> str:
    if m is None:
        return "-"
    return f"{m // 60}h {m % 60:02d}m"


def _get(d: Any, key: str, default: Any = None) -> Any:
    """Works with Itinerary objects and plain dicts (DB rows)."""
    if isinstance(d, dict):
        return d.get(key, default)
    return getattr(d, key, default)


def _layovers(d: Any) -> list[dict[str, Any]]:
    lays = _get(d, "layovers", []) or []
    return [l if isinstance(l, dict) else l.__dict__ for l in lays]


def _deal_html(d: Any, idx: int) -> str:
    lays = _layovers(d)
    overnight_tag = ' <span style="color:#b45309">(overnight)</span>'
    lay_rows = "".join(
        f"<tr><td style='padding:4px 8px;color:#555'>Stop {i}</td>"
        f"<td style='padding:4px 8px'>{_e(l.get('city') or l.get('airport'))}"
        f"<br><span style='color:#888;font-size:12px'>{_e(l.get('airport'))}</span></td>"
        f"<td style='padding:4px 8px;font-weight:600'>{_mins(l.get('minutes'))}"
        f"{overnight_tag if l.get('overnight') else ''}</td></tr>"
        for i, l in enumerate(lays, start=1)
    ) or "<tr><td colspan='3' style='padding:4px 8px;color:#888'>No layover details</td></tr>"

    trip = _get(d, "trip_type")
    ret_from = _get(d, "return_from") or _get(d, "destination")
    if trip == "multi_city":
        route = (f"{_e(_get(d, 'origin'))} &rarr; {_e(_get(d, 'destination'))} &nbsp;|&nbsp; "
                 f"{_e(ret_from)} &rarr; {_e(_get(d, 'origin'))}")
    else:
        route = f"{_e(_get(d, 'origin'))} &harr; {_e(_get(d, 'destination'))}"

    ret = _get(d, "return_info") or {}
    ret_html = ""
    if ret.get("ok"):
        rl = ", ".join(f"{_e(l.get('city') or l.get('airport'))} {_mins(l.get('minutes'))}" for l in ret.get("layovers", []))
        ret_html = (f"<p style='margin:8px 0 0;color:#166534;font-size:13px'>&#10003; Compliant return on "
                    f"{_e(_get(d, 'return_date'))}: {_e(ret.get('airlines'))}, {ret.get('stops')} stops, "
                    f"departs {_e(ret.get('depart_time'))}, {_mins(ret.get('duration_min'))} "
                    f"(layovers: {rl or '-'}). {ret.get('options', 0)} qualifying return option(s).</p>")

    price = _get(d, "price")
    return f"""
    <div style="border:1px solid #e5e7eb;border-radius:10px;padding:16px;margin:0 0 16px;background:#fff">
      <div style="display:flex;justify-content:space-between">
        <div>
          <div style="font-size:12px;color:#6b7280">DEAL #{idx} &middot; {'Multi-city' if trip == 'multi_city' else 'Round trip'}</div>
          <div style="font-size:20px;font-weight:700;margin:2px 0">{route}</div>
          <div style="color:#374151">{_e(_get(d, 'airlines'))} &middot; {_get(d, 'stops')} stops &middot; {_mins(_get(d, 'duration_min'))} outbound</div>
        </div>
      </div>
      <div style="font-size:28px;font-weight:800;color:#047857;margin:10px 0">
        {_e(_get(d, 'currency'))} {price:,.0f}</div>
      <table style="font-size:14px;margin:4px 0 8px">
        <tr><td style="padding:2px 8px 2px 0;color:#555">Outbound</td>
            <td>{_e(_get(d, 'depart_date'))} &middot; departs {_e(_get(d, 'depart_time'))} from {_e(_get(d, 'origin'))},
                arrives {_e(_get(d, 'arrive_time'))} {_e(_get(d, 'arrive_date_text'))}</td></tr>
        <tr><td style="padding:2px 8px 2px 0;color:#555">Return</td>
            <td>{_e(_get(d, 'return_date'))} from {_e(ret_from)}</td></tr>
      </table>
      <table style="font-size:14px;border-collapse:collapse;background:#f9fafb;border-radius:6px">
        <tr><th colspan="3" style="text-align:left;padding:6px 8px">Outbound layovers</th></tr>{lay_rows}
      </table>
      {ret_html}
      <p style="margin:14px 0 0"><a href="{_e(_get(d, 'url'))}"
         style="background:#1a73e8;color:#fff;padding:10px 16px;border-radius:6px;text-decoration:none;font-weight:600">
         View &amp; book on Google Flights</a></p>
    </div>"""


def build_alert(deals: list[Any], cfg: dict[str, Any]) -> tuple[str, str, str]:
    best = min(deals, key=lambda d: _get(d, "price") or 1e12)
    subject = (f"✈ Flight deal: {_get(best, 'origin')}→{_get(best, 'destination')} "
               f"{_get(best, 'currency')} {_get(best, 'price'):,.0f}"
               + (f" (+{len(deals) - 1} more)" if len(deals) > 1 else ""))
    rules = (f"&ge;{cfg.get('min_stops', 2)} stops &middot; layovers &lt; {cfg.get('max_layover_hours')} h &middot; "
             f"price &lt; {cfg.get('currency')} {float(cfg.get('max_price', 0)):,.0f} &middot; "
             f"departs {cfg.get('depart_after')}&ndash;{cfg.get('depart_before')}")
    cards = "".join(_deal_html(d, i) for i, d in enumerate(deals[:25], start=1))
    more = f"<p style='color:#6b7280'>…and {len(deals) - 25} more in the dashboard.</p>" if len(deals) > 25 else ""
    html_body = f"""<!DOCTYPE html><html><body style="margin:0;background:#f3f4f6;font-family:Segoe UI,Arial,sans-serif">
    <div style="max-width:680px;margin:0 auto;padding:24px">
      <h2 style="margin:0 0 4px">{len(deals)} new qualifying fare{'s' if len(deals) != 1 else ''} found</h2>
      <p style="margin:0 0 16px;color:#4b5563;font-size:13px">Rules: {rules}</p>
      {cards}{more}
      <p style="color:#9ca3af;font-size:11px">Sent by your open-source Flight Deal Tracker at
         {datetime.now():%Y-%m-%d %H:%M}. Prices come from Google Flights and can change at any time.</p>
    </div></body></html>"""

    lines = [f"{len(deals)} new qualifying fare(s):", ""]
    for d in deals[:25]:
        lay = ", ".join(f"{l.get('city') or l.get('airport')} {_mins(l.get('minutes'))}" for l in _layovers(d))
        lines.append(f"- {_get(d, 'origin')}->{_get(d, 'destination')} (return {_get(d, 'return_date')} from "
                     f"{_get(d, 'return_from') or _get(d, 'destination')}): {_get(d, 'currency')} {_get(d, 'price'):,.0f}, "
                     f"{_get(d, 'airlines')}, {_get(d, 'stops')} stops, departs {_get(d, 'depart_time')}, "
                     f"layovers: {lay or '-'}")
        lines.append(f"  {_get(d, 'url')}")
    return subject, html_body, "\n".join(lines)


def send_deal_alert(deals: Iterable[Any], cfg: dict[str, Any]) -> None:
    deals = list(deals)
    if not deals:
        return
    subject, html_body, text_body = build_alert(deals, cfg)
    send_email(subject, html_body, text_body)


def send_test_email(settings: dict[str, str] | None = None) -> None:
    sample = {
        "origin": "BUF", "destination": "MAA", "return_from": "BLR", "trip_type": "multi_city",
        "depart_date": "2027-06-25", "return_date": "2027-09-03", "airlines": "Air Canada, Lufthansa, Air India",
        "stops": 2, "duration_min": 27 * 60 + 35, "depart_time": "6:10 PM", "arrive_time": "11:45 PM",
        "arrive_date_text": "Saturday, June 26", "price": 1789.0, "currency": "CAD",
        "url": "https://www.google.com/travel/flights",
        "layovers": [{"airport": "Frankfurt Airport", "city": "Frankfurt", "minutes": 165, "overnight": False},
                     {"airport": "Indira Gandhi International Airport", "city": "New Delhi", "minutes": 230,
                      "overnight": False}],
        "return_info": None,
    }
    subject, html_body, text_body = build_alert([sample], {"min_stops": 2, "max_layover_hours": 6,
                                                           "currency": "CAD", "max_price": 2000,
                                                           "depart_after": "17:00", "depart_before": "23:59"})
    html_body = html_body.replace("<h2 style=\"margin:0 0 4px\">",
                                  "<h2 style=\"margin:0 0 4px\">[TEST - sample data] ", 1)
    send_email("[TEST] " + subject, html_body, "[TEST - sample data]\n" + text_body, settings)


if __name__ == "__main__":
    send_test_email()
    print("Test e-mail sent.")
