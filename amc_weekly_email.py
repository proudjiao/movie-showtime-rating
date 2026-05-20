import argparse
import json
import math
import os
import re
import smtplib
import sys
import urllib.parse
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from email.message import EmailMessage
from html import escape
from pathlib import Path
from typing import Any, Optional

import requests
from bs4 import BeautifulSoup


EARTH_RADIUS_MI = 3958.7613
ZIPPOPOTAM_URL = "https://api.zippopotam.us/us/{zip}"
OVERPASS_URLS = [
    "https://overpass-api.de/api/interpreter",
    "https://overpass.kumi.systems/api/interpreter",
    "https://overpass.openstreetmap.ru/api/interpreter",
]
AMC_BASE_URL = "https://www.amctheatres.com"
OMDB_URL = "https://www.omdbapi.com/"
DEFAULT_SEED_THEATRE_SLUG = "amc-the-grove-14"
DEFAULT_OUTPUT = "data/amc_weekly_showtimes.json"
DEFAULT_HTML_PREVIEW = "data/amc_weekly_email.html"
PLACEHOLDER_POSTER = "https://via.placeholder.com/180x270?text=No+Poster"
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120 Safari/537.36"
)
TIME_RE = re.compile(r"\b(?:1[0-2]|0?[1-9]):[0-5][0-9]\s*(?:am|pm)\b", re.IGNORECASE)
KNOWN_AMC_CINEMAS_BY_ZIP = {
    "90048": [
        {
            "name": "AMC The Grove 14",
            "distance_mi": 0.79,
            "address": "189 The Grove Dr Los Angeles CA 90036",
            "slug": "amc-the-grove-14",
        },
        {
            "name": "AMC Century City 15",
            "distance_mi": 2.89,
            "address": "10250 Santa Monica Blvd Los Angeles CA 90067",
            "slug": "amc-century-city-15",
        },
        {
            "name": "Universal Cinema AMC at CityWalk Hollywood",
            "distance_mi": 4.51,
            "address": "100 Universal City Plaza Universal City CA 91608",
            "slug": "universal-cinema-amc-at-citywalk-hollywood",
        },
    ]
}


@dataclass
class Cinema:
    name: str
    lat: float
    lon: float
    distance_mi: float
    address: str = ""
    slug: str = ""


@dataclass
class ShowtimeBlock:
    movie: str
    theatre: str
    theatre_slug: str
    distance_mi: Optional[float]
    date: str
    format: str
    times: list[str] = field(default_factory=list)
    attributes: list[str] = field(default_factory=list)


def parse_date(value: str) -> date:
    if value.lower() in {"today", "now"}:
        return date.today()
    if value.lower() == "tomorrow":
        return date.today() + timedelta(days=1)
    return datetime.strptime(value, "%Y-%m-%d").date()


def date_window(start_date: date, days: int) -> list[date]:
    if days < 1:
        raise ValueError("--days must be at least 1")
    return [start_date + timedelta(days=offset) for offset in range(days)]


