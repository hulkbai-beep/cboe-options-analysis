"""double_check.py: one expiry on the newest finished session, Barchart's quotes against Massive's trades. The prices are
Black-76 prices of one volatility, so the forward, the IV and the expected move that must come out are known."""
import json
import math
from datetime import date, datetime

import pytest

import chain as CH
import config as C
import double_check as D
import fetch
import massive_client as MC

SESSION, EXPIRY = date(2026, 11, 24), date(2026, 11, 27)         # the Friday after Thanksgiving closes at 13:00
NOW = datetime(2026, 11, 25, 2, 0, tzinfo=CH.NY)                 # the night after the session
SPOT, SIGMA = 100.0, 0.40
T = (CH.close_dt(EXPIRY) - CH.close_dt(SESSION)).total_seconds() / C.YEAR_SECONDS
STRIKES = (96.0, 98.0, 99.0, 101.0, 102.0, 104.0)


def price(side: str, k: float, stock: float = SPOT) -> float:
    return D.option_price(stock, k, SIGMA, T, side)


def ms(hour: int, minute: int, day: date = SESSION) -> int:
    return int(datetime(day.year, day.month, day.day, hour, minute, tzinfo=CH.NY).timestamp() * 1000)


class Massive:
    """Massive's bars: the stock trades at 99.80 in the last minutes and closes at 100 in the auction; every option trades
    at its price for that stock price. `wrong` maps an option to a factor on its price, `quiet` options trade only at noon."""

    def __init__(self, wrong=None, quiet=(), refuse=None):
        self.wrong, self.quiet, self.refuse, self.asked = wrong or {}, set(quiet), refuse, []

    def results(self, path, **params):
        self.asked.append(path)
        if self.refuse:
            raise self.refuse
        if path == D.CONTRACTS:
            assert params["expiration_date"] == EXPIRY.isoformat() and params["underlying_ticker"] == "ACME"
            return [{"strike_price": k} for k in STRIKES for _ in "CP"]
        ticker, day = path.split("/")[4], path.split("/")[-1]
        assert day == SESSION.isoformat()
        if "/1/day/" in path:
            return [{"t": ms(0, 0), "vw": 99.0, "c": SPOT, "v": 1e6}]
        if ticker == "ACME":
            return [{"t": ms(12, 0), "vw": 95.0, "v": 1000}, {"t": ms(15, 50), "vw": 99.8, "v": 1000},
                    {"t": ms(15, 59), "vw": 99.8, "v": 1000}, {"t": ms(16, 0), "vw": SPOT, "v": 5000}]
        side, k = ticker[-9], int(ticker[-8:]) / 1000
        late = price(side, k, 99.8) * self.wrong.get((side, k), 1.0)
        noon = {"t": ms(12, 0), "vw": price(side, k, 95.0), "v": 500}
        return [noon] if (side, k) in self.quiet else [noon, {"t": ms(15, 50), "vw": late, "v": 30},
                                                       {"t": ms(15, 59), "vw": late, "v": 10}]


def quotes(**wrong) -> dict:
    """Barchart's table: a 2-cent spread around the closing prices; wrong={"C99": 9.9} replaces a mid (a misread digit)."""
    out = {}
    for side in "CP":
        for k in STRIKES:
            mid = wrong.get(f"{side}{k:g}", price(side, k))
            out[side, k] = {"bid": mid - 0.01, "ask": mid + 0.01, "iv": SIGMA, "volume": 10.0, "open_interest": 20.0,
                            "delta": D.delta_of(SPOT, k, SIGMA, T, side)}
    return out


def run(q=None, strikes=(), massive=None, **kw):
    return D.run("ACME", EXPIRY, q, strikes, massive=massive or Massive(), now=NOW, spot=kw.pop("spot", SPOT), **kw)


def by_name(m) -> dict:
    return {f"{r['strike']:g}{r['type']}": r for r in m["contracts"]}


def assert_expected_move(m, tol=0.004):
    em = m["expected_move"]
    assert em["available"] and em["atm_strike"] in (99.0, 101.0)
    assert em["forward"] == pytest.approx(SPOT, abs=0.02) and em["atm_iv"] == pytest.approx(SIGMA, abs=tol)
    move = SIGMA * math.sqrt(T)
    assert em["range_1sd"] == pytest.approx([SPOT * (1 - move), SPOT * (1 + move)], abs=0.05)


