"""Weather Report Mail (single-file weather + news + email app).

Fetches at the same time:
    * current weather + next 12 hours (Open-Meteo)
    * 2 latest India weather news items (Google News RSS)
    * 2 latest international weather news items (Google News RSS)
then prints one combined report and emails it as an HTML page. No prompts,
no menu. Meant to run unattended locally or from GitHub Actions
(.github/workflows/weather.yml).

Usage:
    python app.py              fetch weather + news, print, send the email
    python app.py --no-email   same run, but skip sending the email

Configuration (environment variables, .env locally, GitHub Actions secrets):
    SENDER_EMAIL, SENDER_APP_PASSWORD, RECEIVER_EMAIL
"""
import argparse
import html
import logging
import math
import os
import re
import smtplib
import ssl
import sys
import time
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from email.message import EmailMessage
from email.utils import parsedate_to_datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path
from zoneinfo import ZoneInfo

import requests
from dotenv import load_dotenv

# ---------------------------------------------------------------- CONFIGURATION
LATITUDE = 10.9940          # edit to your exact location
LONGITUDE = 76.9630

IST = ZoneInfo("Asia/Kolkata")

OPEN_METEO_URL = "https://api.open-meteo.com/v1/forecast"
SMTP_SERVER, SMTP_PORT = "smtp.gmail.com", 587

HEAVY_RAIN_MM_PER_HOUR = 7.6    # rule used by this app, not an official warning
STRONG_GUST_KMH = 40            # rule used by this app, not an official warning
HOURS_AHEAD = 12

# Every network fetch gets 10 s and 2 attempts.
FETCH_ATTEMPTS = 2
FETCH_TIMEOUT_SECONDS = 10
NEWS_ITEMS = 2                  # news items kept per group
NEWS_ATTEMPTS = 3               # Google News can rate-limit (HTTP 429)
EMAIL_RETRIES = 2               # extra send attempts after an email failure
EMAIL_RETRY_WAIT_SECONDS = 5

# Google News RSS search feeds (no API key needed).
INDIA_NEWS_URL = (
    "https://news.google.com/rss/search?q=weather+India+"
    "(rain+OR+cyclone+OR+IMD+OR+heatwave)+when:2d&hl=en-IN&gl=IN&ceid=IN:en")
WORLD_NEWS_URL = (
    "https://news.google.com/rss/search?q=weather+"
    "(storm+OR+hurricane+OR+heatwave+OR+flood)+when:2d&hl=en-US&gl=US&ceid=US:en")

# Used to keep India stories out of the international group.
INDIA_PATTERNS = tuple(re.compile(p, re.I) for p in (
    r"\bindia\b", r"\bindian\b", r"\bdelhi\b", r"\bmumbai\b", r"\bchennai\b",
    r"\bkolkata\b", r"\bbengaluru\b", r"\bbangalore\b", r"\bhyderabad\b",
    r"\bkerala\b", r"\btamil nadu\b", r"\bpune\b", r"\bgujarat\b",
    r"\bimd\b", r"times of india", r"hindustan times", r"\bndtv\b",
    r"the hindu",
))

BASE_DIR = Path(__file__).resolve().parent
LOG_DIR = BASE_DIR / "logs"
LOG_DIR.mkdir(exist_ok=True)
# .env is used locally only; GitHub Actions provides the same names as secrets.
load_dotenv(BASE_DIR / ".env")

WEATHER_CODES = {
    0: "Clear sky", 1: "Mainly clear", 2: "Partly cloudy", 3: "Overcast",
    45: "Fog", 48: "Depositing rime fog",
    51: "Light drizzle", 53: "Moderate drizzle", 55: "Dense drizzle",
    56: "Light freezing drizzle", 57: "Dense freezing drizzle",
    61: "Slight rain", 63: "Moderate rain", 65: "Heavy rain",
    66: "Light freezing rain", 67: "Heavy freezing rain",
    71: "Slight snow", 73: "Moderate snow", 75: "Heavy snow", 77: "Snow grains",
    80: "Slight rain showers", 81: "Moderate rain showers", 82: "Violent rain showers",
    85: "Slight snow showers", 86: "Heavy snow showers",
    95: "Thunderstorm", 96: "Thunderstorm with slight hail",
    99: "Thunderstorm with heavy hail",
}

