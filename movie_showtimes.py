"""
movie_showtimes.py
------------------
Given a US zipcode and a date, produce two linked tables:

    1. Cinemas within a configurable radius (default 3 mi)
    2. Movies currently playing in that metro area, with IMDb + Rotten
       Tomatoes ratings and a poster URL

Why two tables instead of cinema-x-movie?
-----------------------------------------
As of 2026, no free public API exposes per-cinema, per-date showtimes for
US theaters:
  * Google removed the showtimes module from the SERP for most queries
  * IMDb's showtimes pages are bot-blocked via Akamai
  * Gracenote/TMS and Movieglu are paid-contract only
SerpAPI's `knowledge_graph.popular_movies` for a "movies" query with a
location is the most reliable free signal of "what is currently playing
in this metro area".

Data sources
------------
* Zippopotam.us  -> zipcode -> (lat, lon)                        (no key)
* Overpass API   -> OpenStreetMap cinemas within radius          (no key)
* SerpAPI        -> Google "movies" SERP for popular_movies      (SERPAPI_KEY,
                    free 250/mo at the time of writing)
* OMDb API       -> IMDb + Rotten Tomatoes ratings + poster      (OMDB_API_KEY)

Environment variables (read from process env or a local .env file)
------------------------------------------------------------------
SERPAPI_KEY   required   https://serpapi.com/users/sign_up   (free 100/mo)
OMDB_API_KEY  required   https://www.omdbapi.com/apikey.aspx (free 1000/day)

Put them in a `.env` file next to this script:

    SERPAPI_KEY=your_serpapi_key_here
    OMDB_API_KEY=your_omdb_key_here

`*.env` is already covered by .gitignore in this repo.

Usage
-----
    python movie_showtimes.py --zip 90028 --date 2026-04-25
    python movie_showtimes.py --zip 10001 --date today --radius 3 --format json
    python movie_showtimes.py --zip 90028 --date 2026-04-25 --output movies.csv
    python movie_showtimes.py --zip 90028 --date today --env-file ~/.secrets/movies.env
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import os
import re
import sys
import time
from dataclasses import dataclass, field, asdict
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Iterable

import requests

EARTH_RADIUS_MI = 3958.7613
OVERPASS_URLS = [
    "https://overpass-api.de/api/interpreter",
    "https://overpass.kumi.systems/api/interpreter",
    "https://overpass.openstreetmap.ru/api/interpreter",
]
ZIPPOPOTAM_URL = "https://api.zippopotam.us/us/{zip}"
SERPAPI_URL = "https://serpapi.com/search.json"
SERPAPI_LOCATIONS_URL = "https://serpapi.com/locations.json"
OMDB_URL = "http://www.omdbapi.com/"
FANDANGO_ZIP_URL = "https://www.fandango.com/{zip}_movietimes"
FANDANGO_BASE = "https://www.fandango.com"

REQUEST_TIMEOUT = 30
USER_AGENT = "movie_showtimes.py/1.0 (personal-use; contact via local script)"
DEFAULT_HEADERS = {"User-Agent": USER_AGENT, "Accept": "application/json"}


def load_dotenv(path: str | os.PathLike | None = None, *, override: bool = False) -> dict:
    """
    Minimal .env loader (no third-party deps).

    Supports:
        KEY=value
        KEY="quoted value"
        KEY='quoted value'
        # comments and blank lines
        export KEY=value

    Variables already present in os.environ are NOT overwritten unless
    override=True.
    """
    candidates: list[Path] = []
    if path:
        candidates.append(Path(path).expanduser())
    else:
        here = Path(__file__).resolve().parent
        candidates += [Path.cwd() / ".env", here / ".env"]

    loaded: dict[str, str] = {}
    for p in candidates:
        if not p.is_file():
            continue
        for raw in p.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("export "):
                line = line[len("export "):].lstrip()
            if "=" not in line:
                continue
            key, _, val = line.partition("=")
            key = key.strip()
            val = val.strip()
            if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
                val = val[1:-1]
            if override or key not in os.environ:
                os.environ[key] = val
            loaded[key] = val
        break
    return loaded


@dataclass
class Cinema:
    name: str
    lat: float
    lon: float
    distance_mi: float
    address: str = ""
    fandango_url: str = ""  # one-click link to this cinema's showtimes for the date


@dataclass
class FandangoTheater:
    name: str
    slug: str           # e.g. "amc-the-grove-14-aaqgt"
    theater_id: str     # e.g. "AAQGT"
    url: str            # full showtimes URL for the requested date


@dataclass
class Movie:
    title: str
    imdb_rating: str = "N/A"
    rotten_tomatoes: str = "N/A"
    metacritic: str = "N/A"
    runtime: str = ""
    genre: str = ""
    poster: str = ""
    plot: str = ""


def haversine_mi(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance in miles."""
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * EARTH_RADIUS_MI * math.asin(math.sqrt(a))


