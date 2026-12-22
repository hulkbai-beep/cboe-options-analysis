"""MarketDataClient (the end-of-day chains of MarketData.app) over a fake transport: which session is asked for, the cache
that saves credits, the errors that end a run, the token, and whole analyses that must equal those on CBOE's feed."""
import http.server
import json
import threading
import urllib.error
from datetime import date, datetime

import pytest

import analyze
import chain as CH
import chart
import config as C
import fetch
import history as H
import marketdata_client as MD
import market as MK
import quality as Q
import snapshot
import synth
from cboe_client import CboeClient
from conftest import NOW, SKILL, fakes_for, load_chain
from fakes import (FakeTransport, marketdata_chain, marketdata_client, marketdata_error, marketdata_headers,
                   marketdata_transport)

DAY = synth.AS_OF                                                  # Thursday 2026-11-05
EVENING = datetime(2026, 11, 6, 17, 0, tzinfo=CH.NY)             # Friday's session is closed but not released yet
NEWER_SESSION = ("a newer session (2026-11-06) has closed; MarketData.app releases its chain at 2026-11-09 09:30 New York: "
                 "every number here is from 2026-11-05")
UNSET = fetch.MassiveState(None)


def ny(*args) -> datetime:
    return datetime(*args, tzinfo=CH.NY)


def client(transport, cache_dir, now=EVENING, **kwargs) -> MD.MarketDataClient:
    kwargs.setdefault("sleep", lambda s: None)
    return MD.MarketDataClient(token="secret-token", cache_dir=cache_dir, urlopen=transport, now=now, **kwargs)


def days(transport) -> list[str]:
    """The sessions asked for, in order."""
    return [u.split("date=")[1][:10] for u in transport.urls()]


def as_of(payload) -> date:
    return CH.session_from_payload(payload)["as_of"]


# ---------------------------------------------------------------------------- the request and the format
def test_the_request_and_the_payload(synth_data, tmp_path):
    t = marketdata_transport(synth_data)
    c = client(t, tmp_path)
    p = c.get_chain("_SPX")
    url, headers = t.calls[-1]
    assert url == ("https://api.marketdata.app/v1/options/chain/SPX/?date=2026-11-05&expiration=all&columns="
                   + ",".join(MD.COLUMNS))
    assert headers["authorization"] == "Bearer secret-token" and "secret-token" not in "".join(t.urls())
    want, s = load_chain(synth_data, "SPX"), CH.session_from_payload(p)
    fields = list(MD.FIELDS.values())
    assert p["data"]["options"] == [{f: o[f] for f in fields} for o in want["data"]["options"]]
    assert (s["source"], s["as_of"], s["closed"], s["overnight_quotes"]) == ("marketdata", DAY, True, False)
    assert s["spot"] == synth.SPX_SPOT and s["feed_time"] == s["data_dt"] == CH.close_dt(DAY)
    assert s["prev_close"] is None and s["iv30_cboe"] is None         # MarketData.app gives neither
    assert c.fetch_info["_SPX"] == {"source": "network", "fetched_at": CH.iso(EVENING), "as_of": "2026-11-05"}


@pytest.mark.parametrize("columns, text", [
    ({"iv": None}, "no implied volatilities in MarketData.app's chain of SPY"),        # as for OEX, DJX and MRUT
    ({"underlyingPrice": None}, "no underlying price in MarketData.app's chain of SPY"),              # as for XEO
])
def test_a_chain_without_iv_or_price_says_so(synth_data, tmp_path, columns, text):
    payload = load_chain(synth_data, "SPY")
    n = len(payload["data"]["options"])
    t = FakeTransport({"chain/SPY/": [marketdata_chain(payload, **{k: [v] * n for k, v in columns.items()})]})
    with pytest.raises(MD.MarketDataError, match=text):
        client(t, tmp_path, now=NOW).get_chain("SPY")


