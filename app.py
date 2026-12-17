"""AI Weather Travel Assistant Agent (single-file console application).

Open-Meteo (weather) + Google News RSS (weather news) fetched at the same time,
then Groq LLM (advice) and an HTML email (Gmail SMTP).
The daily 15:55 Asia/Kolkata schedule runs in the background.

Usage:
    python app.py                    auto mode: weather + news + AI + email
    python app.py --no-email         auto mode without sending the email
    python app.py --menu             old interactive menu + daily scheduler
    python app.py --run-now          full workflow once (weather, news, AI, email)
    python app.py --schedule         scheduler only (no menu)
    python app.py --test-time 14:30  with --menu/--schedule: extra run at 14:30 IST
"""
import argparse
import html
import json
import logging
import math
import os
import re
import smtplib
import ssl
import sys
import threading
import time
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from email.utils import parsedate_to_datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path
from zoneinfo import ZoneInfo

import groq
import requests
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.date import DateTrigger
from dotenv import load_dotenv

# ---------------------------------------------------------------- CONFIGURATION
LATITUDE = 10.9940          # edit to your exact location
LONGITUDE = 76.9630

SCHEDULE_HOUR, SCHEDULE_MINUTE = 15, 55     # 03:55 PM
IST = ZoneInfo("Asia/Kolkata")

OPEN_METEO_URL = "https://api.open-meteo.com/v1/forecast"
SMTP_SERVER, SMTP_PORT = "smtp.gmail.com", 587

HEAVY_RAIN_MM_PER_HOUR = 7.6    # rule used by this app, not an official warning
STRONG_GUST_KMH = 40            # rule used by this app, not an official warning
HOURS_AHEAD = 12
WORKFLOW_ATTEMPTS = 3
RETRY_WAIT_SECONDS = 120

# Automatic (no-input) mode: every network fetch gets 10 s and 2 attempts.
FETCH_ATTEMPTS = 2
FETCH_TIMEOUT_SECONDS = 10
NEWS_ITEMS = 2                  # news items kept per group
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

# (key in AI JSON, question shown to the user)
QUESTIONS = [
    ("go_outside", "Is it suitable to go outside?"),
    ("umbrella", "Should I carry an umbrella?"),
    ("raincoat", "Should I carry a raincoat?"),
    ("bike", "Is bike travel recommended?"),
    ("car", "Is car travel preferable?"),
    ("heavy_rain", "Is heavy rain possible?"),
    ("strong_wind", "Are there strong winds?"),
    ("outdoor_activity", "Is outdoor activity suitable?"),
    ("best_time", "Best available time to travel"),
]

log = logging.getLogger("weather_agent")
status = {
    "started": datetime.now(IST), "weather": "Not fetched", "ai": "Not generated",
    "email": "Not sent", "model": None, "last_run": "None in this session",
}
cache = {"weather": None, "advice": None}
run_lock = threading.Lock()


class AgentError(Exception):
    """An expected, user-readable failure."""


def setup_logging():
    log.setLevel(logging.INFO)
    fmt = logging.Formatter("%(asctime)s | %(levelname)s | %(message)s")
    fmt.converter = lambda secs: datetime.fromtimestamp(secs, IST).timetuple()
    file_handler = RotatingFileHandler(LOG_DIR / "agent.log", maxBytes=500_000,
                                       backupCount=3, encoding="utf-8")
    console = logging.StreamHandler()
    for handler in (file_handler, console):
        handler.setFormatter(fmt)
        log.addHandler(handler)


def require_env(*names):
    values = [os.getenv(name, "").strip() for name in names]
    missing = [n for n, v in zip(names, values) if not v or v.startswith("your_")]
    if missing:
        raise AgentError(f"Missing values in .env: {', '.join(missing)}")
    return values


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
            data = structure_weather(response.json())
            status["weather"] = f"OK at {data['fetched_at']}"
            return data
        except (requests.RequestException, ValueError, KeyError,
                TypeError, IndexError) as exc:
            error = exc
            log.warning("Weather attempt %d failed: %s", attempt, exc)
            if attempt < attempts:
                time.sleep(3 * attempt)
    status["weather"] = "Failed"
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
        "fetched_epoch": time.time(),
        "current": current, "hours": hours, "days": days,
        "checks": rule_checks(current, hours),
    }