def parse_date(value: str) -> date:
    if value.lower() in {"today", "now"}:
        return date.today()
    if value.lower() == "tomorrow":
        return date.today() + timedelta(days=1)
    return datetime.strptime(value, "%Y-%m-%d").date()


def geocode_zip(zipcode: str) -> tuple[float, float, str]:
    """Return (lat, lon, place_label) for a US zipcode."""
    r = requests.get(
        ZIPPOPOTAM_URL.format(zip=zipcode),
        headers=DEFAULT_HEADERS,
        timeout=REQUEST_TIMEOUT,
    )
    if r.status_code == 404:
        raise SystemExit(f"Zipcode {zipcode!r} not found.")
    r.raise_for_status()
    data = r.json()
    place = data["places"][0]
    label = f"{place['place name']}, {place['state abbreviation']} {data['post code']}"
    return float(place["latitude"]), float(place["longitude"]), label


def find_cinemas(lat: float, lon: float, radius_mi: float) -> list[Cinema]:
    """Query Overpass for cinemas within radius_mi of (lat, lon).

    Cycles through known Overpass mirrors because the main endpoint
    occasionally returns 406/429/504 under load or when it dislikes the UA.
    """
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

    last_err: Exception | None = None
    response = None
    for url in OVERPASS_URLS:
        try:
            r = requests.post(
                url,
                data={"data": query},
                headers=headers,
                timeout=REQUEST_TIMEOUT,
            )
            if r.status_code in (406, 429, 502, 503, 504):
                last_err = requests.HTTPError(
                    f"{r.status_code} from {url}", response=r
                )
                print(f"[warn] {url} returned {r.status_code}; trying next mirror.",
                      file=sys.stderr)
                continue
            r.raise_for_status()
            response = r
            break
        except requests.RequestException as e:
            last_err = e
            print(f"[warn] {url} failed: {e}; trying next mirror.", file=sys.stderr)
            continue

    if response is None:
        raise SystemExit(
            f"All Overpass mirrors failed. Last error: {last_err}"
        )

    elements = response.json().get("elements", [])

    cinemas: list[Cinema] = []
    seen: set[str] = set()
    for el in elements:
        tags = el.get("tags", {})
        name = tags.get("name") or tags.get("brand")
        if not name:
            continue
        if "center" in el:
            clat, clon = el["center"]["lat"], el["center"]["lon"]
        else:
            clat, clon = el.get("lat"), el.get("lon")
        if clat is None or clon is None:
            continue
        key = name.strip().lower()
        if key in seen:
            continue
        seen.add(key)
        addr_parts = [
            tags.get("addr:housenumber"),
            tags.get("addr:street"),
            tags.get("addr:city"),
            tags.get("addr:state"),
            tags.get("addr:postcode"),
        ]
        address = " ".join(p for p in addr_parts if p)
        cinemas.append(
            Cinema(
                name=name.strip(),
                lat=clat,
                lon=clon,
                distance_mi=round(haversine_mi(lat, lon, clat, clon), 2),
                address=address,
            )
        )
    cinemas.sort(key=lambda c: c.distance_mi)
    return cinemas