@pytest.mark.parametrize("body", [b"<html>maintenance</html>", b'{"s": "ok"}', b"[]", b'{"optionSymbol": []}'])
def test_an_unexpected_answer_is_an_error_and_not_cached(tmp_path, body):
    t = FakeTransport({"chain/SPY/": [{"status": 200, "body": body}]})
    with pytest.raises(MD.MarketDataError, match="unexpected answer for SPY"):
        client(t, tmp_path, now=NOW).get_chain("SPY")
    assert not list(tmp_path.glob("SPY_*"))


# ---------------------------------------------------------------------------- which session
def test_the_plans_latest_session_is_found_once_and_remembered_until_the_next_release(synth_data, tmp_path):
    t = marketdata_transport(synth_data)
    c = client(t, tmp_path)
    assert as_of(c.get_chain("SPY")) == DAY and as_of(c.get_chain("ACME")) == DAY
    assert days(t) == ["2026-11-06", "2026-11-05", "2026-11-05"]                  # one refused request per run
    later = marketdata_transport(synth_data)
    client(later, tmp_path, now=ny(2026, 11, 9, 9, 29)).get_chain("QQQ")
    assert days(later) == ["2026-11-05"]                                          # known from the first run
    released = marketdata_transport(synth_data)
    client(released, tmp_path, now=ny(2026, 11, 9, 9, 30)).get_chain("IWM")
    assert days(released) == ["2026-11-06", "2026-11-05"]                         # Friday's chain is due: ask again


def test_a_plan_without_delay_gets_the_last_closed_session(synth_data, tmp_path):
    t = FakeTransport({"date=2026-11-05": [marketdata_chain(load_chain(synth_data, "SPY"))]})
    assert as_of(client(t, tmp_path, now=ny(2026, 11, 5, 16, 30)).get_chain("SPY")) == DAY
    assert days(t) == ["2026-11-05"]


def test_a_refusal_without_a_date_falls_back_to_the_last_released_session(synth_data, tmp_path):
    t = marketdata_transport(synth_data, {"date=2026-11-06": [marketdata_error(402, "Upgrade your plan.")]})
    assert as_of(client(t, tmp_path).get_chain("SPY")) == DAY and days(t) == ["2026-11-06", "2026-11-05"]
    # a session released long ago that the plan still refuses is an error
    t = FakeTransport({"chain/": [marketdata_error(402, "Upgrade your plan.")]})
    with pytest.raises(MD.MarketDataError, match=r"HTTP 402 for SPY \(session 2026-11-05\): Upgrade your plan\."):
        client(t, tmp_path / "b", now=ny(2026, 11, 6, 12, 0)).get_chain("SPY")
    assert days(t) == ["2026-11-05"]


def test_a_closure_the_calendar_does_not_know_is_stepped_over(synth_data, tmp_path):
    t = marketdata_transport(synth_data, {"date=2026-11-06": [marketdata_error(404, "Market closed on this date.")]})
    c = client(t, tmp_path, now=ny(2026, 11, 9, 12, 0))
    assert as_of(c.get_chain("SPY")) == DAY and as_of(c.get_chain("QQQ")) == DAY
    assert days(t) == ["2026-11-06", "2026-11-05", "2026-11-05"]


def test_only_a_few_sessions_are_tried(tmp_path):
    t = FakeTransport({"chain/": [marketdata_error(404, "Market closed on this date.")]})
    with pytest.raises(MD.MarketDataError, match="no session with a chain of SPY in 5 tries, back to 2026-10-30"):
        client(t, tmp_path).get_chain("SPY")
    assert len(t.calls) == C.MARKETDATA_MAX_STEPS


def test_an_unknown_symbol(synth_data, tmp_path):
    t = marketdata_transport(synth_data)
    c = client(t, tmp_path, now=NOW)
    sym = {"key": "ZZZZQ", "cboe": "ZZZZQ", "kind": "stock", "kind_source": "default"}
    with pytest.raises(CH.SymbolNotFound, match=r"no option chain for ZZZZQ \(session 2026-11-04\)"):
        fetch.get_chain_with_fallback(c, sym)
    # Thursday's chain is not released at 09:00 on Friday, so the day before is asked for too; "_ZZZZQ" is not tried:
    # it would be the same symbol
    assert days(t) == ["2026-11-05", "2026-11-04"]
    with pytest.raises(MD.NotFound, match="is not a US option symbol"):
        c.get_chain("NVDA/../../user")
    assert len(t.calls) == 2