log = logging.getLogger("weather_agent")


class AgentError(Exception):
    """An expected, user-readable failure."""


def setup_logging():
    if log.handlers:                    # avoid duplicate lines if imported twice
        return
    log.setLevel(logging.INFO)
    fmt = logging.Formatter("%(asctime)s | %(levelname)s | %(message)s")
    fmt.converter = lambda secs: datetime.fromtimestamp(secs, IST).timetuple()
    try:
        handlers = [RotatingFileHandler(LOG_DIR / "agent.log", maxBytes=500_000,
                                        backupCount=3, encoding="utf-8")]
    except OSError:                     # read-only checkout: console logging only
        handlers = []
    handlers.append(logging.StreamHandler())
    for handler in handlers:
        handler.setFormatter(fmt)
        log.addHandler(handler)


def require_env(*names):
    values = [os.getenv(name, "").strip() for name in names]
    missing = [n for n, v in zip(names, values) if not v or v.startswith("your_")]
    if missing:
        raise AgentError("Missing values in .env or GitHub Actions secrets: "
                         + ", ".join(missing))
    return values


def redact_secrets(text):
    """Remove any secret value before an error is printed or logged."""
    text = str(text)
    for name in ("SENDER_APP_PASSWORD",):
        value = os.getenv(name, "").strip()
        if value:
            for variant in {value, value.replace(" ", "")}:
                text = text.replace(variant, "***")
    return text


# ---------------------------------------------------------------- WEATHER
def fetch_weather(attempts=FETCH_ATTEMPTS):
    """Fetch, validate and structure live data. Never returns made-up values."""
    if not (-90 <= LATITUDE <= 90 and -180 <= LONGITUDE <= 180):
        raise AgentError("Invalid coordinates. Check LATITUDE and LONGITUDE in app.py.")
    params = {
        "latitude": LATITUDE, "longitude": LONGITUDE, "timezone": "Asia/Kolkata",
        "forecast_days": 2, "wind_speed_unit": "kmh",
        "current": "temperature_2m,apparent_temperature,relative_humidity_2m,"
                   "weather_code,precipitation,rain,cloud_cover,wind_speed_10m,"
                   "wind_direction_10m,wind_gusts_10m,uv_index",
        "hourly": "temperature_2m,precipitation_probability,precipitation,"
                  "weather_code,wind_speed_10m,wind_gusts_10m,uv_index",
        "daily": "sunrise,sunset,temperature_2m_max,temperature_2m_min,"
                 "precipitation_probability_max,precipitation_sum,uv_index_max",
    }
    error = None
    for attempt in range(1, attempts + 1):
        try:
            response = requests.get(OPEN_METEO_URL, params=params,
                                    timeout=FETCH_TIMEOUT_SECONDS)
            response.raise_for_status()
            return structure_weather(response.json())
        except (requests.RequestException, ValueError, KeyError,
                TypeError, IndexError) as exc:
            error = exc
            log.warning("Weather attempt %d/%d failed: %s", attempt, attempts, exc)
            if attempt < attempts:
                time.sleep(3 * attempt)
    # Short, readable console line; the full detail is already in the log.
    raise AgentError(f"Could not get weather from Open-Meteo ({type(error).__name__})")