# Matches Fandango theater dropdown <option> tags:
#   <option value="/amc-the-grove-14-aaqgt/theater-page">AMC The Grove 14</option>
_FANDANGO_OPTION_RE = re.compile(
    r'<option\s+value="(/(?P<slug>[a-z0-9][a-z0-9-]+-(?P<id>[a-z0-9]{4,6}))/theater-page)"[^>]*>'
    r'(?P<name>[^<]+)</option>',
    re.IGNORECASE,
)


def fetch_fandango_theaters(zipcode: str, target_date: date) -> list[FandangoTheater]:
    """
    Fetch the Fandango "movies near {zip}" page and parse its nearby-theaters
    dropdown to extract a curated list of cinemas with one-click showtime URLs.

    Per-theater showtimes can't be auto-extracted (Fandango's XHR API requires
    bot-protection tokens), but the per-theater showtimes *page* is publicly
    viewable. We build a URL like:
        https://www.fandango.com/{slug}/theater-page?date=YYYY-MM-DD
    so the user gets one-click access to that cinema's actual showtime grid.
    """
    url = FANDANGO_ZIP_URL.format(zip=zipcode)
    try:
        r = requests.get(
            url,
            headers={
                "User-Agent": (
                    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120 Safari/537.36"
                ),
                "Accept": "text/html,application/xhtml+xml",
            },
            timeout=REQUEST_TIMEOUT,
        )
        r.raise_for_status()
    except requests.RequestException as e:
        print(f"[warn] Fandango fetch failed: {e}", file=sys.stderr)
        return []

    out: list[FandangoTheater] = []
    seen: set[str] = set()
    for m in _FANDANGO_OPTION_RE.finditer(r.text):
        tid = m.group("id").upper()
        if tid in seen:
            continue
        seen.add(tid)
        slug = m.group("slug")
        out.append(FandangoTheater(
            name=m.group("name").strip(),
            slug=slug,
            theater_id=tid,
            url=f"{FANDANGO_BASE}/{slug}/theater-page?date={target_date.isoformat()}",
        ))
    return out


def _normalize(s: str) -> set[str]:
    """Lowercase tokens with chain prefixes/punctuation stripped, for matching."""
    s = s.lower()
    for ch in ".,'\"&-/()":
        s = s.replace(ch, " ")
    tokens = {t for t in s.split() if t and t not in {
        "the", "a", "an", "at", "of", "and", "theatre", "theater", "theaters",
        "theatres", "cinema", "cinemas", "movies", "imax", "xd",
    }}
    return tokens


def attach_fandango_links(cinemas: list[Cinema], theaters: list[FandangoTheater]) -> int:
    """
    Best-effort match Fandango theaters to OSM cinemas by token overlap, and
    populate Cinema.fandango_url. Returns count of matches.
    """
    matched = 0
    for c in cinemas:
        c_tokens = _normalize(c.name)
        if not c_tokens:
            continue
        best: tuple[int, FandangoTheater | None] = (0, None)
        for t in theaters:
            t_tokens = _normalize(t.name)
            score = len(c_tokens & t_tokens)
            if score > best[0]:
                best = (score, t)
        if best[0] >= 2 and best[1] is not None:
            c.fandango_url = best[1].url
            matched += 1
    return matched


def lookup_serpapi_location(query: str) -> str | None:
    """
    Resolve a free-form place name (e.g. "Los Angeles, CA") to SerpAPI's
    canonical_name format (e.g. "Los Angeles, California, United States"),
    which Google's geo-targeting actually accepts.
    """
    try:
        r = requests.get(
            SERPAPI_LOCATIONS_URL,
            params={"q": query, "limit": 5},
            headers=DEFAULT_HEADERS,
            timeout=REQUEST_TIMEOUT,
        )
        r.raise_for_status()
        results = r.json() or []
    except (requests.RequestException, ValueError):
        return None
    for entry in results:
        name = entry.get("canonical_name") or entry.get("name")
        if name and "United States" in name:
            return name
    if results:
        return results[0].get("canonical_name") or results[0].get("name")
    return None