# ---------------------------------------------------------------------------- cache and credits
def test_a_chain_is_downloaded_once(synth_data, tmp_path):
    t = marketdata_transport(synth_data)
    first = client(t, tmp_path)
    chain = first.get_chain("SPY")
    size = -(-len(chain["data"]["options"]) // 1000)
    assert first.credits == {"used": size, "remaining": 100, "limit": 100, "reset": "2026-11-09T09:30:00-05:00"}
    again = client(t, tmp_path)
    assert again.get_chain("SPY") == chain and len(t.calls) == 2
    assert again.stats == {"network_calls": 0, "cache_hits": 1} and again.credits["used"] == 0
    assert again.fetch_info["SPY"]["source"] == "cache"
    refresh = client(t, tmp_path, refresh=True)
    assert refresh.get_chain("SPY") == chain
    assert days(t)[2:] == ["2026-11-06"]                          # only asks which session is the latest: no credits
    assert client(t, tmp_path, use_cache=False).get_chain("SPY") == chain and len(t.calls) == 5


def test_only_the_latest_session_of_a_symbol_is_kept(synth_data, tmp_path):
    for name in ("SPY_2026-11-04.json.gz", "SPY_2026-11-09.json.gz", "SPYG_2026-11-04.json.gz"):
        (tmp_path / name).write_bytes(b"")
    client(marketdata_transport(synth_data), tmp_path).get_chain("SPY")
    assert sorted(p.name for p in tmp_path.iterdir()) == [
        "SPYG_2026-11-04.json.gz", "SPY_2026-11-05.json.gz", "SPY_2026-11-09.json.gz", "latest.json"]


def test_damaged_cache_files_are_replaced(synth_data, tmp_path):
    (tmp_path / "SPY_2026-11-05.json.gz").write_bytes(b"not gzip")
    (tmp_path / MD.LATEST_FILE).write_text("{", encoding="utf-8")
    t = marketdata_transport(synth_data)
    assert as_of(client(t, tmp_path).get_chain("SPY")) == DAY and days(t) == ["2026-11-06", "2026-11-05"]
    client(t, tmp_path).get_chain("SPY")
    assert len(t.calls) == 2


def test_an_unwritable_cache_does_not_stop_the_analysis(synth_data, tmp_path, capsys):
    (tmp_path / "file").write_text("", encoding="utf-8")
    c = client(marketdata_transport(synth_data), tmp_path / "file" / "cache")
    assert as_of(c.get_chain("SPY")) == DAY and "could not write the MarketData.app cache" in capsys.readouterr().err


# ---------------------------------------------------------------------------- errors that end the run
@pytest.mark.parametrize("step, text", [
    (marketdata_error(401, "Invalid token."), r"the token was rejected \(HTTP 401\)"),
    (marketdata_error(403, "Access denied. Only one device is permitted."),
     r"access refused \(HTTP 403\).* wait 5 minutes and run again.* Only one device is permitted\.$"),
    (marketdata_error(429, "Limit"),
     r"no credits left \(HTTP 429; the plan gives 100 a day\): new ones arrive at 2026-11-09 09:30 New York$"),
    ({"status": 429}, r"no credits left \(HTTP 429\): new ones arrive every day at 09:30 New York$"),
])
def test_later_requests_fail_at_once(tmp_path, step, text):
    t = FakeTransport({"chain/": [step]})
    c = client(t, tmp_path, now=NOW)
    for symbol in ("SPY", "QQQ"):
        with pytest.raises(MD.Unavailable, match=text):
            c.get_chain(symbol)
    assert len(t.calls) == 1


@pytest.mark.parametrize("step, last", [({"status": 503}, "HTTP 503"),
                                        (urllib.error.URLError(TimeoutError("timed out")), "timed out")])
def test_temporary_failures_are_retried_and_then_end_the_run(tmp_path, step, last):
    waits = []
    t = FakeTransport({"chain/": [step]})
    c = client(t, tmp_path, now=NOW, sleep=waits.append)
    for _ in range(2):
        with pytest.raises(MD.Unavailable, match=f"no usable answer from api.marketdata.app after 3 tries: {last}"):
            c.get_chain("SPY")
    assert len(t.calls) == C.MARKETDATA_ATTEMPTS and waits == list(C.MARKETDATA_BACKOFF)


def test_one_temporary_failure_is_harmless(synth_data, tmp_path):
    t = FakeTransport({"chain/": [{"status": 502}, marketdata_chain(load_chain(synth_data, "SPY"))]})
    c = client(t, tmp_path, now=NOW)
    assert as_of(c.get_chain("SPY")) == DAY and c.stats["network_calls"] == 2


def test_other_errors_only_fail_their_own_request(synth_data, tmp_path):
    t = marketdata_transport(synth_data, {"chain/SPY/": [marketdata_error(500, "Internal error.")]})
    c = client(t, tmp_path, now=NOW)
    with pytest.raises(MD.MarketDataError, match=r"HTTP 500 for SPY \(session 2026-11-05\): Internal error\."):
        c.get_chain("SPY")
    assert as_of(c.get_chain("QQQ")) == DAY and len(t.calls) == 2


# ---------------------------------------------------------------------------- the token and the connection
def test_the_token_comes_from_the_environment(monkeypatch, tmp_path):
    assert isinstance(fetch.make_chain(), CboeClient)                        # without a token: CBOE
    with pytest.raises(MD.MarketDataError, match="MARKETDATA_TOKEN is not set"):
        MD.MarketDataClient()
    monkeypatch.setenv("OA_CACHE_DIR", str(tmp_path))
    monkeypatch.setenv("MARKETDATA", "second")
    assert fetch.make_chain().token == "second"
    monkeypatch.setenv("MARKETDATA_TOKEN", " Bearer first \n")              # pasted with the header's word
    c = fetch.make_chain(refresh=True, min_interval=0)
    assert isinstance(c, MD.MarketDataClient) and c.token == "first" and c.refresh and c.index.refresh
    assert c.cache_dir == tmp_path / "marketdata" and c.index.min_interval == 0
    monkeypatch.setenv("MARKETDATA_TOKEN", "\u201ctoken\u201d")
    with pytest.raises(MD.MarketDataError, match="cannot be sent") as e:
        fetch.make_chain()
    assert "token\u201d" not in str(e.value)


def test_the_token_never_appears(tmp_path, capsys):
    echo = marketdata_error(403, "secret-token was used elsewhere")
    with pytest.raises(MD.Unavailable, match=r"\*\*\* was used elsewhere") as e:
        client(FakeTransport({"chain/": [echo]}), tmp_path, now=NOW).get_chain("SPY")
    with pytest.raises(MD.MarketDataError, match=r"\*\*\* is odd") as e2:
        client(FakeTransport({"chain/": [marketdata_error(400, "secret-token is odd")]}), tmp_path, now=NOW).get_chain("SPY")
    out = capsys.readouterr()
    assert "secret-token" not in f"{e.value}{e2.value}{out.out}{out.err}"


def test_redirects_are_not_followed(monkeypatch, tmp_path):
    """A local server answers with a redirect: the token must not go to the new address."""
    seen = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append(self.path)
            self.send_response(302)
            self.send_header("Location", "/elsewhere")
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *args):
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setattr(C, "MARKETDATA_BASE", f"http://127.0.0.1:{server.server_address[1]}")
    monkeypatch.setenv("no_proxy", "127.0.0.1")
    try:
        with pytest.raises(MD.MarketDataError, match="HTTP 302 for SPY"):
            MD.MarketDataClient(token="secret-token", cache_dir=tmp_path, now=NOW).get_chain("SPY")
    finally:
        server.shutdown()
        server.server_close()
    assert len(seen) == 1 and seen[0].startswith("/v1/options/chain/SPY/")