def structure_weather(raw):
    """Validate the API response. Raises KeyError/ValueError on bad data."""
    current, hourly, daily = raw["current"], raw["hourly"], raw["daily"]
    needed = ["temperature_2m", "apparent_temperature", "relative_humidity_2m",
              "weather_code", "precipitation", "rain", "cloud_cover",
              "wind_speed_10m", "wind_direction_10m", "wind_gusts_10m", "uv_index"]
    missing = [k for k in needed if current.get(k) is None]
    if missing:
        raise ValueError(f"Response is missing current values: {missing}")

    now = datetime.now(IST).replace(tzinfo=None)
    this_hour = now.replace(minute=0, second=0, microsecond=0)
    keys = ["temperature_2m", "precipitation_probability", "precipitation",
            "weather_code", "wind_speed_10m", "wind_gusts_10m", "uv_index"]
    hours = []
    for i, stamp in enumerate(hourly["time"]):
        moment = datetime.fromisoformat(stamp)
        if moment < this_hour or len(hours) >= HOURS_AHEAD:
            continue
        row = {k: hourly[k][i] for k in keys}
        if any(v is None for v in row.values()):
            raise ValueError(f"Incomplete hourly data at {stamp}")
        row["time"] = moment.strftime("%d %b %I:%M %p")
        row["condition"] = WEATHER_CODES.get(row["weather_code"], "Unknown")
        hours.append(row)
    if not hours:
        raise ValueError("No upcoming hourly forecast in response")

    days = []
    for i, date in enumerate(daily["time"]):
        day = {k: daily[k][i] for k in daily if k != "time"}
        day["date"] = date
        day["sunrise"] = datetime.fromisoformat(day["sunrise"]).strftime("%I:%M %p")
        day["sunset"] = datetime.fromisoformat(day["sunset"]).strftime("%I:%M %p")
        days.append(day)

    current = dict(current)
    current["condition"] = WEATHER_CODES.get(current["weather_code"], "Unknown")
    return {
        "latitude": LATITUDE, "longitude": LONGITUDE,
        "fetched_at": datetime.now(IST).strftime("%d %b %Y %I:%M %p IST"),
        "current": current, "hours": hours, "days": days,
        "checks": rule_checks(current, hours),
    }


def rule_checks(current, hours):
    """Plain threshold checks computed from the data."""
    heavy = [h["time"] for h in hours
             if h["precipitation"] >= HEAVY_RAIN_MM_PER_HOUR
             or h["weather_code"] in (65, 67, 82, 95, 96, 99)]
    gust = max([current["wind_gusts_10m"]] + [h["wind_gusts_10m"] for h in hours])
    return {
        "heavy_rain_or_storm_hours": heavy,
        "max_gust_kmh": gust,
        "strong_wind": gust >= STRONG_GUST_KMH,
        "max_rain_probability": max(h["precipitation_probability"] for h in hours),
    }


def compass(degrees):
    points = ["N", "NE", "E", "SE", "S", "SW", "W", "NW"]
    return points[math.floor((degrees + 22.5) / 45) % 8]


def weather_rows(w):
    c, today, first = w["current"], w["days"][0], w["hours"][0]
    return [
        ("Condition", c["condition"]),
        ("Temperature", f"{c['temperature_2m']} °C"),
        ("Feels like", f"{c['apparent_temperature']} °C"),
        ("Humidity", f"{c['relative_humidity_2m']} %"),
        ("Rain probability (this hour)", f"{first['precipitation_probability']} %"),
        ("Rainfall (current)", f"{c['rain']} mm"),
        ("Total precipitation (current)", f"{c['precipitation']} mm"),
        ("Wind", f"{c['wind_speed_10m']} km/h from {compass(c['wind_direction_10m'])} "
                 f"({c['wind_direction_10m']}°)"),
        ("Wind gusts", f"{c['wind_gusts_10m']} km/h"),
        ("Cloud cover", f"{c['cloud_cover']} %"),
        ("UV index", c["uv_index"]),
        ("Sunrise / Sunset", f"{today['sunrise']} / {today['sunset']}"),
    ]


def print_weather(w):
    print(f"\n--- Weather from Open-Meteo, fetched {w['fetched_at']} ---")
    for label, value in weather_rows(w):
        print(f"{label:<30}: {value}")
    print("\nTime             Temp   Rain%  Rain mm  Wind  Condition")
    for h in w["hours"]:
        print(f"{h['time']:<16} {h['temperature_2m']:<6} "
              f"{h['precipitation_probability']:<6} {h['precipitation']:<8} "
              f"{h['wind_speed_10m']:<5} {h['condition']}")


# ---------------------------------------------------------------- NEWS
def parse_pubdate(text):
    """Feed date (RFC 822) -> timezone-aware IST datetime, or None."""
    try:
        moment = parsedate_to_datetime((text or "").strip())
    except (TypeError, ValueError):
        return None
    if moment is None:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(IST)


