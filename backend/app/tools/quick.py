"""
Quick tools — the fast path for everyday requests, so Zoro answers or acts in one step
instead of clicking through pages (the "Jarvis" feel):

  weather.current  current weather for a place (Open-Meteo: free, no API key)
  youtube.search   find videos/songs; returns watch URLs the desktop opens and plays

They live in the same tool registry as MCP tools (same policy, approvals, audit), and run on
the server. The desktop then acts on their results directly: open_app with a URL opens it in
a new Zoro browser window.
"""
from __future__ import annotations

import json
import re
import time
import urllib.parse as up

import httpx

from .base import ALLOW, ToolResult, ToolSpec
from .builtins import UA, _searxng

GEO_URL = "https://geocoding-api.open-meteo.com/v1/search"
WX_URL = "https://api.open-meteo.com/v1/forecast"

# WMO weather codes (Open-Meteo) -> words
_WMO = {0: "clear sky", 1: "mainly clear", 2: "partly cloudy", 3: "overcast", 45: "fog",
        48: "freezing fog", 51: "light drizzle", 53: "drizzle", 55: "heavy drizzle",
        56: "freezing drizzle", 57: "freezing drizzle", 61: "light rain", 63: "rain",
        65: "heavy rain", 66: "freezing rain", 67: "freezing rain", 71: "light snow",
        73: "snow", 75: "heavy snow", 77: "snow grains", 80: "light showers", 81: "showers",
        82: "heavy showers", 85: "snow showers", 86: "heavy snow showers",
        95: "thunderstorm", 96: "thunderstorm with hail", 99: "thunderstorm with hail"}


# Names people say vs the official names the geocoder knows (live: "Bangalore" matched only
# "Bangalore Town, Sindh, Pakistan" — the city is listed as Bengaluru).
CITY_ALIASES = {"bangalore": "Bengaluru", "bombay": "Mumbai", "madras": "Chennai",
                "calcutta": "Kolkata", "gurgaon": "Gurugram", "mysore": "Mysuru",
                "trivandrum": "Thiruvananthapuram", "pondicherry": "Puducherry",
                "vizag": "Visakhapatnam", "baroda": "Vadodara", "poona": "Pune",
                "benares": "Varanasi", "banaras": "Varanasi", "cochin": "Kochi",
                "mangalore": "Mangaluru", "calicut": "Kozhikode", "belgaum": "Belagavi",
                "hubli": "Hubballi", "simla": "Shimla", "allahabad": "Prayagraj"}


async def weather_current(args: dict, *, transport=None) -> ToolResult:
    t0 = time.monotonic()
    place = str(args["location"]).strip()
    query = CITY_ALIASES.get(place.lower().split(",")[0].strip(), place)
    async with httpx.AsyncClient(timeout=12, headers={"User-Agent": UA},
                                 transport=transport) as c:
        try:
            g = (await c.get(GEO_URL, params={"name": query, "count": 5, "language": "en"})).json()
        except (httpx.HTTPError, ValueError) as e:
            return ToolResult(False, error=f"place lookup failed: {e}", elapsed_s=time.monotonic() - t0)
        hits = g.get("results") or []
        if not hits:
            return ToolResult(False, error=f"no place called {place!r}", elapsed_s=time.monotonic() - t0)
        # Several matches: the most populous is almost always the one meant.
        p = max(hits, key=lambda h: h.get("population") or 0)
        try:
            w = (await c.get(WX_URL, params={
                "latitude": p["latitude"], "longitude": p["longitude"], "timezone": "auto",
                "current": "temperature_2m,apparent_temperature,relative_humidity_2m,"
                           "precipitation,weather_code,wind_speed_10m"})).json()
        except (httpx.HTTPError, ValueError) as e:
            return ToolResult(False, error=f"weather lookup failed: {e}", elapsed_s=time.monotonic() - t0)
    cur = w.get("current") or {}
    if "temperature_2m" not in cur:
        return ToolResult(False, error="no current weather returned", elapsed_s=time.monotonic() - t0)
    name = ", ".join(x for x in (p.get("name"), p.get("admin1"), p.get("country")) if x)
    data = {"place": name, "temperature_c": cur.get("temperature_2m"),
            "feels_like_c": cur.get("apparent_temperature"),
            "humidity_pct": cur.get("relative_humidity_2m"),
            "precipitation_mm": cur.get("precipitation"),
            "wind_kmh": cur.get("wind_speed_10m"),
            "conditions": _WMO.get(int(cur.get("weather_code") or 0), "unknown"),
            "time": cur.get("time")}
    text = (f"{name}: {data['conditions']}, {data['temperature_c']} °C (feels like "
            f"{data['feels_like_c']} °C), humidity {data['humidity_pct']}%, wind "
            f"{data['wind_kmh']} km/h, precipitation {data['precipitation_mm']} mm "
            f"(local time {data['time']}).")
    return ToolResult(True, text, data, elapsed_s=time.monotonic() - t0)