def rule_checks(current, hours):
    """Plain threshold checks computed from the data (not AI)."""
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


def fetch_news(url, exclude_india=False, attempts=FETCH_ATTEMPTS):
    """Download and parse one RSS feed. Raises AgentError after the last attempt."""
    error = "no response"
    for attempt in range(1, attempts + 1):
        try:
            response = requests.get(
                url, timeout=FETCH_TIMEOUT_SECONDS,
                headers={"User-Agent": "Mozilla/5.0 WeatherTravelAgent"})
            response.raise_for_status()
            items = parse_news(response.content, exclude_india)
            if len(items) < NEWS_ITEMS:
                raise ValueError(f"feed had only {len(items)} usable item(s)")
            return items
        except (requests.RequestException, ET.ParseError, ValueError,
                TypeError) as exc:
            error = f"{type(exc).__name__}: {exc}"
            log.warning("News attempt %d/%d failed (%s)", attempt, attempts,
                        type(exc).__name__)
            if attempt < attempts:
                time.sleep(2 * attempt)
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


# ---------------------------------------------------------------- GROQ
NON_CHAT = ("whisper", "tts", "guard", "safeguard", "orpheus", "playai", "embed")
PREFERRED_FAMILIES = ("llama", "gpt-oss", "qwen")   # ordering hint only


def candidate_models(client):
    """Models that this API key can currently see, chat-like ones only."""
    models = [m for m in client.models.list().data
              if getattr(m, "active", True)
              and not any(word in m.id.lower() for word in NON_CHAT)]

    def rank(model):
        name = model.id.lower()
        family = next((i for i, f in enumerate(PREFERRED_FAMILIES) if f in name),
                      len(PREFERRED_FAMILIES))
        return family, -(getattr(model, "context_window", 0) or 0), name

    return [m.id for m in sorted(models, key=rank)]


def chat(client, model, messages, max_tokens):
    response = client.chat.completions.create(
        model=model, messages=messages,
        max_completion_tokens=max_tokens, temperature=0.2)
    text = (response.choices[0].message.content or "").strip()
    if not text:
        raise ValueError("empty reply")
    return text


def parse_advice(text):
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.S)
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end < start:
        raise ValueError("reply was not JSON")
    advice = json.loads(text[start:end + 1])
    for key, _ in QUESTIONS:
        if not str(advice.get(key, "")).strip():
            raise ValueError(f"reply is missing '{key}'")
    for key in ("precautions", "warnings"):
        if not isinstance(advice.get(key), list):
            raise ValueError(f"'{key}' must be a list")
    if not str(advice.get("final_recommendation", "")).strip():
        raise ValueError("reply is missing 'final_recommendation'")
    return advice