def haversine_mi(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * EARTH_RADIUS_MI * math.asin(math.sqrt(a))


def geocode_zip(zipcode: str) -> tuple[float, float, str]:
    response = requests.get(
        ZIPPOPOTAM_URL.format(zip=zipcode),
        headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
        timeout=30,
    )
    response.raise_for_status()
    payload = response.json()
    place = payload["places"][0]
    label = f"{place['place name']}, {place['state abbreviation']} {payload['post code']}"
    return float(place["latitude"]), float(place["longitude"]), label


def known_amc_cinemas(zipcode: str, radius_mi: float) -> list[Cinema]:
    return [
        Cinema(
            name=item["name"],
            lat=0,
            lon=0,
            distance_mi=item["distance_mi"],
            address=item["address"],
            slug=item["slug"],
        )
        for item in KNOWN_AMC_CINEMAS_BY_ZIP.get(zipcode, [])
        if item["distance_mi"] <= radius_mi
    ]


def find_nearby_amc_cinemas(lat: float, lon: float, radius_mi: float) -> list[Cinema]:
    radius_m = int(radius_mi * 1609.34)
    query = (
        "[out:json][timeout:25];"
        "("
        f'node["amenity"="cinema"](around:{radius_m},{lat},{lon});'
        f'way["amenity"="cinema"](around:{radius_m},{lat},{lon});'
        f'relation["amenity"="cinema"](around:{radius_m},{lat},{lon});'
        ");"
        "out center tags;"
    )
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "application/json",
        "Content-Type": "application/x-www-form-urlencoded",
    }
    payload = None
    last_error: Optional[Exception] = None
    for url in OVERPASS_URLS:
        try:
            response = requests.post(url, data={"data": query}, headers=headers, timeout=30)
            if response.status_code in (406, 429, 502, 503, 504):
                last_error = requests.HTTPError(f"{response.status_code} from {url}")
                continue
            response.raise_for_status()
            payload = response.json()
            break
        except (requests.RequestException, ValueError) as exc:
            last_error = exc
    if payload is None:
        raise RuntimeError(f"All Overpass mirrors failed. Last error: {last_error}")

    cinemas: list[Cinema] = []
    seen: set[str] = set()
    for element in payload.get("elements", []):
        tags = element.get("tags") or {}
        name = (tags.get("name") or tags.get("brand") or "").strip()
        if not name or "amc" not in name.casefold() or name.casefold() in seen:
            continue
        clat = (element.get("center") or element).get("lat")
        clon = (element.get("center") or element).get("lon")
        if clat is None or clon is None:
            continue
        seen.add(name.casefold())
        address = " ".join(
            part
            for part in (
                tags.get("addr:housenumber"),
                tags.get("addr:street"),
                tags.get("addr:city"),
                tags.get("addr:state"),
                tags.get("addr:postcode"),
            )
            if part
        )
        cinemas.append(
            Cinema(
                name=name,
                lat=float(clat),
                lon=float(clon),
                distance_mi=round(haversine_mi(lat, lon, float(clat), float(clon)), 2),
                address=address,
            )
        )
    return sorted(cinemas, key=lambda cinema: cinema.distance_mi)


def normalize_tokens(value: str) -> set[str]:
    value = re.sub(r"[^a-z0-9]+", " ", value.casefold())
    stop = {"amc", "the", "a", "an", "at", "of", "theatre", "theater", "cinema", "movies"}
    return {token for token in value.split() if token and token not in stop}


def fetch_amc_page(session: requests.Session, url: str) -> str:
    response = session.get(url, headers={"User-Agent": USER_AGENT}, timeout=30)
    queue_redirect = re.search(r"decodeURIComponent\('([^']+)'\)", response.text)
    if "queue.amctheatres.com" in response.url and queue_redirect:
        next_url = urllib.parse.urljoin(response.url, urllib.parse.unquote(queue_redirect.group(1)))
        response = session.get(next_url, headers={"User-Agent": USER_AGENT}, timeout=30, allow_redirects=True)
    response.raise_for_status()
    return response.text


def showtimes_url(theatre_slug: str, target_date: date) -> str:
    return f"{AMC_BASE_URL}/movie-theatres/los-angeles/{theatre_slug}/showtimes?date={target_date.isoformat()}"


def parse_theatre_options(html: str) -> dict[str, str]:
    soup = BeautifulSoup(html, "lxml")
    options: dict[str, str] = {}
    for select in soup.find_all("select"):
        label = select.find_parent("label")
        if label and "theatre" not in (label.get("aria-label") or "").casefold():
            continue
        for option in select.find_all("option"):
            slug = option.get("value")
            name = option.get_text(" ", strip=True)
            if slug and name:
                options[name] = slug
    return options


def attach_amc_slugs(cinemas: list[Cinema], theatre_options: dict[str, str]) -> list[Cinema]:
    for cinema in cinemas:
        cinema_tokens = normalize_tokens(cinema.name)
        best_score = 0
        best_slug = ""
        for option_name, slug in theatre_options.items():
            score = len(cinema_tokens & normalize_tokens(option_name))
            if score > best_score:
                best_score = score
                best_slug = slug
        if best_score >= 2:
            cinema.slug = best_slug
    return [cinema for cinema in cinemas if cinema.slug]