def test_a_certificate_failure_names_the_reason_and_ends_the_run(tmp_path):
    import ssl
    t = FakeTransport({"chain/": [urllib.error.URLError(ssl.SSLCertVerificationError(1, "CERTIFICATE_VERIFY_FAILED"))]})
    c = client(t, tmp_path, now=NOW)
    for _ in range(2):
        with pytest.raises(MD.Unavailable, match="TLS certificate verification failed for api.marketdata.app"):
            c.get_chain("SPY")
    assert len(t.calls) == 1


# ---------------------------------------------------------------------------- whole analyses
def run(synth_data, tmp_path, key, **kwargs):
    c = marketdata_client(synth_data, tmp_path / "cache", EVENING)
    _, fmp = fakes_for(synth_data)
    options = dict(client=c, fmp=fmp, now=EVENING, data_dir=tmp_path / "history", massive=UNSET, **kwargs)
    return (analyze.run_market(**options) if key == "MARKET" else analyze.run_analysis(key, **options)), c


def without(block, *names):
    """A copy of a metrics block without the given keys (at any depth)."""
    if isinstance(block, dict):
        return {k: without(v, *names) for k, v in block.items() if k not in names}
    return [without(v, *names) for v in block] if isinstance(block, list) else block


@pytest.mark.parametrize("key", ["ACME", "SPY", "SPX"])
def test_a_ticker_analysis_equals_the_one_on_cboes_feed(synth_data, synth_run, tmp_path, key):
    (m, chart_data), c = run(synth_data, tmp_path, key)
    want = synth_run(key)[0]
    for name in ("market_context", "expected_move", "term_structure", "skew", "earnings", "positioning", "gamma",
                 "strategies"):
        assert m[name] == want[name], name
    assert without(m["flow"], "last_trade_time") == without(want["flow"], "last_trade_time")
    assert without(m["volatility"], "iv30_cboe") == without(want["volatility"], "iv30_cboe")
    warnings = [w for w in want["data_quality"]["warnings"] if not w.startswith("CBOE iv30")]
    assert m["meta"]["errors"] == [] and m["data_quality"]["warnings"] == warnings + [NEWER_SESSION]
    snap = m["snapshot"]
    assert snap["iv30_cboe"] is None and snap["chain"] == want["snapshot"]["chain"]
    assert snap["change_pct"] == pytest.approx(snap["spot"] / snap["prev_close"] - 1, abs=1e-5)     # from FMP's bars
    assert m["data_source"] == "MarketData.app end-of-day chains + FMP stable API (official)"
    assert m["quote_time"] == "2026-11-05T16:00:00-05:00"
    dq = m["data_quality"]
    assert dq["delay_note"] == C.DELAY_NOTES["marketdata"] and not dq["stale"]["is_stale"]
    con = m["meta"]["connection"]
    assert con["marketdata"] == {"source": "MarketData.app end-of-day chains", "base": "https://api.marketdata.app",
                                 "calls": len(c._urlopen.calls), "credits": c.credits}
    assert m["meta"]["network_calls"] == sum(v["calls"] for v in con.values() if v)
    assert (chart_data["meta"]["feed"], chart_data["meta"]["chain_connection"]) == ("marketdata", con["marketdata"])
    assert H.chain_path(tmp_path / "history", key, DAY).is_file() and m["history"]["saved_this_run"]


