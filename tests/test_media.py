"""Media tab: news and NFL parsers, cache / stale-data behaviour, the no-AI news summary and the weather parsers.
All network calls are faked; these run offline."""
import time
import unittest
from unittest import mock

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # the project folder, where app.py lives
import app  # noqa: E402

RSS = b"""<?xml version="1.0"?><rss><channel>
<item><title>Big story - Reuters</title><source>Reuters</source><link>https://x/1</link><pubDate>Mon, 30 Nov 2026 11:45:44 GMT</pubDate></item>
<item><title>Is this the end? - AP News</title><source>AP News</source><link>https://x/2</link><pubDate>Mon, 30 Nov 2026 10:00:00 GMT</pubDate></item>
<item><title></title></item>
</channel></rss>"""


class Resp:
    def __init__(self, content=b"", js=None, status=200):
        self.content, self._js, self.status_code, self.ok = content, js, status, status < 400

    def json(self):
        return self._js

    def raise_for_status(self):
        if not self.ok:
            raise app.requests.HTTPError(response=self)


ESPN = {
    "standings?level=3": {"children": [{"children": [{"name": "AFC East", "standings": {"entries": [
        {"team": {"abbreviation": "BUF", "displayName": "Buffalo Bills"}, "stats": [
            {"name": "overall", "displayValue": "10-1"}, {"name": "wins", "displayValue": "10"}, {"name": "streak", "displayValue": "W7"}]},
        {"team": {"abbreviation": "MIA", "displayName": "Miami Dolphins"}, "stats": [
            {"name": "overall", "displayValue": "3-8"}, {"name": "wins", "displayValue": "3"}, {"name": "streak", "displayValue": "L5"}]}]}}]}]},
    "scoreboard": {"week": {"number": 12}, "events": [{"shortName": "MIA @ BUF", "status": {"type": {"shortDetail": "Final", "completed": True}},
                   "competitions": [{"competitors": [
                       {"homeAway": "home", "score": "31", "winner": True, "team": {"abbreviation": "BUF"}, "records": [{"summary": "10-1"}]},
                       {"homeAway": "away", "score": "10", "winner": False, "team": {"abbreviation": "MIA"}, "records": [{"summary": "3-8"}]}]}]}]},
    "injuries": {"injuries": [{"displayName": "Miami Dolphins", "injuries": [
        {"athlete": {"displayName": "Joe QB", "position": {"abbreviation": "QB"}}, "status": "Out", "details": {"type": "Knee"}},
        {"athlete": {"displayName": "Healthy Guy", "position": {"abbreviation": "WR"}}, "status": "Active"}]}]},
    "news?limit=8": {"articles": [{"headline": "Bills roll", "description": "d", "links": {"web": {"href": "https://espn/1"}}}]},
}


def fake_get(url, **kw):
    for k, v in ESPN.items():
        if url.endswith(k):
            return Resp(js=v)
    if "news.google.com" in url:
        return Resp(content=RSS)
    raise AssertionError(url)