def resolve_cinemas_by_slug(
    session: requests.Session,
    zipcode: str,
    radius_mi: float,
    seed_theatre_slug: str,
    seed_date: date,
) -> tuple[dict[str, Cinema], dict[str, object]]:
    lat, lon, label = geocode_zip(zipcode)
    print(f"[info] ZIP {zipcode} resolved to {label} ({lat}, {lon})", file=sys.stderr)
    try:
        cinemas = find_nearby_amc_cinemas(lat, lon, radius_mi)
    except RuntimeError as exc:
        print(f"[warn] Nearby cinema lookup failed; trying known fallback: {exc}", file=sys.stderr)
        cinemas = known_amc_cinemas(zipcode, radius_mi)
    if not cinemas:
        raise RuntimeError(f"No AMC cinemas found within {radius_mi} miles of {zipcode}.")
    if not all(cinema.slug for cinema in cinemas):
        theatre_options = parse_theatre_options(fetch_amc_page(session, showtimes_url(seed_theatre_slug, seed_date)))
        cinemas = attach_amc_slugs(cinemas, theatre_options)
    if not cinemas:
        raise RuntimeError("Found AMC cinemas nearby, but could not match them to AMC theatre slugs.")
    context = {
        "zip": zipcode,
        "radius_mi": radius_mi,
        "latitude": lat,
        "longitude": lon,
        "label": label,
        "theatres": [asdict(cinema) for cinema in cinemas],
    }
    return {cinema.slug: cinema for cinema in cinemas}, context


def unique_times(raw_text: str) -> list[str]:
    seen: set[str] = set()
    times: list[str] = []
    for match in TIME_RE.finditer(raw_text):
        value = re.sub(r"\s+", " ", match.group(0).lower()).strip()
        if value not in seen:
            seen.add(value)
            times.append(value)
    return times


def parse_showtimes(html: str, theatre_slug: str, target_date: date, distance_mi: Optional[float]) -> list[ShowtimeBlock]:
    soup = BeautifulSoup(html, "lxml")
    blocks: list[ShowtimeBlock] = []
    for movie_section in soup.select('section[aria-label^="Showtimes for "]'):
        movie_heading = movie_section.find("h1")
        movie = movie_heading.get_text(" ", strip=True) if movie_heading else ""
        if not movie or movie.casefold() == "showtimes":
            continue
        for theatre_block in movie_section.select('div[aria-label^="Showtimes at "]'):
            theatre = theatre_block.get("aria-label", "").removeprefix("Showtimes at ").strip()
            for format_item in theatre_block.select('li[aria-label$=" Showtimes"]'):
                format_heading = format_item.find("h3")
                show_format = format_heading.get_text(" ", strip=True) if format_heading else ""
                if not show_format:
                    show_format = format_item.get("aria-label", "").removesuffix(" Showtimes").strip()
                times = unique_times(format_item.get_text(" ", strip=True))
                if not times:
                    continue
                attributes = [
                    item.get_text(" ", strip=True)
                    for item in format_item.find_all("li", recursive=False)
                    if not unique_times(item.get_text(" ", strip=True))
                ]
                blocks.append(ShowtimeBlock(movie, theatre, theatre_slug, distance_mi, target_date.isoformat(), show_format, times, attributes))
    return blocks


def collect_showtime_blocks(zipcode: str, radius_mi: float, start_date: date, days: int) -> tuple[list[ShowtimeBlock], dict[str, object]]:
    session = requests.Session()
    cinemas_by_slug, location_context = resolve_cinemas_by_slug(
        session, zipcode, radius_mi, DEFAULT_SEED_THEATRE_SLUG, start_date
    )
    blocks: list[ShowtimeBlock] = []
    for target_date in date_window(start_date, days):
        for slug, cinema in cinemas_by_slug.items():
            blocks.extend(parse_showtimes(fetch_amc_page(session, showtimes_url(slug, target_date)), slug, target_date, cinema.distance_mi))
    return blocks, {
        "location": location_context,
        "date_window": {
            "start": start_date.isoformat(),
            "end": (start_date + timedelta(days=days - 1)).isoformat(),
            "days": days,
        },
    }