def generate_advice(weather, news=None):
    """Test each available model and use the first one that works."""
    (api_key,) = require_env("GROQ_API_KEY")
    client = groq.Groq(api_key=api_key, timeout=60, max_retries=2)
    keys = [k for k, _ in QUESTIONS]
    system = (
        "You are a careful travel weather advisor. Use ONLY the supplied data. "
        "Never invent observations or official alerts. Never guarantee safety. "
        "The traveller is in India and times are IST. Suggest travel times only "
        "from the listed hours. You may mention the supplied latest weather news "
        "headlines as context, without inventing news. Reply with ONLY a JSON object. String keys: "
        f"{', '.join(keys)}, final_recommendation (each under 40 words). "
        "Keys precautions and warnings are lists of short strings; "
        "warnings may be an empty list.")
    facts = {k: weather[k] for k in ("fetched_at", "current", "hours", "days", "checks")}
    if news:
        facts["latest_weather_news"] = [
            {"title": n["title"], "source": n["source"],
             "published_ist": format_ist(n["published"])} for n in news[:4]]
    messages = [{"role": "system", "content": system},
                {"role": "user", "content": json.dumps(facts)}]
    try:
        models = candidate_models(client)
        if not models:
            raise AgentError("Your Groq key has no available chat models.")
        for model in models:
            try:
                chat(client, model, [{"role": "user", "content": "Reply with OK"}], 200)
                advice = parse_advice(chat(client, model, messages, 3000))
                advice["model"] = model
                status["model"] = model
                status["ai"] = f"OK ({model})"
                log.info("Groq recommendations generated with %s", model)
                return advice
            except (groq.AuthenticationError, groq.APIConnectionError):
                raise
            except (groq.APIError, ValueError) as exc:
                log.warning("Model %s unusable (%s), trying next",
                            model, type(exc).__name__)
        raise AgentError("No Groq model worked (rate limit or unsupported). "
                         "Wait a minute and try again.")
    except groq.AuthenticationError:
        status["ai"] = "Failed"
        raise AgentError("Groq rejected the API key. Check GROQ_API_KEY in .env.")
    except groq.APIError as exc:
        status["ai"] = "Failed"
        raise AgentError(f"Groq API error: {type(exc).__name__}")
    except AgentError:
        status["ai"] = "Failed"
        raise


def print_advice(advice):
    print(f"\n--- AI-generated suggestions (model: {advice['model']}) ---")
    for key, question in QUESTIONS:
        print(f"\n{question}\n  {advice[key]}")
    for title, key in (("Precautions", "precautions"), ("Safety warnings", "warnings")):
        print(f"\n{title}:")
        for item in advice[key] or ["None suggested by the AI."]:
            print(f"  - {item}")
    print(f"\nFinal recommendation:\n  {advice['final_recommendation']}")
    print("\nThese are suggestions, not safety guarantees. Check official IMD alerts.")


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
    """One news group for the email (heading + table), or '' when empty."""
    if not items:
        return ""
    rows = [(n["title"], n["source"], format_ist(n["published"]), n["link"])
            for n in items]
    return heading(title) + table(
        rows, ("Headline", "Source", "Published (IST)", "Link"))


def build_html(w, a, india_news=None, world_news=None):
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
    precautions = [(p,) for p in a["precautions"]] or [("None suggested.",)]
    warnings = [(x,) for x in a["warnings"]] or [("None suggested by the AI.",)]
    summary = (f"{c['condition']}, {c['temperature_2m']} °C "
               f"(feels like {c['apparent_temperature']} °C).")
    # Each group gets its own heading, with title, source, time and link.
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
        heading("AI travel recommendations (AI-generated)"),
        table([(q, a[k]) for k, q in QUESTIONS], ("Question", "Suggestion")),
        heading("Travel precautions"), table(precautions),
        heading("Weather safety warnings (AI-generated)"), table(warnings),
        heading("Final travel recommendation"),
        f'<p style="background:#fbf0f5;padding:12px;">{esc(a["final_recommendation"])}</p>',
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
Weather Travel Assistant Report</h1>
<p style="font-size:13px;">Coordinates: {w['latitude']}, {w['longitude']}<br>
Report generated: {generated}<br>Weather fetched: {esc(w['fetched_at'])}</p>
{body}
<p style="font-size:12px;color:#666666;">Weather data by Open-Meteo.com (model
forecast). Suggestions by Groq model {esc(a['model'])}. These are not safety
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