def format_ist(moment):
    return moment.strftime("%d %b %Y %I:%M %p IST") if moment else "time unknown"


def parse_news(raw, exclude_india=False):
    """Parse Google News RSS: newest first, no duplicate titles, newest 2 kept."""
    root = ET.fromstring(raw)
    items, seen = [], set()
    for node in root.iter("item"):
        title = (node.findtext("title") or "").strip()
        link = (node.findtext("link") or "").strip()
        source = (node.findtext("source") or "").strip() or "Unknown source"
        # Google News ends every title with " - Publisher"; the source is
        # printed separately, so drop the duplicate suffix.
        if title.lower().endswith(f" - {source.lower()}"):
            title = title[:-(len(source) + 3)].strip()
        if not title or not link:
            continue
        key = " ".join(title.lower().split())
        if key in seen:
            continue
        if exclude_india and any(p.search(f"{title} {source}")
                                 for p in INDIA_PATTERNS):
            continue
        seen.add(key)
        items.append({
            "title": title, "source": source, "link": link,
            "published": parse_pubdate(node.findtext("pubDate")),
        })
    sort_key = datetime.min.replace(tzinfo=timezone.utc)
    items.sort(key=lambda i: i["published"] or sort_key, reverse=True)
    return items[:NEWS_ITEMS]


def fetch_news(url, exclude_india=False, attempts=NEWS_ATTEMPTS):
    """Download and parse one RSS feed. Raises AgentError after the last attempt."""
    error = "no response"
    for attempt in range(1, attempts + 1):
        try:
            response = requests.get(
                url, timeout=FETCH_TIMEOUT_SECONDS,
                headers={"User-Agent": "Mozilla/5.0 WeatherReportAgent"})
            response.raise_for_status()
            items = parse_news(response.content, exclude_india)
            if len(items) < NEWS_ITEMS:
                raise ValueError(f"feed had only {len(items)} usable item(s)")
            return items
        except (requests.RequestException, ET.ParseError, ValueError,
                TypeError) as exc:
            error = f"{type(exc).__name__}: {exc}"
            log.warning("News attempt %d/%d failed (%s)", attempt, attempts, error)
            if attempt < attempts:
                # Google rate-limits (HTTP 429) busy or shared IPs; wait longer.
                status = getattr(getattr(exc, "response", None), "status_code", None)
                time.sleep(5 * attempt if status == 429 else 2 * attempt)
    raise AgentError(f"could not fetch the news feed ({error})")


def print_news(items):
    """Print number, title, source, published time in IST and the link."""
    for number, item in enumerate(items, 1):
        print(f"\n{number}. {item['title']}")
        print(f"   Source    : {item['source']}")
        print(f"   Published : {format_ist(item['published'])}")
        print(f"   Link      : {item['link']}")


def fetch_everything():
    """Fetch weather and both news feeds at the same time. Never raises.

    Returns {name: (data, error_text)} so one failed part never hides the rest.
    """
    jobs = {
        "weather": fetch_weather,
        "india_news": lambda: fetch_news(INDIA_NEWS_URL),
        "world_news": lambda: fetch_news(WORLD_NEWS_URL, exclude_india=True),
    }
    results = {}
    with ThreadPoolExecutor(max_workers=len(jobs), thread_name_prefix="fetch") as pool:
        futures = [(name, pool.submit(job)) for name, job in jobs.items()]
        for name, future in futures:        # wait for ALL before printing anything
            try:
                results[name] = (future.result(), None)
            except Exception as exc:
                results[name] = (None, str(exc) or type(exc).__name__)
    return results


# ---------------------------------------------------------------- EMAIL
CELL = "border:1px solid #e6dcef;padding:8px;text-align:left;vertical-align:top;"


def esc(value):
    return html.escape(str(value))


def table(rows, header=None):
    out = ['<table role="presentation" width="100%" cellpadding="0" cellspacing="0" '
           'style="border-collapse:collapse;font-size:13px;margin-bottom:8px;">']
    if header:
        out.append("<tr>" + "".join(
            f'<th style="{CELL}background:#f3ecf9;">{esc(h)}</th>' for h in header)
            + "</tr>")
    for row in rows:
        out.append("<tr>" + "".join(
            f'<td style="{CELL}">{esc(v)}</td>' for v in row) + "</tr>")
    return "".join(out) + "</table>"


