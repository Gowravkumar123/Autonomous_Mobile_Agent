"""Quick tools (weather.current, youtube.search) — offline, with simulated HTTP.

    python -m tests.test_quick_tools
"""
from __future__ import annotations

import asyncio
import json

import httpx

from app.tools.quick import quick_specs, weather_current, youtube_search

PASS = 0


def check(cond: bool, label: str) -> None:
    global PASS
    assert cond, f"FAIL: {label}"
    PASS += 1
    print(f"PASS {label}")


def weather_transport() -> httpx.MockTransport:
    def handler(req: httpx.Request) -> httpx.Response:
        if "geocoding" in req.url.host:
            name = req.url.params.get("name")
            if name == "Nowhereville":
                return httpx.Response(200, json={})
            return httpx.Response(200, json={"results": [{
                "name": "Hyderabad", "admin1": "Telangana", "country": "India",
                "latitude": 17.38, "longitude": 78.46}]})
        return httpx.Response(200, json={"current": {
            "time": "2026-12-04T10:15", "temperature_2m": 26.0, "apparent_temperature": 28.4,
            "relative_humidity_2m": 62, "precipitation": 0.0, "weather_code": 3,
            "wind_speed_10m": 6.0}})
    return httpx.MockTransport(handler)


def searx_transport(results: list[dict]) -> httpx.MockTransport:
    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"results": results})
    return httpx.MockTransport(handler)


async def main() -> None:
    r = await weather_current({"location": "Hyderabad"}, transport=weather_transport())
    check(r.ok and "Hyderabad, Telangana, India" in r.text and "overcast" in r.text
          and "26.0 °C" in r.text and r.structured["humidity_pct"] == 62,
          f"weather.current answers in one call ({r.text[:60]}…)")
    asked: list[str] = []

    def picky(req: httpx.Request) -> httpx.Response:
        if "geocoding" in req.url.host:
            asked.append(req.url.params.get("name"))
            return httpx.Response(200, json={"results": [
                {"name": "Bengaluru Town", "country": "Elsewhere", "latitude": 1, "longitude": 1},
                {"name": "Bengaluru", "admin1": "Karnataka", "country": "India",
                 "latitude": 12.97, "longitude": 77.59, "population": 8443675}]})
        return weather_transport().handler(req)
    r = await weather_current({"location": "Bangalore"}, transport=httpx.MockTransport(picky))
    check(asked == ["Bengaluru"] and r.ok and "Karnataka, India" in r.text,
          "'Bangalore' -> Bengaluru (old city name) and the most populous match wins "
          "(live: it answered for 'Bangalore Town, Sindh, Pakistan')")
    r = await weather_current({"location": "Nowhereville"}, transport=weather_transport())
    check(not r.ok and "no place" in r.error, "unknown place -> a clear error, not a guess")

    vids = [{"title": "Top Song 1", "url": "https://www.youtube.com/watch?v=abc123"},
            {"title": "A channel page", "url": "https://www.youtube.com/@someone"},
            {"title": "Not YouTube", "url": "https://evil.example/watch?v=x"},
            {"title": "Short link", "url": "https://youtu.be/xyz"}]
    r = await youtube_search({"query": "trending songs"}, searxng_url="http://searx",
                             transport=searx_transport(vids))
    urls = [v["url"] for v in r.structured]
    check(r.ok and urls == ["https://www.youtube.com/watch?v=abc123", "https://youtu.be/xyz"],
          "youtube.search returns only real YouTube watch links (no channels, no other sites)")
    r = await youtube_search({"query": "trending songs"}, searxng_url="",
                             transport=searx_transport([]))
    check(r.ok and r.structured[0]["url"] ==
          "https://www.youtube.com/results?search_query=trending+songs",
          "no results anywhere -> the YouTube search page (still one click to play)")

    import json as _json
    page = ("<script>var ytInitialData = " + _json.dumps({"contents": [
        {"reelShelfRenderer": {"items": [{"reelItemRenderer": {"videoId": "short1"}}]}},
        {"videoRenderer": {"videoId": "kwjp52YYlwQ", "title": {"runs": [{"text": "Roshni Hi Roshni Hai"}]},
                           "viewCountText": {"simpleText": "1,96,88,552 views"},
                           "ownerText": {"runs": [{"text": "Soumya M"}]}}},
        {"videoRenderer": {"videoId": "JS_VW4MvGMs", "title": {"runs": [{"text": "Roshni Roshni Sara Alam"}]},
                           "viewCountText": {"simpleText": "1,35,842 views"}}}]})
        + ";</script>")

    def yt(req: httpx.Request) -> httpx.Response:
        assert req.url.host == "www.youtube.com" and req.url.params["gl"] == "IN"
        return httpx.Response(200, text=page)
    r = await youtube_search({"query": "Roshni Roshni"}, searxng_url="http://searx",
                             transport=httpx.MockTransport(yt))
    check([v["url"][-11:] for v in r.structured] == ["kwjp52YYlwQ", "JS_VW4MvGMs"]
          and r.structured[0]["views"] == 19688552 and "Soumya M" in r.text,
          "YouTube's own ranking first (India), with views; Shorts skipped (live: SearXNG "
          "gave small uploads, not the 19.6M-view song)")
    from app.agent.controller import _best_title
    check(_best_title("Roshni Roshni song", r.structured)["url"].endswith("kwjp52YYlwQ")
          and _best_title("Roshni Roshni", r.structured,
                          {r.structured[0]["url"]})["url"].endswith("JS_VW4MvGMs"),
          "the popular match wins ('song' isn't a title word); a 'Didn't work' video is skipped")

    names = {s.name for s in quick_specs()}
    check(names == {"weather.current", "youtube.search"}
          and all(s.read_only and s.risk == 1 for s in quick_specs()),
          "quick tools are registered read-only, low risk")
    from app.tools.registry import ToolRegistry
    reg = ToolRegistry({})
    await reg.start()
    check({"web.search", "web.fetch", "weather.current", "youtube.search"} <= set(reg.names()),
          f"the registry (same one MCP tools join) offers them ({sorted(reg.names())})")
    await reg.stop()
    print(f"\nQUICK TOOLS PASS  ({PASS} checks)")


if __name__ == "__main__":
    asyncio.run(main())