def send_email(weather, advice, india_news=None, world_news=None):
    """Send the HTML report and return the receiver address.

    Raises AgentError (never containing .env secrets) when sending fails.
    """
    sender, receiver = require_env("SENDER_EMAIL", "RECEIVER_EMAIL")
    message = EmailMessage()
    message["Subject"] = f"Weather Travel Report - {datetime.now(IST):%d %b %Y}"
    message["From"], message["To"] = sender, receiver
    message.set_content(
        f"{weather['current']['condition']}, {weather['current']['temperature_2m']} C.\n"
        f"AI suggestion: {advice['final_recommendation']}\n"
        "Open this email in an HTML-capable client for the full report.")
    message.add_alternative(
        build_html(weather, advice, india_news, world_news), subtype="html")
    try:
        server = smtp_connect()
        try:
            refused = server.send_message(message)
        finally:
            server.close()
        if refused:
            raise AgentError("Some recipients were refused by Gmail.")
    except (smtplib.SMTPException, OSError) as exc:
        status["email"] = "Failed"
        raise AgentError(f"Email delivery failed: {type(exc).__name__}")
    except AgentError:
        status["email"] = "Failed"
        raise
    status["email"] = f"Sent at {datetime.now(IST):%d %b %I:%M %p}"
    log.info("Email sent to the configured recipient")
    return receiver


def redact_secrets(text):
    """Remove any .env secret value before an error is printed or logged."""
    text = str(text)
    for name in ("GROQ_API_KEY", "SENDER_APP_PASSWORD"):
        value = os.getenv(name, "").strip()
        if value:
            for variant in {value, value.replace(" ", "")}:
                text = text.replace(variant, "***")
    return text


def fallback_advice(reason):
    """Placeholder advice so the email can still go out when Groq failed."""
    text = f"AI advice unavailable: {reason}"
    advice = {key: text for key, _ in QUESTIONS}
    advice.update(precautions=[], warnings=[], final_recommendation=text,
                  model="unavailable")
    return advice


def send_email_with_retries(weather, advice, india_news=None, world_news=None,
                            retries=EMAIL_RETRIES):
    """send_email() with `retries` extra attempts. Returns (receiver, error)."""
    attempts = retries + 1
    error = None
    for attempt in range(1, attempts + 1):
        try:
            return send_email(weather, advice, india_news, world_news), None
        except Exception as exc:            # AgentError, SMTP or socket error
            error = redact_secrets(exc)
            log.error("Email attempt %d/%d failed: %s", attempt, attempts, error)
            if attempt < attempts:
                time.sleep(EMAIL_RETRY_WAIT_SECONDS)
    return None, error


# ---------------------------------------------------------------- WORKFLOW
def run_workflow(marker=None, attempts=1):
    """Fetch -> analyse -> email. `marker` blocks duplicate scheduled sends."""
    if not run_lock.acquire(blocking=False):
        log.warning("A workflow is already running; skipped.")
        return False
    claimed = False
    try:
        if marker:
            try:
                with open(LOG_DIR / marker, "x", encoding="utf-8") as handle:
                    handle.write(datetime.now(IST).isoformat())
                claimed = True
            except FileExistsError:
                log.info("Already handled (%s); not sending again.", marker)
                return False
        for attempt in range(1, attempts + 1):
            try:
                results = fetch_everything()
                weather, weather_error = results["weather"]
                if not weather:
                    raise AgentError(weather_error or "Weather unavailable")
                news = [item for key in ("india_news", "world_news")
                        for item in (results[key][0] or [])]
                india_news = results["india_news"][0] or []
                world_news = results["world_news"][0] or []
                advice = generate_advice(weather, news)
                cache.update(weather=weather, advice=advice)
                send_email(weather, advice, india_news, world_news)
                claimed = False          # keep the marker: email was sent
                status["last_run"] = f"SUCCESS {datetime.now(IST):%d %b %Y %I:%M %p}"
                log.info("Workflow SUCCESS")
                return True
            except AgentError as exc:
                log.error("Workflow attempt %d/%d failed: %s", attempt, attempts, exc)
            except Exception:
                log.exception("Unexpected workflow error")
            if attempt < attempts:
                time.sleep(RETRY_WAIT_SECONDS)
        status["last_run"] = f"FAILED {datetime.now(IST):%d %b %Y %I:%M %p}"
        log.error("Workflow FAILED. No email was sent.")
        return False
    finally:
        if claimed:                      # failed: allow this slot to be retried
            (LOG_DIR / marker).unlink(missing_ok=True)
        run_lock.release()