class Parsers(unittest.TestCase):
    def test_news_items(self):
        with mock.patch.object(app.requests, "get", side_effect=fake_get):
            items = app._news_items("https://news.google.com/rss")
        self.assertEqual([i["title"] for i in items], ["Big story", "Is this the end?"])  # " - Outlet" removed, empty skipped
        self.assertEqual(items[0]["source"], "Reuters")
        self.assertTrue(items[0]["date"].startswith("Mon, 30 Nov"))

    def test_nfl(self):
        with mock.patch.object(app.requests, "get", side_effect=fake_get):
            d = app._nfl()
        self.assertEqual(d["week"], 12)
        self.assertEqual(d["divisions"][0]["teams"][0], {"abbr": "BUF", "name": "Buffalo Bills", "record": "10-1", "streak": "W7",
                                                         "diff": "", "wins": 10.0, "pct": ""})
        g = d["games"][0]
        self.assertEqual([t["abbr"] for t in g["teams"]], ["MIA", "BUF"])  # away team first
        self.assertTrue(g["done"])
        self.assertEqual(d["injuries"], [{"team": "Miami Dolphins", "rows": [{"player": "Joe QB", "pos": "QB", "status": "Out", "type": "Knee", "note": "", "date": ""}]}])
        self.assertIn("inj_digest", d)
        self.assertEqual(d["news"][0]["link"], "https://espn/1")

    def test_injury_digest(self):
        now = 1796100000  # 30 Nov 2026 evening
        iso = lambda h: app.time.strftime("%Y-%m-%dT%H:%MZ", app.time.gmtime(now - h * 3600))
        inj = [{"team": "Miami Dolphins", "rows": [
                   {"player": "Joe QB", "pos": "QB", "status": "Out", "type": "Knee", "note": "", "date": iso(2)},
                   {"player": "Old Guy", "pos": "WR", "status": "Out", "type": "Ankle", "note": "", "date": iso(24 * 10)},  # stale update
                   {"player": "Benched", "pos": "QB", "status": "Out", "type": "Coach's Decision", "note": "", "date": iso(1)},  # not an injury
                   {"player": "Maybe", "pos": "RB", "status": "Questionable", "type": "Hamstring", "note": "", "date": iso(5)}]},
               {"team": "Buffalo Bills", "rows": [
                   {"player": "Big OT", "pos": "OT", "status": "Injured Reserve", "type": "Wrist", "note": "", "date": iso(1)}]}]
        g = app.injury_digest(inj, now=now)
        self.assertEqual([r["player"] for r in g["latest"]], ["Big OT", "Joe QB"])  # newest first; "Wrist" is not "rest"
        self.assertIn("2 injured players are out", g["text"])
        self.assertIn("Quarterbacks: Joe QB (Dolphins, out, knee).", g["text"])
        self.assertIn("1 more are questionable", g["text"])
        self.assertIn("No players were ruled out", app.injury_digest([], now=now)["text"])

    def test_nfl_summary_without_ai(self):
        with mock.patch.object(app.requests, "get", side_effect=fake_get), mock.patch.object(app, "AI_KEY", ""):
            app._media.clear()
            s = app._nfl_summary()
        self.assertIn("Week 12: 1 games are final.", s["text"])
        self.assertIn("Biggest win: BUF beat MIA 31 to 10.", s["text"])
        self.assertIn("BUF (won 7 straight)", s["text"])
        self.assertIn("MIA (lost 5 straight)", s["text"])
        self.assertIn("Joe QB (Dolphins)", s["text"])

    def test_news_summary_fallback(self):
        """No AI free: lead stories, no doubled punctuation, and retried in 5 minutes instead of kept for an hour."""
        secs = {"sections": [{"name": "Top stories", "items": [{"title": "Is this the end?", "source": "AP"}]},
                             {"name": "Tech", "items": [{"title": "Chips", "source": "X"}]}], "at": time.time()}
        with mock.patch.object(app, "_cached", return_value=secs), mock.patch.object(app, "_summarize", return_value=("", "")):
            s = app._news_summary()
        self.assertEqual(s["text"], "Top stories: Is this the end? Tech: Chips.")
        self.assertEqual(s["_ttl"], 300)


class Cache(unittest.TestCase):
    def setUp(self):
        app._media.clear()

    def test_ttl(self):
        n = []
        fn = lambda: n.append(1) or {"v": len(n)}
        self.assertEqual(app._cached("k", fn, ttl=600)["v"], 1)
        self.assertEqual(app._cached("k", fn, ttl=600)["v"], 1)
        self.assertEqual(len(n), 1)

    def test_short_ttl_from_value(self):
        app._cached("k", lambda: {"v": 1, "_ttl": 300}, ttl=3600)
        self.assertEqual(app._media["k"][2], 300)
        self.assertNotIn("_ttl", app._media["k"][1])

    def test_failed_refresh_keeps_last_good(self):
        good = {"sections": [{"name": "A", "items": [{"title": "x"}]}], "at": 1}
        app._cached("news", lambda: good, empty=app._news_empty)
        app._media["news"] = (time.time() - 700, good, 600)  # expired
        out = app._cached("news", lambda: {"sections": [{"name": "A", "items": []}], "at": 2}, empty=app._news_empty)
        self.assertTrue(out["stale"])
        self.assertEqual(out["sections"], good["sections"])
        self.assertEqual(app._media["news"][2], 120)  # tries again in 2 minutes

    def test_empty_with_nothing_before(self):
        out = app._cached("nfl", lambda: {"divisions": [], "games": []}, empty=app._nfl_empty)
        self.assertNotIn("stale", out)
        self.assertEqual(app._media["nfl"][2], 120)