def heading(text):
    return (f'<h2 style="font-size:16px;color:#5b4375;margin:22px 0 8px;'
            f'border-bottom:2px solid #f3d9e6;padding-bottom:4px;">{esc(text)}</h2>')


def news_section(title, items):
    """One news group for the email (heading + table)."""
    if not items:
        return heading(title) + "<p>News unavailable for this run.</p>"
    rows = [(n["title"], n["source"], format_ist(n["published"]), n["link"])
            for n in items]
    return heading(title) + table(
        rows, ("Headline", "Source", "Published (IST)", "Link"))


def build_html(w, india_news=None, world_news=None):
    c, checks = w["current"], w["checks"]
    generated = datetime.now(IST).strftime("%d %b %Y, %I:%M %p IST")
    heavy = ", ".join(checks["heavy_rain_or_storm_hours"]) or "None in the forecast hours"
    check_rows = [
        ("Heavy rain or storm hours", heavy),
        ("Highest rain probability", f"{checks['max_rain_probability']} %"),
        ("Highest wind gust",
         f"{checks['max_gust_kmh']} km/h"
         f"{' (strong)' if checks['strong_wind'] else ''}"),
    ]
    hour_rows = [(h["time"], f"{h['temperature_2m']} °C",
                  f"{h['precipitation_probability']} % / {h['precipitation']} mm",
                  f"{h['wind_speed_10m']} km/h", h["condition"]) for h in w["hours"]]
    day_rows = [(d["date"], f"{d['temperature_2m_min']} to {d['temperature_2m_max']} °C",
                 f"{d['precipitation_probability_max']} % / {d['precipitation_sum']} mm",
                 d["uv_index_max"]) for d in w["days"]]
    summary = (f"{c['condition']}, {c['temperature_2m']} °C "
               f"(feels like {c['apparent_temperature']} °C).")
    # Each news group gets its own heading, with title, source, time and link.
    news_html = (news_section("India weather news", india_news)
                 + news_section("International weather news", world_news))
    body = "".join([
        heading("Current weather summary (Open-Meteo data)"), f"<p>{esc(summary)}</p>",
        heading("Weather details"), table(weather_rows(w)),
        heading("Checks calculated from the data"), table(check_rows),
        heading("Upcoming hourly forecast"),
        table(hour_rows, ("Time", "Temp", "Rain", "Wind", "Condition")),
        heading("Today and tomorrow"),
        table(day_rows, ("Date", "Temp range", "Rain", "Max UV")),
        news_html,
    ])
    return f"""<!DOCTYPE html>
<html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"></head>
<body style="margin:0;padding:8px;background:#ffffff;color:#333333;
font-family:Segoe UI,Arial,sans-serif;line-height:1.5;">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0">
<tr><td align="center">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0"
style="max-width:640px;text-align:left;"><tr><td>
<h1 style="font-size:21px;color:#5b4375;background:#f8f2fc;padding:16px;margin:0;">
Weather Report</h1>
<p style="font-size:13px;">Coordinates: {w['latitude']}, {w['longitude']}<br>
Report generated: {generated}<br>Weather fetched: {esc(w['fetched_at'])}</p>
{body}
<p style="font-size:12px;color:#666666;">Weather data by Open-Meteo.com (model
forecast). News headlines from Google News RSS. These are not safety
guarantees; check official IMD alerts before travelling.</p>
</td></tr></table></td></tr></table></body></html>"""


def smtp_connect():
    sender, password = require_env("SENDER_EMAIL", "SENDER_APP_PASSWORD")
    server = None
    try:
        server = smtplib.SMTP(SMTP_SERVER, SMTP_PORT, timeout=30)
        server.starttls(context=ssl.create_default_context())
        server.login(sender, password.replace(" ", ""))
        return server
    except smtplib.SMTPAuthenticationError:
        if server:
            server.close()
        raise AgentError("Gmail rejected the login. Use a 16-character App Password.")
    except (smtplib.SMTPException, OSError) as exc:
        if server:
            server.close()
        raise AgentError(f"SMTP connection failed: {type(exc).__name__}")