def scheduled_job():
    log.info("Scheduled execution started")
    run_workflow(f"sent_{datetime.now(IST):%Y-%m-%d}.marker", WORKFLOW_ATTEMPTS)


def test_job():
    log.info("Test execution started")
    run_workflow(f"test_{datetime.now(IST):%Y-%m-%d_%H%M}.marker")


def start_scheduler(test_time=None):
    scheduler = BackgroundScheduler(timezone=IST)
    scheduler.add_job(
        scheduled_job,
        CronTrigger(hour=SCHEDULE_HOUR, minute=SCHEDULE_MINUTE, second=0, timezone=IST),
        id="daily_report", max_instances=1, coalesce=True, misfire_grace_time=600)
    if test_time:
        hour, minute = map(int, test_time.split(":"))
        when = datetime.now(IST).replace(hour=hour, minute=minute,
                                         second=0, microsecond=0)
        if when <= datetime.now(IST):
            when += timedelta(days=1)
        scheduler.add_job(test_job, DateTrigger(run_date=when, timezone=IST),
                          id="test_report", misfire_grace_time=600)
        log.info("Test run set for %s IST", when.strftime("%d %b %H:%M"))
    scheduler.start()
    return scheduler


def next_run(scheduler):
    job = scheduler.get_job("daily_report")
    return job.next_run_time.strftime("%d %b %Y %I:%M:%S %p IST")


# ---------------------------------------------------------------- CONSOLE
def recent_weather():
    """Reuse data for 15 minutes, otherwise fetch again."""
    weather = cache["weather"]
    if not weather or time.time() - weather["fetched_epoch"] > 900:
        cache.update(weather=fetch_weather(), advice=None)
    return cache["weather"]


def recent_advice():
    weather = recent_weather()
    if not cache["advice"]:
        cache["advice"] = generate_advice(weather)
    return weather, cache["advice"]


def show_status(scheduler):
    print(f"\nRunning since : {status['started']:%d %b %Y %I:%M %p IST}")
    print(f"Scheduler     : {'Running' if scheduler.running else 'Stopped'}")
    print(f"Next run      : {next_run(scheduler)}")
    for key in ("weather", "ai", "email", "last_run"):
        print(f"{key.replace('_', ' ').title():<14}: {status[key]}")
    for name in ("GROQ_API_KEY", "SENDER_EMAIL", "SENDER_APP_PASSWORD", "RECEIVER_EMAIL"):
        print(f"{name:<20}: {'set' if os.getenv(name) else 'MISSING'}")


def print_section(title):
    print(f"\n===== {title} =====")


def run_auto(send_mail=True):
    """Zero-input mode: weather + both news feeds are fetched together and
    printed as one report, then the report email is sent (unless --no-email).
    Returns True when every section came back and the email was sent."""
    print("AI Weather Travel Assistant")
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

    news = (india or []) + (world or [])
    advice, advice_error = None, None
    if weather and not os.getenv("GROQ_API_KEY", "").strip():
        advice_error = "GROQ_API_KEY is not set in .env."
    elif weather:
        try:
            advice = generate_advice(weather, news)
            cache.update(weather=weather, advice=advice)
        except AgentError as exc:
            advice_error = redact_secrets(exc)
            log.error("AI advice unavailable: %s", advice_error)
    if advice:
        print_section("AI TRAVEL ADVICE")
        print_advice(advice)
    elif advice_error:
        print(f"\nAI advice unavailable: {advice_error}")

    # Console output is complete; the email is the very last step.
    email_ok = True
    if not send_mail:
        print("\nEmail skipped (--no-email).")
    elif not weather:
        email_ok = False
        print("\nEmail not sent: weather data was unavailable.")
    else:
        if advice is None:                 # still email weather + news
            advice = fallback_advice(advice_error or "advice was not generated")
        receiver, error = send_email_with_retries(weather, advice, india, world)
        if receiver:
            print(f"\nEmail sent to {receiver}")
        else:
            email_ok = False
            print(f"\nEmail not sent: {error}")
    return bool(weather and india and world and email_ok)