class Stocks(unittest.TestCase):
    def test_stock_line(self):
        j = {"chart": {"result": [{"meta": {"symbol": "TSLA", "shortName": "Tesla, Inc.", "currency": "USD", "regularMarketPrice": 408.28,
                                            "regularMarketTime": 1796059216}, "indicators": {"quote": [{"close": [390.0, None, 400.0, 408.28]}]}}]}}
        s = app.stock_line(j)
        self.assertTrue(s.startswith("Tesla, Inc. (TSLA) is at 408.28 USD, up 2.1 percent from the previous close of 400.00 (Yahoo Finance"), s)

    def test_symbols(self):
        seen = []
        with mock.patch.object(app.requests, "get", side_effect=lambda url, **kw: seen.append(url) or Resp(js={"chart": {"result": [
                {"meta": {"symbol": "X", "regularMarketPrice": 1.0}, "indicators": {"quote": [{"close": [1.0]}]}}]}})):
            app.stock_fallback("how is the s and p doing")
            app.stock_fallback("bitcoin price")
            app.stock_fallback("how is tesla stock")
        self.assertEqual([u.rsplit("/", 1)[1] for u in seen], ["%5EGSPC", "BTC-USD", "TSLA"])


class Weather(unittest.TestCase):
    def test_openmeteo(self):
        js = {"current": {"temperature_2m": 46.9, "apparent_temperature": 41.6, "weather_code": 3, "is_day": 1},
              "daily": {"temperature_2m_max": [53.8], "temperature_2m_min": [42.9], "precipitation_probability_max": [90], "weather_code": [61]}}
        with mock.patch.object(app.requests, "get", return_value=Resp(js=js)):
            d = app.wx_openmeteo(43.6, -116.3, True)
        self.assertEqual(d, {"temp": 46.9, "feels": 41.6, "text": "Overcast", "icon": "cloud", "is_day": True,
                             "high": 53.8, "low": 42.9, "rain_pct": 90, "outlook": "Light rain"})

    def test_openmeteo_without_daily(self):
        js = {"current": {"temperature_2m": 1, "apparent_temperature": 0, "weather_code": 0, "is_day": 0}}
        with mock.patch.object(app.requests, "get", return_value=Resp(js=js)):
            d = app.wx_openmeteo(0, 0, False)
        self.assertNotIn("high", d)
        self.assertFalse(d["is_day"])

    def test_wttr(self):
        js = {"current_condition": [{"temp_F": "46", "temp_C": "8", "FeelsLikeF": "40", "FeelsLikeC": "4", "weatherDesc": [{"value": "Light rain shower"}]}],
              "weather": [{"maxtempF": "53", "mintempF": "42", "maxtempC": "12", "mintempC": "6", "hourly": [{"chanceofrain": "20"}, {"chanceofrain": "58"}]}]}
        with mock.patch.object(app.requests, "get", return_value=Resp(js=js)):
            d = app.wx_wttr(0, 0, True)
        self.assertEqual((d["temp"], d["high"], d["low"], d["rain_pct"], d["icon"]), (46.0, 53.0, 42.0, 58, "rain"))

    def test_icon_key(self):
        self.assertEqual(app.icon_key("Chance Light Rain"), "rain")
        self.assertEqual(app.icon_key("Thunderstorm with hail"), "storm")
        self.assertEqual(app.icon_key("Mostly Sunny"), "pcloudy")


if __name__ == "__main__":
    unittest.main()