def _serpapi_search(query: str, location: str | None, api_key: str) -> dict:
    params = {
        "engine": "google",
        "q": query,
        "google_domain": "google.com",
        "gl": "us",
        "hl": "en",
        "api_key": api_key,
    }
    if location:
        params["location"] = location
    r = requests.get(
        SERPAPI_URL,
        params=params,
        headers=DEFAULT_HEADERS,
        timeout=REQUEST_TIMEOUT,
    )
    if not r.ok:
        try:
            err = r.json().get("error", r.text[:300])
        except ValueError:
            err = r.text[:300]
        raise SystemExit(f"SerpAPI {r.status_code} on q={query!r}: {err}")
    return r.json()


def fetch_popular_movies(
    zipcode: str,
    place_label: str,
    api_key: str,
    debug_path: str | None = None,
) -> list[str]:
    """
    Return a list of movie titles currently popular in the given metro area.

    Strategy: a single SerpAPI search for "movies" with a geo-targeted
    `location` parameter. Google's response includes a knowledge_graph block
    with `popular_movies` (currently in theaters) and `top_picks` arrays. We
    use these as the canonical "what's playing in this area" list.

    Costs exactly 1 SerpAPI search.
    """
    city = place_label.split(",")[0].strip()
    state_zip = place_label.split(",", 1)[1].strip() if "," in place_label else ""
    state = state_zip.split()[0] if state_zip else ""

    candidates = [f"{city}, {state}".strip(", "), city, zipcode]
    location = None
    for cand in candidates:
        location = lookup_serpapi_location(cand)
        if location:
            break
    if location:
        print(f"[info] SerpAPI location resolved to: {location}", file=sys.stderr)
    else:
        print("[warn] Could not resolve a SerpAPI canonical location; "
              "results will not be geo-targeted.", file=sys.stderr)

    payload = _serpapi_search("movies", location, api_key)

    if debug_path:
        try:
            with open(debug_path, "w", encoding="utf-8") as f:
                json.dump(payload, f, indent=2)
            print(f"[debug] Wrote SerpAPI response to {debug_path}",
                  file=sys.stderr)
        except OSError as e:
            print(f"[warn] Could not write debug file: {e}", file=sys.stderr)

    kg = payload.get("knowledge_graph") or {}
    titles: list[str] = []
    seen: set[str] = set()
    for source_key in ("popular_movies", "top_picks"):
        for entry in kg.get(source_key, []) or []:
            name = (entry.get("name") or "").strip()
            if not name:
                continue
            key = name.lower()
            if key in seen:
                continue
            seen.add(key)
            titles.append(name)

    if not titles:
        print("[warn] Google returned no popular_movies block. The script "
              "cannot infer what's currently playing without it.",
              file=sys.stderr)
    return titles


def fetch_movie_meta(title: str, api_key: str, cache: dict) -> Movie:
    """Look up IMDb / RT ratings + poster via OMDb. Cached by title."""
    key = title.lower().strip()
    if key in cache:
        return cache[key]
    try:
        r = requests.get(
            OMDB_URL,
            params={"t": title, "apikey": api_key},
            headers=DEFAULT_HEADERS,
            timeout=REQUEST_TIMEOUT,
        )
        r.raise_for_status()
        data = r.json()
    except requests.RequestException:
        data = {}

    ok = data.get("Response") == "True"
    imdb = data.get("imdbRating", "N/A") if ok else "N/A"
    rt = "N/A"
    meta = "N/A"
    for rating in data.get("Ratings", []) or []:
        src = rating.get("Source")
        if src == "Rotten Tomatoes":
            rt = rating.get("Value", "N/A")
        elif src == "Metacritic":
            meta = rating.get("Value", "N/A")
    if meta == "N/A":
        ms = data.get("Metascore")
        if ms and ms != "N/A":
            meta = f"{ms}/100"
    poster_raw = data.get("Poster")
    poster = poster_raw if poster_raw and poster_raw != "N/A" else ""
    movie = Movie(
        title=title,
        imdb_rating=imdb,
        rotten_tomatoes=rt,
        metacritic=meta,
        runtime=data.get("Runtime", "") if data.get("Runtime") != "N/A" else "",
        genre=data.get("Genre", "") if data.get("Genre") != "N/A" else "",
        poster=poster,
        plot=data.get("Plot", "") if data.get("Plot") != "N/A" else "",
    )
    cache[key] = movie
    time.sleep(0.1)
    return movie