def normalize_title(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", value.casefold()).strip()


def movie_lookup_candidates(title: str) -> list[str]:
    candidates = [title]
    for candidate in (re.sub(r"\s*\([^)]*\)\s*", " ", title).strip(), title.split(":", 1)[0].strip()):
        if candidate and candidate not in candidates:
            candidates.append(candidate)
    return candidates


def fetch_movie_meta(title: str, api_key: Optional[str], cache: dict[str, dict[str, Any]]) -> dict[str, Any]:
    key = normalize_title(title)
    if key in cache:
        return cache[key]
    default = {
        "title": title,
        "year": "N/A",
        "rated": "N/A",
        "runtime": "N/A",
        "genre": "N/A",
        "plot": "",
        "poster": "",
        "imdb_rating": "N/A",
        "rotten_tomatoes": "N/A",
        "metacritic": "N/A",
    }
    if not api_key:
        cache[key] = default
        return default
    payload: dict[str, Any] = {}
    for candidate in movie_lookup_candidates(title):
        try:
            response = requests.get(OMDB_URL, params={"apikey": api_key, "t": candidate}, timeout=20)
            response.raise_for_status()
            payload = response.json()
        except (requests.RequestException, ValueError):
            payload = {}
        if payload.get("Response") == "True":
            break
    if payload.get("Response") != "True":
        cache[key] = default
        return default
    ratings = {entry.get("Source"): entry.get("Value") for entry in payload.get("Ratings", [])}
    meta = {
        "title": payload.get("Title") or title,
        "year": payload.get("Year") or "N/A",
        "rated": payload.get("Rated") or "N/A",
        "runtime": payload.get("Runtime") or "N/A",
        "genre": payload.get("Genre") or "N/A",
        "plot": payload.get("Plot") if payload.get("Plot") != "N/A" else "",
        "poster": payload.get("Poster") if payload.get("Poster") != "N/A" else "",
        "imdb_rating": payload.get("imdbRating") or "N/A",
        "rotten_tomatoes": ratings.get("Rotten Tomatoes", "N/A"),
        "metacritic": payload.get("Metascore") or ratings.get("Metacritic", "N/A"),
    }
    cache[key] = meta
    return meta


def parse_showtime_minutes(value: str) -> int:
    match = re.search(r"\b(1[0-2]|0?[1-9]):([0-5][0-9])\s*(am|pm)\b", value, re.IGNORECASE)
    if not match:
        return -1
    hour = int(match.group(1))
    minute = int(match.group(2))
    meridiem = match.group(3).lower()
    if meridiem == "am" and hour == 12:
        hour = 0
    elif meridiem == "pm" and hour != 12:
        hour += 12
    return hour * 60 + minute


def rating_summary(meta: dict[str, Any]) -> str:
    bits = []
    if meta.get("imdb_rating") and meta["imdb_rating"] != "N/A":
        bits.append(f"IMDb {meta['imdb_rating']}")
    if meta.get("rotten_tomatoes") and meta["rotten_tomatoes"] != "N/A":
        bits.append(f"RT {meta['rotten_tomatoes']}")
    if meta.get("metacritic") and meta["metacritic"] != "N/A":
        bits.append(f"Metacritic {meta['metacritic']}")
    return " | ".join(bits) if bits else "Ratings N/A"


def poster_url(meta: dict[str, Any]) -> str:
    return meta.get("poster") or PLACEHOLDER_POSTER


def format_distance(value: Optional[float]) -> str:
    return f"{value:.2f} mi" if value is not None else "distance N/A"


def expand_screenings(blocks: list[ShowtimeBlock], metadata: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    screenings = []
    for block in blocks:
        for showtime in block.times:
            screenings.append(
                {
                    "movie": block.movie,
                    "theatre": block.theatre,
                    "theatre_slug": block.theatre_slug,
                    "distance_mi": block.distance_mi,
                    "date": block.date,
                    "format": block.format,
                    "time": showtime,
                    "time_minutes": parse_showtime_minutes(showtime),
                    "attributes": block.attributes,
                    "metadata": metadata[normalize_title(block.movie)],
                }
            )
    return sorted(screenings, key=lambda item: (item["date"], item["time_minutes"], item["distance_mi"] or 999, item["movie"]))


def build_movie_cards(screenings: list[dict[str, Any]]) -> list[dict[str, Any]]:
    by_movie: dict[str, dict[str, Any]] = {}
    for screening in screenings:
        card = by_movie.setdefault(normalize_title(screening["movie"]), {"movie": screening["movie"], "metadata": screening["metadata"], "screenings": []})
        card["screenings"].append(
            {
                "date": screening["date"],
                "time": screening["time"],
                "theatre": screening["theatre"],
                "distance_mi": screening["distance_mi"],
                "format": screening["format"],
            }
        )
    return sorted(by_movie.values(), key=lambda item: item["movie"].casefold())


def build_report(zipcode: str, radius_mi: float, start_date: date, days: int, omdb_api_key: Optional[str]) -> dict[str, Any]:
    blocks, context = collect_showtime_blocks(zipcode, radius_mi, start_date, days)
    cache: dict[str, dict[str, Any]] = {}
    metadata = {
        normalize_title(title): fetch_movie_meta(title, omdb_api_key, cache)
        for title in sorted({block.movie for block in blocks})
    }
    screenings = expand_screenings(blocks, metadata)
    cutoff = time.fromisoformat("18:00")
    cutoff_minutes = cutoff.hour * 60 + cutoff.minute
    featured = [
        screening
        for screening in screenings
        if datetime.fromisoformat(screening["date"]).weekday() == 2
        and "open caption" in screening["format"].casefold()
        and screening["time_minutes"] >= cutoff_minutes
    ]
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "location": context["location"],
        "date_window": context["date_window"],
        "featured_filter": {"weekday": "wednesday", "after": "18:00", "open_caption_only": True},
        "featured_wednesday_open_caption_after_6pm": featured,
        "movies": build_movie_cards(screenings),
        "raw_showtime_blocks": [asdict(block) for block in blocks],
    }


def build_text_email(report: dict[str, Any]) -> str:
    window = report["date_window"]
    lines = [
        f"AMC weekly movies near {report['location']['zip']}",
        f"Window: {window['start']} to {window['end']}",
        "",
        "Featured Wednesday open-caption showtimes after 6pm:",
    ]
    featured = report["featured_wednesday_open_caption_after_6pm"]
    if not featured:
        lines.append("- None found this week.")
    for item in featured:
        meta = item["metadata"]
        lines.append(
            f"- {item['movie']} | {item['date']} {item['time']} | "
            f"{item['theatre']} ({format_distance(item['distance_mi'])}) | "
            f"{rating_summary(meta)} | Poster: {poster_url(meta)}"
        )
    lines.extend(["", "All movies this week:"])
    for movie in report["movies"]:
        lines.append(f"- {movie['movie']} ({rating_summary(movie['metadata'])})")
        for screening in movie["screenings"][:8]:
            lines.append(
                f"  {screening['date']} {screening['time']} | "
                f"{screening['theatre']} ({format_distance(screening['distance_mi'])}) | "
                f"{screening['format']}"
            )
        if len(movie["screenings"]) > 8:
            lines.append(f"  ... {len(movie['screenings']) - 8} more showtimes")
    return "\n".join(lines)


def featured_card(item: dict[str, Any]) -> str:
    meta = item["metadata"]
    return f"""
      <tr><td style="padding:14px 0;border-bottom:1px solid #e5e7eb;">
        <table role="presentation" width="100%" cellspacing="0" cellpadding="0"><tr>
          <td width="88" valign="top" style="padding-right:14px;">
            <img src="{escape(poster_url(meta))}" alt="{escape(item['movie'])} poster" width="80" style="display:block;width:80px;border-radius:12px;border:1px solid #e5e7eb;">
          </td>
          <td valign="top">
            <div style="font-size:18px;font-weight:900;color:#111827;">{escape(item['movie'])}</div>
            <div style="font-size:13px;color:#6b7280;margin-top:3px;">{escape(rating_summary(meta))}</div>
            <div style="font-size:14px;color:#111827;margin-top:8px;"><strong>{escape(item['date'])} at {escape(item['time'])}</strong></div>
            <div style="font-size:14px;color:#374151;margin-top:3px;">{escape(item['theatre'])} · {escape(format_distance(item['distance_mi']))}</div>
            <div style="display:inline-block;margin-top:8px;border:1px solid #bfdbfe;background:#eff6ff;color:#1d4ed8;border-radius:999px;padding:5px 9px;font-size:12px;font-weight:800;">Open Caption</div>
          </td>
        </tr></table>
      </td></tr>
    """


def movie_card(movie: dict[str, Any]) -> str:
    meta = movie["metadata"]
    rows = []
    for screening in movie["screenings"][:6]:
        rows.append(
            f"""<div style="font-size:13px;line-height:1.45;color:#374151;margin-top:5px;"><strong>{escape(screening['date'])} {escape(screening['time'])}</strong> · {escape(screening['theatre'])} · {escape(format_distance(screening['distance_mi']))} · {escape(screening['format'])}</div>"""
        )
    if len(movie["screenings"]) > 6:
        rows.append(f"""<div style="font-size:12px;color:#6b7280;margin-top:6px;">{len(movie["screenings"]) - 6} more showtimes this week</div>""")
    return f"""
      <tr><td style="padding:14px 0;border-bottom:1px solid #e5e7eb;">
        <table role="presentation" width="100%" cellspacing="0" cellpadding="0"><tr>
          <td width="76" valign="top" style="padding-right:12px;">
            <img src="{escape(poster_url(meta))}" alt="{escape(movie['movie'])} poster" width="68" style="display:block;width:68px;border-radius:10px;border:1px solid #e5e7eb;">
          </td>
          <td valign="top">
            <div style="font-size:16px;font-weight:900;color:#111827;">{escape(movie['movie'])}</div>
            <div style="font-size:12px;color:#6b7280;margin-top:3px;">{escape(rating_summary(meta))}</div>
            <div style="font-size:12px;color:#6b7280;margin-top:3px;">{escape(meta.get('runtime', 'N/A'))} · {escape(meta.get('genre', 'N/A'))}</div>
            {''.join(rows)}
          </td>
        </tr></table>
      </td></tr>
    """


def build_email_html(report: dict[str, Any]) -> str:
    location = report["location"]
    window = report["date_window"]
    featured = report["featured_wednesday_open_caption_after_6pm"]
    featured_html = (
        "".join(featured_card(item) for item in featured)
        if featured
        else '<tr><td style="padding:16px;color:#6b7280;">No Wednesday open-caption showtimes after 6pm were found this week.</td></tr>'
    )
    movies_html = "".join(movie_card(movie) for movie in report["movies"])
    preheader = f"{len(featured)} featured Wednesday open-caption screenings and {len(report['movies'])} movies near {location['zip']}."
    return f"""<!doctype html>
<html><body style="margin:0;padding:0;background:#f3f4f6;font-family:Arial,Helvetica,sans-serif;color:#111827;">
  <div style="display:none;max-height:0;overflow:hidden;opacity:0;color:transparent;">{escape(preheader)}</div>
  <table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="background:#f3f4f6;padding:24px 0;"><tr><td align="center" style="padding:0 12px;">
    <table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="max-width:720px;background:#ffffff;border-radius:24px;overflow:hidden;border:1px solid #e5e7eb;">
      <tr><td style="padding:28px;background:#111827;color:#ffffff;">
        <div style="font-size:13px;text-transform:uppercase;letter-spacing:0.08em;color:#93c5fd;font-weight:900;">AMC Weekly Movie Guide</div>
        <div style="font-size:34px;line-height:1.08;font-weight:900;margin-top:8px;">Open-caption picks near {escape(str(location['zip']))}</div>
        <div style="font-size:15px;line-height:1.5;color:#d1d5db;margin-top:12px;">Window: {escape(window['start'])} to {escape(window['end'])} · Radius: {escape(str(location['radius_mi']))} miles</div>
      </td></tr>
      <tr><td style="padding:24px;">
        <div style="font-size:22px;font-weight:900;color:#111827;">Featured: Wednesday open caption after 6pm</div>
        <table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="margin-top:8px;">{featured_html}</table>
      </td></tr>
      <tr><td style="padding:4px 24px 24px;">
        <div style="font-size:22px;font-weight:900;color:#111827;">All movies this week</div>
        <table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="margin-top:8px;">{movies_html}</table>
      </td></tr>
      <tr><td style="padding:18px 24px;background:#f9fafb;border-top:1px solid #e5e7eb;font-size:12px;line-height:1.5;color:#6b7280;">
        Showtimes source: AMC public showtime pages<br>
        Ratings and posters source: OMDb, when available<br>
        Generated at: {escape(report['generated_at'])}
      </td></tr>
    </table>
  </td></tr></table>
</body></html>"""


def write_output(path: str, content: str) -> None:
    output_path = Path(path)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(content, encoding="utf-8")


def send_email(report: dict[str, Any], html: str, text: str) -> None:
    required = {
        "SMTP_HOST": os.getenv("SMTP_HOST"),
        "SMTP_USERNAME": os.getenv("SMTP_USERNAME"),
        "SMTP_PASSWORD": os.getenv("SMTP_PASSWORD"),
        "EMAIL_TO": os.getenv("EMAIL_TO", "jiaoao018325@gmail.com"),
    }
    missing = [name for name, value in required.items() if not value]
    if missing:
        raise RuntimeError(f"Missing email environment variables: {', '.join(missing)}")
    smtp_port = int(os.getenv("SMTP_PORT", "587"))
    email_from = os.getenv("EMAIL_FROM", required["SMTP_USERNAME"])
    featured_count = len(report["featured_wednesday_open_caption_after_6pm"])
    message = EmailMessage()
    message["Subject"] = f"AMC weekly movies: {featured_count} Wednesday open-caption picks near {report['location']['zip']}"
    message["From"] = email_from
    message["To"] = required["EMAIL_TO"]
    message.set_content(text)
    message.add_alternative(html, subtype="html")
    with smtplib.SMTP(required["SMTP_HOST"], smtp_port, timeout=30) as server:
        server.starttls()
        server.login(required["SMTP_USERNAME"], required["SMTP_PASSWORD"])
        server.send_message(message)
    print(f"Sent AMC weekly email to {required['EMAIL_TO']}")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Build and optionally email weekly AMC showtimes.")
    parser.add_argument("--zip", default=os.getenv("AMC_ZIP", "90048"))
    parser.add_argument("--radius", type=float, default=float(os.getenv("AMC_RADIUS", "5")))
    parser.add_argument("--date", default=os.getenv("AMC_START_DATE", "today"))
    parser.add_argument("--days", type=int, default=int(os.getenv("AMC_DAYS", "14")))
    parser.add_argument("--output", default=os.getenv("AMC_OUTPUT", DEFAULT_OUTPUT))
    parser.add_argument("--html-preview", default=os.getenv("AMC_HTML_PREVIEW", DEFAULT_HTML_PREVIEW))
    parser.add_argument("--send-email", action="store_true", default=os.getenv("SEND_EMAIL", "").lower() in {"1", "true", "yes"})
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    report = build_report(args.zip, args.radius, parse_date(args.date), args.days, os.getenv("OMDB_API_KEY"))
    text = build_text_email(report)
    html = build_email_html(report)
    write_output(args.output, json.dumps(report, indent=2) + "\n")
    write_output(args.html_preview, html)
    print(json.dumps(report, indent=2))
    if args.send_email:
        send_email(report, html, text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