def test_the_market_view_equals_the_one_on_cboes_feed(synth_data, synth_run, tmp_path):
    (m, chart_data), c = run(synth_data, tmp_path, "MARKET")
    want = synth_run("MARKET")[0]
    for name in ("term_structure", "skew_board", "gamma_board", "expected_moves", "positioning", "realized",
                 "thermometer"):
        assert m[name] == want[name], name
    assert without(m["vix"], "prev_close", "change_pct") == without(want["vix"], "prev_close", "change_pct")
    history = {r["date"]: r["close"] for r in c.index.get_index_history("VIX")}
    before = history[CH.prev_trading_day(DAY)]
    assert m["vix"]["prev_close"] == pytest.approx(before, rel=1e-5)               # from CBOE's VIX history
    assert m["vix"]["change_pct"] == pytest.approx(synth.VIX_SPOT / before - 1, abs=1e-5)
    assert m["data_quality"]["delay_note"] == C.DELAY_NOTES["marketdata"]
    assert m["data_quality"]["stale"] == {"is_stale": False, "business_days_behind": 0}
    assert m["data_quality"]["newer_session"] == {"session": "2026-11-06", "released_at": "2026-11-09T09:30:00-05:00"}
    assert [w for w in m["data_quality"]["warnings"] if "newer session" in w] == [NEWER_SESSION]      # once, not per member
    assert m["history"]["saved_this_run"] == ["SPX", "SPY", "QQQ", "IWM", "VIX"] and chart_data["meta"]["feed"] == "marketdata"