# ---------------------------------------------------------------------------- the two sources
def test_quotes_checked_against_trades():
    massive = Massive()
    m = run(quotes(), {("C", 104.0)}, massive)
    assert (m["status"], m["agree"], m["differ"]) == ("double-checked", ["99C", "101C", "104C", "99P", "101P"], [])
    assert_expected_move(m)
    assert m["session"] == SESSION and m["dte"] == 3 and m["massive_reason"] is None
    rows = by_name(m)
    assert len(rows) == 12 and rows["104C"]["option"] == "ACME261127C00104000"
    r = rows["101C"]                       # the trades happened at 99.80: moved to the close they meet the quote again
    assert r["trades"]["vwap"] == pytest.approx(price("C", 101.0, 99.8)) and r["trades"]["volume"] == 40
    assert r["trades"]["stock"] == pytest.approx(99.8)
    assert r["trades"]["at_close"] == pytest.approx(r["price"], abs=0.01) and r["price"] == pytest.approx(price("C", 101.0))
    assert r["p_itm"] + rows["101P"]["p_itm"] == pytest.approx(1.0, abs=1e-6) and 0.3 < r["p_itm"] < 0.5
    assert rows["96P"]["check"] is None and rows["96P"]["p_itm"] < 0.2       # not asked for: Barchart's numbers only
    assert len(massive.asked) == 6                                             # the stock and the five contracts
    assert massive.asked[1:3] == [D.BARS.format(ticker=f"O:ACME261127{s}", unit="minute", day=SESSION)
                                  for s in ("C00099000", "C00101000")]        # nearest strikes first


def test_a_contract_that_differs():
    m = run(quotes(C104=price("C", 104.0) + 0.5), {("C", 104.0)})
    assert (m["status"], m["differ"]) == ("double-checked", ["104C"])          # one of five, not at the money
    m = run(quotes(C99=price("C", 99.0) + 0.5))
    assert (m["status"], m["differ"]) == ("sources differ", ["99C"]) or m["expected_move"]["atm_strike"] != 99.0
    m = run(quotes(), massive=Massive(wrong={(s, k): 1.5 for s in "CP" for k in (99.0, 101.0)}))
    assert m["status"] == "sources differ" and len(m["differ"]) == 4


def test_massive_alone():
    massive = Massive()
    m = run(None, {("C", 104.0)}, massive)
    assert m["status"] == "one source: Massive" and not m["agree"] and not m["differ"]
    assert_expected_move(m, tol=0.01)
    r = by_name(m)["104C"]
    assert r["bid"] is None and r["price"] == pytest.approx(price("C", 104.0), abs=0.01)
    assert r["iv"] == pytest.approx(SIGMA, abs=0.02) and len(m["contracts"]) == 5
    assert massive.asked[0] == D.CONTRACTS and len(massive.asked) == 7


def test_barchart_alone_before_midnight():
    evening = datetime(2026, 11, 24, 19, 0, tzinfo=CH.NY)
    refuse = MC.RestrictedEndpoint("not included in your plan (today's data before end of day)")
    massive = Massive(refuse=refuse)
    m = D.run("ACME", EXPIRY, quotes(), massive=massive, now=evening, spot=SPOT)
    assert m["status"] == "one source: Barchart" and "after midnight New York" in m["massive_reason"]
    assert_expected_move(m)
    assert len(massive.asked) == 1                                             # one refusal is enough
    with pytest.raises(D.NoData, match="after midnight New York"):
        D.run("ACME", EXPIRY, massive=Massive(refuse=refuse), now=evening, spot=SPOT)


def test_without_trades_near_the_close():
    m = run(quotes(), {("C", 104.0)}, Massive(quiet=[("C", 104.0)]))
    r = by_name(m)["104C"]
    assert r["check"] == "no_trades" and r["trades"] is None and r["price"] is not None and m["status"] == "double-checked"
    m = run(None, {("C", 104.0)}, Massive(quiet=[("C", 104.0)]))
    assert by_name(m)["104C"]["price"] is None and m["expected_move"]["available"]
    with pytest.raises(D.NoData, match="no trades of these contracts in the last 15 minutes"):
        run(None, massive=Massive(quiet=[(s, k) for s in "CP" for k in STRIKES]))