def build_tables(
    zipcode: str,
    target_date: date,
    radius_mi: float,
    serpapi_key: str,
    omdb_key: str,
    debug_path: str | None = None,
) -> tuple[list[Cinema], list[Movie]]:
    lat, lon, place_label = geocode_zip(zipcode)
    print(
        f"[info] {place_label}  ({lat:.4f}, {lon:.4f})  "
        f"radius={radius_mi}mi  date={target_date.isoformat()}",
        file=sys.stderr,
    )

    cinemas = find_cinemas(lat, lon, radius_mi)
    print(f"[info] {len(cinemas)} cinemas found via OpenStreetMap "
          f"within {radius_mi} mi.", file=sys.stderr)

    fandango_theaters = fetch_fandango_theaters(zipcode, target_date)
    print(f"[info] {len(fandango_theaters)} Fandango theaters listed for {zipcode}.",
          file=sys.stderr)
    matched = attach_fandango_links(cinemas, fandango_theaters)
    print(f"[info] Matched Fandango showtimes URL to {matched}/{len(cinemas)} OSM cinemas.",
          file=sys.stderr)

    titles = fetch_popular_movies(zipcode, place_label, serpapi_key, debug_path)
    print(f"[info] {len(titles)} popular movies returned by Google for "
          f"this metro area.", file=sys.stderr)

    cache: dict = {}
    movies: list[Movie] = []
    for t in titles:
        movies.append(fetch_movie_meta(t, omdb_key, cache))
    return cinemas, movies


def _render_grid(headers: list[str], rows: list[list[str]]) -> str:
    if not rows:
        return "(empty)"
    widths = [max(len(str(r[i])) for r in [headers, *rows]) for i in range(len(headers))]
    line = "  ".join(h.ljust(widths[i]) for i, h in enumerate(headers))
    sep = "  ".join("-" * widths[i] for i in range(len(headers)))
    out = [line, sep]
    for r in rows:
        out.append("  ".join(str(c).ljust(widths[i]) for i, c in enumerate(r)))
    return "\n".join(out)


def render_text(
    cinemas: list[Cinema],
    movies: list[Movie],
    place_label: str,
    target_date: date,
    radius_mi: float,
) -> str:
    parts: list[str] = []
    parts.append(f"=== Cinemas within {radius_mi} mi of {place_label} ===")
    parts.append(_render_grid(
        ["#", "Distance", "Cinema", "Showtimes (Fandango)", "Address"],
        [[str(i + 1), f"{c.distance_mi:.2f} mi", c.name,
          c.fandango_url or "(no Fandango listing)", c.address or "-"]
         for i, c in enumerate(cinemas)],
    ))
    parts.append("")
    parts.append(f"=== Movies playing in this area on {target_date.isoformat()} ===")
    parts.append(_render_grid(
        ["#", "Title", "IMDb", "RT", "Metacritic", "Runtime", "Genre", "Poster"],
        [[str(i + 1), m.title, m.imdb_rating, m.rotten_tomatoes, m.metacritic,
          m.runtime or "-", m.genre or "-", m.poster or "-"]
         for i, m in enumerate(movies)],
    ))
    parts.append("")
    parts.append(
        "Note: Per-cinema showtime data is not free-extractable in 2026 (every "
        "free source either kills the data, rate-limits, or requires bot tokens). "
        "Workaround: each cinema row above has a 'Showtimes (Fandango)' URL -- "
        "click it to see exactly what is playing at that cinema on this date "
        "with showtimes. The 'Movies' table below is the metro-area now-playing "
        "list with ratings and posters."
    )
    return "\n".join(parts)