@pytest.mark.parametrize("as_of, now, source, missing", [
    (DAY, NOW, "marketdata", None),                                               # Friday 09:00: nothing newer has closed
    (DAY, ny(2026, 11, 6, 16, 14), "marketdata", None),
    (DAY, ny(2026, 11, 6, 16, 15), "marketdata", "2026-11-06"),
    (DAY, ny(2026, 11, 9, 9, 29), "marketdata", "2026-11-06"),                   # over the weekend, until the release
    (DAY, ny(2026, 11, 9, 9, 30), "marketdata", None),
    (date(2026, 11, 6), ny(2026, 11, 8, 12, 0), "marketdata", None),
    (DAY, EVENING, "cboe", None),
])
def test_a_finished_session_that_is_not_released_yet(as_of, now, source, missing):
    dq = {}
    Q.newer_session(dq, as_of, source, now)
    got = dq["newer_session"]
    assert (got and str(got["session"])) == missing and len(dq.get("warnings", [])) == bool(missing)


def test_cboe_runs_say_so(synth_run):
    m, chart_data = synth_run("SPY")
    assert m["meta"]["connection"]["marketdata"] is None and m["data_quality"]["delay_note"] == C.DELAY_NOTES["cboe"]
    assert (chart_data["meta"]["feed"], chart_data["meta"]["chain_connection"]) == ("cboe", None)


def test_no_price_change_from_the_proxy_of_ndx(synth_data, tmp_path):
    (m, _), _ = run(synth_data, tmp_path, "NDX")
    assert m["volatility"]["realized"]["source"] == C.NDX_PROXY                    # QQQ stands in for the closes ...
    assert m["snapshot"]["prev_close"] is None and m["snapshot"]["change_pct"] is None    # ... not for NDX's change


def test_the_vix_change_needs_the_day_before(synth_data):
    rows = [{"date": date(2026, 11, 3), "close": 20.0}, {"date": DAY, "close": 18.5}]
    session = CH.session_from_payload(MD.to_cboe(marketdata_chain(load_chain(synth_data, "VIX"))["body"], "_VIX"))
    assert MK.vix_block(session, rows, None, None, DAY)["change_pct"] is None      # 2026-11-04 is missing
    rows.insert(1, {"date": date(2026, 11, 4), "close": 20.0})
    assert MK.vix_block(session, rows, None, None, DAY)["change_pct"] == pytest.approx(-0.075)


# ---------------------------------------------------------------------------- snapshot.py
def test_snapshot(synth_data, tmp_path):
    root = tmp_path / "store"
    c = marketdata_client(synth_data, tmp_path / "cache", EVENING)
    args = ["SPY", "VIX", "ZZZZQ", "--raw", "--data-dir", str(root)]
    assert snapshot.main(args, cboe=c, fmp=fetch.FmpState(None), massive=UNSET) == 1          # ZZZZQ failed
    log = (root / "logs" / "snapshot.log").read_text(encoding="utf-8")
    assert "SPY: 2026-11-05 saved" in log and "ZZZZQ: no option chain on MarketData.app (check the symbol)" in log
    assert f"MarketData.app: {c.credits['used']} credits used, 100 left today" in log
    assert H.read_summary(root, "SPY")["trade_date"].tolist() == [DAY] and H.chain_path(root, "VIX", DAY).is_file()
    raw = json.loads(MD.gzip.decompress((root / "raw" / "2026-11-05" / "SPY.json.gz").read_bytes()))
    assert set(raw) == set(MD.COLUMNS)