def send_email(weather, india_news=None, world_news=None):
    """Send the HTML report and return the receiver address.

    Raises AgentError (never containing secrets) when sending fails.
    """
    sender, receiver = require_env("SENDER_EMAIL", "RECEIVER_EMAIL")
    message = EmailMessage()
    message["Subject"] = f"Weather Report - {datetime.now(IST):%d %b %Y}"
    message["From"], message["To"] = sender, receiver
    message.set_content(
        f"{weather['current']['condition']}, {weather['current']['temperature_2m']} C.\n"
        f"News: {len(india_news or [])} India, {len(world_news or [])} international.\n"
        "Open this email in an HTML-capable client for the full report.")
    message.add_alternative(
        build_html(weather, india_news, world_news), subtype="html")
    try:
        server = smtp_connect()
        try:
            refused = server.send_message(message)
        finally:
            server.close()
        if refused:
            raise AgentError("Some recipients were refused by Gmail.")
    except (smtplib.SMTPException, OSError) as exc:
        raise AgentError(f"Email delivery failed: {type(exc).__name__}")
    log.info("Email sent to the configured recipient")
    return receiver


def send_email_with_retries(weather, india_news=None, world_news=None,
                            retries=EMAIL_RETRIES):
    """send_email() with `retries` extra attempts. Returns (receiver, error)."""
    attempts = retries + 1
    error = None
    for attempt in range(1, attempts + 1):
        try:
            return send_email(weather, india_news, world_news), None
        except Exception as exc:            # AgentError, SMTP or socket error
            error = redact_secrets(exc)
            log.error("Email attempt %d/%d failed: %s", attempt, attempts, error)
            if attempt < attempts:
                time.sleep(EMAIL_RETRY_WAIT_SECONDS)
    return None, error


# ---------------------------------------------------------------- RUN
def print_section(title):
    print(f"\n===== {title} =====")


def run_auto(send_mail=True):
    """Fetch weather + both news feeds together, print one report, then email it.

    Returns True when the weather was fetched and the email was sent (or
    skipped on request). Missing news or a failed email never hides results.
    """
    print("Weather Report")
    print(f"Location : {LATITUDE}, {LONGITUDE}")
    print(f"Time     : {datetime.now(IST):%d %b %Y %I:%M %p IST}")

    results = fetch_everything()            # all three fetched at the same time
    weather, weather_error = results["weather"]
    india, india_error = results["india_news"]
    world, world_error = results["world_news"]

    print_section("CURRENT WEATHER")
    if weather:
        print_weather(weather)
    else:
        print(f"Weather unavailable: {weather_error}")

    print_section(f"INDIA WEATHER NEWS ({len(india) if india else 0})")
    if india:
        print_news(india)
    else:
        print(f"India weather news unavailable: {india_error}")

    print_section(f"INTERNATIONAL WEATHER NEWS ({len(world) if world else 0})")
    if world:
        print_news(world)
    else:
        print(f"International weather news unavailable: {world_error}")

    # Console output is complete; the email is the very last step.
    email_ok = True
    if not send_mail:
        print("\nEmail skipped (--no-email).")
    elif not weather:
        email_ok = False
        print("\nEmail not sent: weather data was unavailable.")
    else:
        receiver, error = send_email_with_retries(weather, india, world)
        if receiver:
            print(f"\nEmail sent to {receiver}")
        else:
            email_ok = False
            print(f"\nEmail not sent: {error}")
    return bool(weather and email_ok)


def main():
    parser = argparse.ArgumentParser(description="Weather + news email report")
    parser.add_argument("--no-email", action="store_true",
                        help="fetch and print the report without sending the email")
    args = parser.parse_args()
    setup_logging()
    for stream in (sys.stdout, sys.stderr):     # never crash on odd news titles
        try:
            stream.reconfigure(errors="replace")
        except (AttributeError, ValueError, OSError):
            pass

    try:
        ok = run_auto(send_mail=not args.no_email)
    except Exception:
        log.exception("Unexpected error during the run")
        ok = False
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
