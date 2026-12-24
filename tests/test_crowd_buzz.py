"""get_crowd_buzz: daily mention counts and mood from AssetFeed.

No network and no real key: the provider is fed recorded-shape responses.
"""
from __future__ import annotations

import io
import json
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

import pytest

from money_atlas_mcp.providers import AssetFeed, ProviderError, Router
from money_atlas_mcp.server import TOOLS, Server

# A free key: 7 days, the latest one the day before yesterday.
LAST = datetime.now(timezone.utc).date() - timedelta(days=2)
DAYS = [(LAST - timedelta(days=6 - i)).isoformat() for i in range(7)]
MENTIONS = [120, 130, 110, 40, 35, 140, 150]
MOOD = [55, 56, None, 58, 59, 60, None]


def body(kind, values, days=DAYS, name="Apple Inc."):
    return json.dumps({"success": True, "data": {
        "asset": {"class": "stock", "identifier": "AAPL", "name": name},
        "kind": kind, "days": 7,
        "series": [{"date": d, "value": v} for d, v in zip(days, values)]}, "meta": None})


def recorded(mentions=None, index=None, calls=None):
    def fetch(url, headers):
        if calls is not None:
            calls.append((url, headers))
        kind = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)["kind"][0]
        out = mentions if kind == "mentions" else index
        if isinstance(out, int):                 # an HTTP status
            err = urllib.error.HTTPError(url, out, "nope", {}, io.BytesIO(b""))
            raise ProviderError(f"request failed: HTTPError: {err}") from err
        if out is None:
            out = body(kind, MENTIONS if kind == "mentions" else MOOD)
        return out
    return fetch


@pytest.fixture(autouse=True)
def key(monkeypatch):
    monkeypatch.setenv("ASSETFEED_API_KEY", "test-key")


def test_asks_for_seven_days_and_keeps_the_key_out_of_the_url():
    calls = []
    AssetFeed(recorded(calls=calls)).buzz("stock", "AAPL")
    queries = [urllib.parse.parse_qs(urllib.parse.urlsplit(u).query) for u, _ in calls]
    assert [q["kind"] for q in queries] == [["mentions"], ["index"]]
    for url, headers in calls:
        assert url.startswith("https://api.assetfeed.com/api/v2/get_chart_data?")
        assert "test-key" not in url
        assert headers == {"Authorization": "Bearer test-key"}
    assert all(q["days"] == ["7"] and q["class"] == ["stock"] and q["identifier"] == ["AAPL"]
               for q in queries)


def test_merges_counts_and_mood_by_day_and_reports_the_latest_that_arrived():
    out = AssetFeed(recorded()).buzz("stock", "AAPL")
    assert [d["date"] for d in out["days"]] == DAYS
    assert [d["mentions"] for d in out["days"]] == MENTIONS
    assert out["latest"] == out["days"][-1]
    assert out["latest"]["date"] == out["as_of"] == DAYS[-1]
    assert out["latest"]["weekday"] == LAST.strftime("%A")
    assert out["source"] == "assetfeed" and out["name"] == "Apple Inc."


def test_a_null_day_stays_null_and_is_never_zero():
    out = AssetFeed(recorded()).buzz("stock", "AAPL")
    assert [d["mood"] for d in out["days"]] == MOOD
    assert out["latest"]["mood"] is None            # not carried over from the day before
    gaps = AssetFeed(recorded(mentions=body("mentions", [None] + MENTIONS[1:]))).buzz("stock", "AAPL")
    assert gaps["days"][0]["mentions"] is None
    assert "not zero" in out["note"]


def test_a_day_with_no_mood_reading_yet_is_null():
    short = body("index", MOOD[:6], DAYS[:6])
    out = AssetFeed(recorded(index=short)).buzz("stock", "AAPL")
    assert out["latest"]["date"] == DAYS[-1] and out["latest"]["mood"] is None


def test_counts_survive_an_asset_that_has_no_mood_data():
    out = AssetFeed(recorded(index=422)).buzz("stock", "AAPL")
    assert [d["mentions"] for d in out["days"]] == MENTIONS
    assert all(d["mood"] is None for d in out["days"])
    assert "no mood data" in out["note"]


@pytest.mark.parametrize("status,message", [(401, "key was not accepted"), (403, "key was not accepted"),
                                            (429, "request limit"), (422, "no data"),
                                            (500, "request failed")])
def test_http_errors_say_why(status, message):
    with pytest.raises(ProviderError, match=message):
        AssetFeed(recorded(mentions=status)).buzz("stock", "AAPL")


def test_a_failing_mood_call_is_not_hidden():
    with pytest.raises(ProviderError, match="request limit"):
        AssetFeed(recorded(index=429)).buzz("stock", "AAPL")


def test_without_a_key_nothing_is_sent(monkeypatch):
    monkeypatch.delenv("ASSETFEED_API_KEY")
    calls = []
    with pytest.raises(ProviderError, match="ASSETFEED_API_KEY"):
        AssetFeed(recorded(calls=calls)).buzz("stock", "AAPL")
    assert calls == []