# ---------------------------------------------------------------------------- inputs
def test_the_closing_price(monkeypatch):
    class Fmp:
        rows = [{"date": SESSION.isoformat(), "close": 101.5}]

        def get(self, endpoint, **params):
            assert endpoint == fetch.FULL and params == {"symbol": "ACME", "from": "2026-11-24", "to": "2026-11-24"}
            return self.rows
    monkeypatch.setattr(fetch, "make_fmp", lambda: (Fmp(), None))
    m = run(quotes(), spot=None)
    assert (m["spot"], m["spot_source"]) == (101.5, "FMP")
    Fmp.rows = []                                                                # not posted yet: Massive's day bar
    m = run(quotes(), spot=None)
    assert (m["spot"], m["spot_source"]) == (SPOT, "Massive")
    monkeypatch.setattr(fetch, "make_fmp", lambda: (None, "FMP not configured"))
    with pytest.raises(D.NoData, match="give it with --spot"):
        run(quotes(), spot=None, massive=Massive(refuse=MC.Unreachable("cannot reach api.massive.com")))


@pytest.mark.parametrize("ticker, expiry, session, why", [
    ("SPX", EXPIRY, None, "stocks and ETFs only"),
    ("ACME", EXPIRY, date(2026, 11, 25), "not a finished session; the last one is 2026-11-24"),
    ("ACME", EXPIRY, date(2026, 11, 22), "not a finished session"),
    ("ACME", SESSION, None, "have expired"),
])
def test_what_is_refused(ticker, expiry, session, why):
    with pytest.raises(D.NoData, match=why):
        D.run(ticker, expiry, quotes(), session=session, massive=Massive(), now=NOW, spot=SPOT)


def test_read_quotes():
    got = D.read_quotes("\ufeffType, Strike,Bid,Ask,Last,IV,Delta,Volume,Open_Interest\n"
                        "Call,105,2.10,2.20,2.15,41.50%,0.3125,1200,3400\nput,97.5,,1.95,,40.5,-0.2750,,\n")
    assert got == {("C", 105.0): {"bid": 2.1, "ask": 2.2, "iv": pytest.approx(0.415), "delta": 0.3125, "volume": 1200.0,
                                  "open_interest": 3400.0},
                   ("P", 97.5): {"bid": None, "ask": 1.95, "iv": pytest.approx(0.405), "delta": -0.275, "volume": None,
                                 "open_interest": None}}
    for bad, why in (("strike,bid\n1,2\n", "header line"), ("type,strike,bid,ask\ncall,65,n/a,1\n", "line 2"),
                     ("type,strike,bid,ask\nstraddle,65,1,1\n", "line 2.*type"), ("", "header line")):
        with pytest.raises(D.NoData, match=why):
            D.read_quotes(bad)


# ---------------------------------------------------------------------------- command line
def test_command_line(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(fetch, "make_massive", lambda: (Massive(), None))
    monkeypatch.setattr(CH, "last_closed_trading_day", lambda now=None: SESSION)
    table = tmp_path / "barchart.csv"
    table.write_text("type,strike,bid,ask,iv,delta\n" + "".join(
        f"{side},{k},{q['bid']:.3f},{q['ask']:.3f},{SIGMA:.2%},{q['delta']:.3f}\n" for (side, k), q in quotes().items()))
    args = ["ACME", "--expiration", str(EXPIRY), "--spot", "100", "--out", str(tmp_path / "out")]
    assert D.main([*args, "--quotes", str(table), "--strikes", "104c, 96P"]) == 0
    said = capsys.readouterr().out
    assert "on the close of 2026-11-24: double-checked (6 of 6 contracts agree)" in said and "104C" in said
    m = json.loads((tmp_path / "out" / f"double_check_{EXPIRY}.json").read_text(encoding="utf-8"))
    assert m["status"] == "double-checked" and m["session"] == "2026-11-24" and m["disclaimer"] == C.DISCLAIMER
    assert D.main([*args, "--quotes", str(tmp_path / "missing.csv")]) == 1
    assert "Cannot check ACME 2026-11-27" in capsys.readouterr().err
    with pytest.raises(SystemExit):
        D.main([*args, "--strikes", "105X"])