def test_snapshot_with_a_token_that_cannot_be_sent(monkeypatch, tmp_path):
    monkeypatch.setenv("MARKETDATA_TOKEN", "\u201ctoken\u201d")
    assert snapshot.main(["SPY", "--data-dir", str(tmp_path)], fmp=fetch.FmpState(None), massive=UNSET) == 1
    assert "MarketData.app: MARKETDATA_TOKEN contains characters" in (tmp_path / "logs" / "snapshot.log").read_text(
        encoding="utf-8")


# ---------------------------------------------------------------------------- messages of the command line and the page
def test_error_messages_name_the_source(monkeypatch, tmp_path, capsys):
    import sys
    sys.path.insert(0, str(SKILL / "ui"))
    import server
    monkeypatch.setenv("MARKETDATA", "secret-token")
    monkeypatch.setattr(analyze, "_clients", lambda *a: (client(t, tmp_path, now=NOW), fetch.FmpState(None), UNSET))
    t = FakeTransport({"chain/": [marketdata_error(429)]})
    assert analyze.main(["SPY"]) == 1
    err = capsys.readouterr().err
    assert err.startswith("MarketData.app error: no credits left (HTTP 429;")
    assert "Run `python scripts/marketdata_client.py check SPY` to test the connection." in err
    assert server._error(MD.Unavailable("secret-token")) == (502, {"error": "MarketData.app error: ***"})
    assert server._error(MD.NotFound("no option chain for ZZZZQ")) == (
        404, {"error": "No option chain on MarketData.app: no option chain for ZZZZQ"})


def test_the_summary_shows_the_credits(synth_data, tmp_path):
    (m, _), c = run(synth_data, tmp_path, "SPY", market_context=False)
    assert f"credits      : {c.credits['used']} of MarketData.app used, 100 of 100 left today" in analyze.summary(
        m, {"metrics": "m", "chart": "c"})


@pytest.fixture
def cli(synth_data, tmp_path, monkeypatch):
    """marketdata_client.main() with a fake transport answering account and chain requests."""
    script = {"/user/": [{"status": 200, "body": b"{}", "headers": marketdata_headers(0, 97)}]}
    t = marketdata_transport(synth_data, script)
    monkeypatch.setenv("OA_CACHE_DIR", str(tmp_path))
    monkeypatch.setenv("MARKETDATA_TOKEN", "secret-token")
    monkeypatch.setattr(MD, "build_opener", lambda context: type("Opener", (), {"open": staticmethod(t)}))
    monkeypatch.setattr(CH, "last_closed_trading_day", lambda now: DAY)
    return t


def test_check(cli, tmp_path, capsys):
    assert MD.main(["check", "spx"]) == 0
    out = capsys.readouterr().out
    assert "token           accepted" in out and "97 of 100 left; new ones at 2026-11-09 09:30 New York" in out
    assert "latest session  2026-11-05: quotes of 16:00 New York, underlying 7,353.73" in out and out.endswith("OK\n")
    assert not (tmp_path / "marketdata").exists() and "secret-token" not in out
    cli.script["/user/"] = [marketdata_error(401, "Invalid token.")]
    assert MD.main(["check"]) == 1 and "error           the token was rejected" in capsys.readouterr().out
    assert MD.main(["check", "SHOP.TO"]) == 1 and MD.main(["check", "A", "B"]) == 2 and MD.main([]) == 2


def test_clear_cache(cli, tmp_path, capsys):
    (tmp_path / "marketdata").mkdir()
    (tmp_path / "marketdata" / "SPY_2026-11-05.json.gz").write_bytes(b"x")
    (tmp_path / "chains").mkdir()
    assert MD.main(["clear-cache"]) == 0
    assert [p.name for p in tmp_path.iterdir()] == ["chains"] and "Cleared" in capsys.readouterr().out


def test_chart_page_names_the_feed(synth_data, tmp_path):
    (_, chart_data), _ = run(synth_data, tmp_path, "SPY")
    page = chart.write_chart_html(chart_data, tmp_path / "chart.html").read_text(encoding="utf-8")
    assert '"feed":"marketdata"' in page and "End-of-day data" in page