def menu(scheduler):
    while True:
        print("\n" + "=" * 50)
        print("       AI WEATHER TRAVEL ASSISTANT")
        print("=" * 50)
        print(f"Location: {LATITUDE}, {LONGITUDE}")
        print(f"Schedule: Daily at {SCHEDULE_HOUR % 12 or 12:02d}:{SCHEDULE_MINUTE:02d} "
              f"{'PM' if SCHEDULE_HOUR >= 12 else 'AM'} IST\n")
        print("1. Fetch Current Weather\n2. Generate AI Travel Recommendations\n"
              "3. Send Weather Report Email\n4. Run Complete Weather Workflow\n"
              "5. View Next Scheduled Execution\n6. View Application Status\n7. Exit")
        try:
            choice = input("\nEnter your choice: ").strip()
        except (KeyboardInterrupt, EOFError):
            print("\nStopped by user.")
            return
        try:
            if choice == "1":
                cache.update(weather=fetch_weather(), advice=None)
                print_weather(cache["weather"])
            elif choice == "2":
                print_advice(recent_advice()[1])
            elif choice == "3":
                send_email(*recent_advice())
                print("SUCCESS: Report emailed.")
            elif choice == "4":
                ok = run_workflow()
                print("SUCCESS: Workflow completed." if ok
                      else "ERROR: Workflow did not complete. See messages above.")
            elif choice == "5":
                print(f"\nNext scheduled execution: {next_run(scheduler)}")
            elif choice == "6":
                show_status(scheduler)
            elif choice == "7":
                print("Exiting. Scheduled emails stop while the app is closed.")
                return
            else:
                print("Please enter a number from 1 to 7.")
        except AgentError as exc:
            log.error("%s", exc)
        except Exception:
            log.exception("Unexpected error")


def valid_time(text):
    try:
        datetime.strptime(text, "%H:%M")
        return text
    except ValueError:
        raise argparse.ArgumentTypeError("use 24-hour HH:MM, for example 14:30")


def main():
    parser = argparse.ArgumentParser(description="AI Weather Travel Assistant")
    parser.add_argument("--no-email", action="store_true",
                        help="auto mode: do not send the email report")
    parser.add_argument("--email", action="store_true",
                        help=argparse.SUPPRESS)   # old flag; email is default now
    parser.add_argument("--menu", action="store_true",
                        help="old interactive menu + daily scheduler")
    parser.add_argument("--run-now", action="store_true",
                        help="full workflow once (with email) and exit")
    parser.add_argument("--schedule", action="store_true", help="scheduler only")
    parser.add_argument("--test-time", type=valid_time, metavar="HH:MM",
                        help="with --menu/--schedule: extra run today at HH:MM IST")
    args = parser.parse_args()
    setup_logging()
    for stream in (sys.stdout, sys.stderr):     # never crash on odd news titles
        try:
            stream.reconfigure(errors="replace")
        except (AttributeError, ValueError, OSError):
            pass

    if args.run_now:
        sys.exit(0 if run_workflow() else 1)

    if not (args.menu or args.schedule or args.test_time):
        # Default: no menu, no input() - fetch and print everything at once.
        try:
            ok = run_auto(send_mail=not args.no_email)
        except Exception:
            log.exception("Unexpected error during the automatic run")
            ok = False
        sys.exit(0 if ok else 1)

    try:
        scheduler = start_scheduler(args.test_time)
    except Exception:
        log.exception("Scheduler could not start")
        sys.exit(1)
    log.info("Next scheduled execution: %s", next_run(scheduler))
    try:
        if args.schedule and not args.menu:
            print(f"Scheduler running. Daily report at "
                  f"{SCHEDULE_HOUR:02d}:{SCHEDULE_MINUTE:02d} IST. Press Ctrl+C to stop.")
            while True:
                time.sleep(30)
        else:
            menu(scheduler)
    except (KeyboardInterrupt, EOFError):
        print("\nStopped by user.")
    finally:
        scheduler.shutdown(wait=False)


if __name__ == "__main__":
    main()