def write_csvs(out_path: str, cinemas: list[Cinema], movies: list[Movie]) -> tuple[str, str]:
    base, ext = os.path.splitext(out_path)
    if not ext:
        ext = ".csv"
    cinemas_path = f"{base}.cinemas{ext}"
    movies_path = f"{base}.movies{ext}"
    with open(cinemas_path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["name", "distance_mi", "address", "fandango_showtimes_url",
                    "lat", "lon"])
        for c in cinemas:
            w.writerow([c.name, c.distance_mi, c.address, c.fandango_url,
                        c.lat, c.lon])
    with open(movies_path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["title", "imdb_rating", "rotten_tomatoes", "metacritic",
                    "runtime", "genre", "poster", "plot"])
        for m in movies:
            w.writerow([m.title, m.imdb_rating, m.rotten_tomatoes, m.metacritic,
                        m.runtime, m.genre, m.poster, m.plot])
    return cinemas_path, movies_path


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--zip", required=True, help="US zipcode (e.g. 90028)")
    p.add_argument("--date", required=True, help="YYYY-MM-DD or 'today'/'tomorrow'")
    p.add_argument("--radius", type=float, default=3.0, help="Search radius in miles (default 3)")
    p.add_argument("--format", choices=["table", "json", "csv"], default="table")
    p.add_argument("--output", help="Write to file instead of stdout (csv/json)")
    p.add_argument("--env-file", help="Path to a .env file (defaults to ./.env)")
    p.add_argument("--debug", metavar="PATH", help="Dump the raw SerpAPI response JSON to PATH for inspection.")
    args = p.parse_args()

    load_dotenv(args.env_file)

    serpapi_key = os.environ.get("SERPAPI_KEY")
    omdb_key = os.environ.get("OMDB_API_KEY")
    if not serpapi_key:
        sys.exit(
            "ERROR: SERPAPI_KEY not set. Add it to .env or export it. "
            "Get one at https://serpapi.com."
        )
    if not omdb_key:
        sys.exit(
            "ERROR: OMDB_API_KEY not set. Add it to .env or export it. "
            "Get one at https://www.omdbapi.com/apikey.aspx."
        )

    target_date = parse_date(args.date)
    cinemas, movies = build_tables(
        zipcode=args.zip,
        target_date=target_date,
        radius_mi=args.radius,
        serpapi_key=serpapi_key,
        omdb_key=omdb_key,
        debug_path=args.debug,
    )

    place_label = f"zip {args.zip}"
    try:
        _, _, place_label = geocode_zip(args.zip)
    except SystemExit:
        pass

    if args.format == "json":
        payload = {
            "zip": args.zip,
            "place": place_label,
            "date": target_date.isoformat(),
            "radius_mi": args.radius,
            "cinemas": [asdict(c) for c in cinemas],
            "movies": [asdict(m) for m in movies],
        }
        text = json.dumps(payload, indent=2)
        if args.output:
            with open(args.output, "w", encoding="utf-8") as f:
                f.write(text)
            print(f"Wrote JSON to {args.output}", file=sys.stderr)
        else:
            print(text)
    elif args.format == "csv":
        path = args.output or "showings.csv"
        cp, mp = write_csvs(path, cinemas, movies)
        print(f"Wrote {len(cinemas)} cinemas to {cp}", file=sys.stderr)
        print(f"Wrote {len(movies)} movies to {mp}", file=sys.stderr)
    else:
        print(render_text(cinemas, movies, place_label, target_date, args.radius))
    return 0


if __name__ == "__main__":
    sys.exit(main())