def _watch_url(u: str) -> bool:
    try:
        x = up.urlparse(u)
    except ValueError:
        return False
    host = (x.hostname or "").lower()
    return x.scheme == "https" and (host in ("www.youtube.com", "youtube.com", "m.youtube.com")
                                    and x.path == "/watch" or host == "youtu.be")


YT_RESULTS = "https://www.youtube.com/results"
_BROWSER_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
               "Chrome/131.0 Safari/537.36")


def _views(text: str) -> int:
    digits = re.sub(r"[^\d]", "", text or "")
    return int(digits) if digits else 0


def _yt_videos(html: str) -> list[dict]:
    """Videos from YouTube's own results page, in YouTube's order (it ranks the popular,
    official upload first). Shorts/channels/playlists are skipped."""
    m = re.search(r"var ytInitialData = (\{.*?\});</script>", html or "", re.S)
    if not m:
        return []
    try:
        data = json.loads(m.group(1))
    except ValueError:
        return []
    out: list[dict] = []

    def walk(o):
        if isinstance(o, dict):
            v = o.get("videoRenderer")
            if isinstance(v, dict) and v.get("videoId"):
                title = "".join(r.get("text", "") for r in (v.get("title") or {}).get("runs", []))
                out.append({"title": title,
                            "url": f"https://www.youtube.com/watch?v={v['videoId']}",
                            "views": _views((v.get("viewCountText") or {}).get("simpleText", "")),
                            "channel": "".join(r.get("text", "") for r in
                                               (v.get("ownerText") or {}).get("runs", [])),
                            "length": (v.get("lengthText") or {}).get("simpleText", "")})
                return
            for x in o.values():
                walk(x)
        elif isinstance(o, list):
            for x in o:
                walk(x)
    walk(data)
    return out


async def _youtube_page(query: str, transport=None) -> list[dict]:
    from .builtins import _region
    gl = (_region()[0].split("-")[-1] or "IN").upper()
    try:
        async with httpx.AsyncClient(timeout=12, transport=transport, follow_redirects=True,
                                     headers={"User-Agent": _BROWSER_UA,
                                              "Accept-Language": "en-IN,en;q=0.9"}) as c:
            r = await c.get(YT_RESULTS, params={"search_query": query, "hl": "en", "gl": gl})
        return _yt_videos(r.text) if r.status_code == 200 else []
    except httpx.HTTPError:
        return []


async def youtube_search(args: dict, *, searxng_url: str | None = None,
                         transport=None) -> ToolResult:
    t0 = time.monotonic()
    query = str(args["query"]).strip()
    n = max(1, min(int(args.get("max_results") or 5), 10))
    if searxng_url is None:
        from ..config import get_settings
        searxng_url = get_settings().searxng_url
    # YouTube's own ranking first (live: SearXNG returned small uploads — a Christian song
    # and a cover — while the 19.6M-view 'Roshni Hi Roshni Hai' was YouTube's top result).
    videos: list[dict] = await _youtube_page(query, transport)
    if not videos and searxng_url:
        async with httpx.AsyncClient(timeout=15, headers={"User-Agent": UA},
                                     transport=transport) as c:
            # SearXNG's YouTube engine via its bang; plain results filtered to watch URLs.
            for q in (f"!yt {query}", f"{query} site:youtube.com"):
                videos = [v for v in await _searxng(c, searxng_url, q, n * 2) if _watch_url(v["url"])]
                if videos:
                    break
    search_page = "https://www.youtube.com/results?search_query=" + up.quote_plus(query)
    if not videos:
        # No direct video found: the search page still plays with one click.
        return ToolResult(True, f"No direct video link found. YouTube search page: {search_page}",
                          [{"title": f"YouTube search: {query}", "url": search_page}],
                          elapsed_s=time.monotonic() - t0)
    videos = videos[:n]
    text = "\n".join(f"{i + 1}. {v['title']}"
                     + (f" ({v['channel']}, {v['views']:,} views)" if v.get("views") else "")
                     + f" — {v['url']}" for i, v in enumerate(videos))
    return ToolResult(True, text + f"\n(search page: {search_page})", videos,
                      elapsed_s=time.monotonic() - t0)


def quick_specs() -> list[ToolSpec]:
    return [
        ToolSpec(
            name="weather.current", source="builtin", read_only=True, idempotent=True,
            policy=ALLOW, risk=1, handler=weather_current,
            description="Current weather for a city or place (temperature, conditions, "
                        "humidity, wind). Answer weather questions with this — no browser.",
            input_schema={"type": "object", "properties": {
                "location": {"type": "string", "minLength": 1, "maxLength": 120}},
                "required": ["location"], "additionalProperties": False}),
        ToolSpec(
            name="youtube.search", source="builtin", read_only=True, idempotent=True,
            policy=ALLOW, risk=1, handler=youtube_search,
            description="Find YouTube videos/songs. Returns watch URLs: to PLAY one, open_app "
                        "with that URL (it opens and plays in a Zoro browser window).",
            input_schema={"type": "object", "properties": {
                "query": {"type": "string", "minLength": 1, "maxLength": 200},
                "max_results": {"type": "integer", "minimum": 1, "maximum": 10}},
                "required": ["query"], "additionalProperties": False}),
    ]