@pytest.mark.parametrize("asset_class,identifier", [("bond", "US10Y"), (None, "AAPL"), ("stock", ""),
                                                    ("stock", "AAPL&days=365"), ("stock", 5)])
def test_bad_arguments_are_refused_before_any_request(asset_class, identifier):
    calls = []
    with pytest.raises(ProviderError):
        AssetFeed(recorded(calls=calls)).buzz(asset_class, identifier)
    assert calls == []


@pytest.mark.parametrize("bad", ["<html>oops</html>", "[]", '{"success": false}',
                                 '{"success": true, "data": {"series": []}}',
                                 '{"success": true, "data": {"series": [{"date": "soon", "value": 1}]}}'])
def test_an_unexpected_response_is_an_error_and_is_not_echoed(bad):
    with pytest.raises(ProviderError, match="no data") as e:
        AssetFeed(recorded(mentions=bad)).buzz("stock", "AAPL")
    assert "oops" not in str(e.value)


def test_remote_text_and_odd_values_are_cleaned():
    odd = body("mentions", [float("nan"), True, "12", -1, 35, 140, 150], name="Apple\n\x1b" + "x" * 500)
    out = AssetFeed(recorded(mentions=odd)).buzz("stock", "AAPL")
    assert [d["mentions"] for d in out["days"]] == [None, None, None, None, 35, 140, 150]
    assert len(out["name"]) <= 80 and out["name"].isprintable()


def test_the_real_request_does_not_forward_the_key_on_redirect(monkeypatch):
    seen = []

    class Reply(io.BytesIO):
        def __enter__(self):
            return self

    def urlopen(req, timeout):
        seen.append(req)
        kind = "mentions" if "kind=mentions" in req.full_url else "index"
        return Reply(body(kind, MENTIONS).encode())

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    AssetFeed().buzz("stock", "AAPL")
    for req in seen:
        assert req.unredirected_hdrs["Authorization"] == "Bearer test-key"
        assert "Authorization" not in req.headers


def call(server, args):
    return server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                          "params": {"name": "get_crowd_buzz", "arguments": args}})["result"]


def test_tool_is_listed_and_returns_data_that_is_not_marked_stale():
    assert "get_crowd_buzz" in {t["name"] for t in TOOLS}
    server = Server(router=Router({"assetfeed": AssetFeed(recorded())}), ledger=object())
    result = call(server, {"asset_class": "stock", "identifier": "AAPL"})
    assert result["isError"] is False
    data = result["structuredContent"]
    assert data["stale"] is False and data["data_label"] and data["as_of"] == DAYS[-1]
    assert call(server, {"asset_class": "stock"})["isError"] is True


def test_offline_fixtures_mode_never_goes_to_the_network(monkeypatch, tmp_path):
    path = tmp_path / "fx.json"
    path.write_text("{}", encoding="utf-8")
    monkeypatch.setenv("MONEY_ATLAS_FIXTURES", str(path))
    server = Server(router=Router(), ledger=object())
    result = call(server, {"asset_class": "stock", "identifier": "AAPL"})
    assert result["isError"] is True and "fixtures" in result["content"][0]["text"]


@pytest.mark.parametrize("asset_class,typed,sent", [("crypto", "bitcoin", "BTC"),
                                                    ("commodity", "GOLD", "gold"),
                                                    ("forex", "eur/usd", "EUR-USD")])
def test_the_chart_is_asked_for_by_the_identifier_the_api_knows(asset_class, typed, sent):
    calls = []
    chart = recorded(calls=calls)

    def fetch(url, headers):
        if "/get_crypto_details?" in url:
            calls.append((url, headers))
            return json.dumps({"success": True, "data": {"symbol": "BTC", "name": "Bitcoin"}})
        return chart(url, headers)

    AssetFeed(fetch).buzz(asset_class, typed)
    queries = [urllib.parse.parse_qs(urllib.parse.urlsplit(u).query) for u, _ in calls]
    lookup = [["bitcoin"]] if asset_class == "crypto" else []
    assert [q["identifier"] for q in queries] == lookup + [[sent], [sent]]


@pytest.mark.parametrize("bad", ["1" + "0" * 400, "1e999", "NaN", "-1", "5000000000", '"12"', "true"])
def test_a_number_that_cannot_be_a_reading_is_null(bad):
    def fetch(url, headers):
        kind = "mentions" if "kind=mentions" in url else "index"
        values = MENTIONS if kind == "mentions" else MOOD
        return body(kind, values[:6] + ["BAD"]).replace('"BAD"', bad)

    latest = AssetFeed(fetch).buzz("stock", "AAPL")["latest"]
    assert latest["mentions"] is None and latest["mood"] is None


def test_a_mood_above_the_scale_is_null():
    out = AssetFeed(recorded(index=body("index", [101] * 7))).buzz("stock", "AAPL")
    assert all(d["mood"] is None for d in out["days"])


def test_a_day_dated_in_the_future_is_not_reported_as_the_latest():
    later = body("mentions", MENTIONS + [999], DAYS + ["9999-12-31"])
    out = AssetFeed(recorded(mentions=later)).buzz("stock", "AAPL")
    assert out["as_of"] == DAYS[-1]
