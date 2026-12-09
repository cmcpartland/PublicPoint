"""Run: python3 tools/data/test_fetch.py"""
import json
import os
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).parent))
import requests
import build_pois
from build_pois import fetch, overpass_elements, overpass_problem

A, B = "https://a.example/api", "https://b.example/api"


def response(status=200, body=None):
    r = requests.Response()
    r.status_code = status
    r._content = json.dumps(body if body is not None else {}).encode()
    return r


def text_response(text="<html>bad gateway</html>"):
    r = requests.Response()
    r.status_code = 200
    r._content = text.encode()
    return r


def run(side_effect, urls, clock=None, check=None):
    with mock.patch("requests.request", side_effect=side_effect) as req, mock.patch("time.sleep") as sleep:
        with mock.patch("time.monotonic", side_effect=clock) if clock else mock.patch("time.monotonic", return_value=0):
            try:
                result = fetch(urls, {"data": "x"}, check)
            except Exception as e:
                result = e
    return result, req, sleep


# connection error, then success from the second URL
result, req, sleep = run([requests.ConnectionError("unreachable"), response(body={"elements": [1]})], [A, B])
assert result == {"elements": [1]}, result
assert [c.args[1] for c in req.call_args_list] == [A, B]
assert req.call_args.kwargs["timeout"] == (15, 180)
assert sleep.call_count == 1

# a single URL string is retried on itself; 504 then a timeout then success
result, req, _ = run([response(504), requests.Timeout(), response(body={"ok": 1})], A)
assert result == {"ok": 1} and [c.args[1] for c in req.call_args_list] == [A, A, A]

# rotation wraps around
_, req, _ = run([requests.ConnectionError()] * 2 + [response(body={})], [A, B])
assert [c.args[1] for c in req.call_args_list] == [A, B, A]

# timeouts beyond the budget are re-raised
ticks = iter([0, 10_000])
result, req, sleep = run([requests.ConnectTimeout("slow")] * 3, [A, B], clock=lambda: next(ticks))
assert isinstance(result, requests.Timeout), result
assert req.call_count == 1 and sleep.call_count == 0

# non-retryable status raises immediately
result, req, sleep = run([response(400)], [A, B])
assert isinstance(result, requests.HTTPError) and req.call_count == 1 and sleep.call_count == 0


# a 200 that isn't JSON is retried on the next URL
result, req, sleep = run([text_response(), response(body={"ok": 1})], [A, B])
assert result == {"ok": 1} and [c.args[1] for c in req.call_args_list] == [A, B] and sleep.call_count == 1

# invalid JSON beyond the budget raises a RequestException
ticks = iter([0, 10_000])
result, req, sleep = run([text_response()] * 3, [A, B], clock=lambda: next(ticks))
assert isinstance(result, requests.RequestException) and "invalid JSON" in str(result), result
assert req.call_count == 1 and sleep.call_count == 0

# check rejects a stale answer, the next URL's fresh one is accepted
result, req, _ = run(
    [response(body={"v": "old"}), response(body={"v": "new"})], [A, B], check=lambda j: "stale" if j["v"] == "old" else None
)
assert result == {"v": "new"} and [c.args[1] for c in req.call_args_list] == [A, B]

# check rejecting beyond the budget raises with its problem
ticks = iter([0, 10_000])
result, req, _ = run([response(body={"v": "old"})] * 3, [A, B], clock=lambda: next(ticks), check=lambda j: "stale data")
assert isinstance(result, requests.RequestException) and "stale data" in str(result), result

# overpass_problem
now = datetime.now(timezone.utc)
stamp = lambda d: (now - timedelta(days=d)).strftime("%Y-%m-%dT%H:%M:%SZ")
op = lambda ts, **kw: {"elements": [{"id": 1}], "osm3s": {"timestamp_osm_base": ts} if ts else {}, **kw}
assert overpass_problem(op(stamp(0))) is None
assert "stale data from" in overpass_problem(op(stamp(30)))
assert "timestamp" in overpass_problem(op(None)) and "timestamp" in overpass_problem(op("garbage"))
assert overpass_problem({"elements": []}) == "no elements"
assert overpass_problem(op(stamp(0), remark="runtime error")) == "runtime error"


def elements_for(out, fetch_result, live):
    """Runs overpass_elements with a mocked Overpass fetch (answers run through its check) and live download."""
    results = iter(fetch_result) if isinstance(fetch_result, list) else None

    def fake_fetch(urls, data=None, check=None):
        if results is None:
            raise fetch_result
        body = next(results)
        problem = check(body) if check else None
        if problem:
            raise requests.RequestException(problem)
        return body

    with mock.patch.object(build_pois, "fetch", side_effect=fake_fetch), mock.patch(
        "requests.get", side_effect=live
    ), mock.patch.dict(os.environ, {"LIVE_OSM_ELEMENTS_URL": "https://live.example/osm-elements.json"}):
        try:
            return overpass_elements(out)
        except SystemExit as e:
            return e


with tempfile.TemporaryDirectory() as tmp:
    FRESH = stamp(0)
    out = Path(tmp) / "site" / "pois.geojson"
    saved = out.with_name("osm-elements.json")

    # success writes elements and the timestamp
    got = elements_for(out, [{"osm3s": {"timestamp_osm_base": FRESH}, "elements": [{"id": 1}]}], [])
    assert got == [{"id": 1}]
    assert json.loads(saved.read_text()) == {"timestamp": FRESH, "elements": [{"id": 1}]}

    # Overpass down: reuse the live elements, warn, re-write them
    saved.unlink()
    live = response(body={"timestamp": "T0", "elements": [{"id": 9}]})
    with mock.patch("build_pois.warn") as warn:
        got = elements_for(out, requests.ConnectionError("down"), [live])
    assert got == [{"id": 9}]
    assert json.loads(saved.read_text()) == {"timestamp": "T0", "elements": [{"id": 9}]}
    assert warn.call_count == 1 and "T0" in warn.call_args.args[0] and "reused" in warn.call_args.args[0]

    # empty answer or a remark: same fallback
    for body, text in [({"elements": []}, "no elements"), ({"elements": [{"id": 1}], "osm3s": {"timestamp_osm_base": FRESH}, "remark": "runtime error: timed out"}, "timed out"), (op(stamp(30)), "stale data")]:
        saved.unlink()
        with mock.patch("build_pois.warn") as warn:
            got = elements_for(out, [body], [response(body={"timestamp": "T0", "elements": [{"id": 9}]})])
        assert got == [{"id": 9}], got
        assert warn.call_count == 1 and text in warn.call_args.args[0] and "reused" in warn.call_args.args[0]

    # empty answer and live download failing: exits
    saved.unlink()
    got = elements_for(out, [{"elements": []}], [response(404)])
    assert isinstance(got, SystemExit) and "no earlier elements" in str(got) and "no elements" in str(got), got
    assert not saved.exists()

    # both down: exits with an error
    saved.unlink(missing_ok=True)
    got = elements_for(out, requests.ConnectionError("down"), [response(404)])
    assert isinstance(got, SystemExit) and "no earlier elements" in str(got), got
    assert not saved.exists()

print("ok")
