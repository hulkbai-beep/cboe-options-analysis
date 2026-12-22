#!/usr/bin/env python3
"""
One expiry of a stock or ETF on the newest finished session, while MarketData.app has not released that session yet:
Barchart's closing quotes, checked against the trades of Massive's free plan.

  python scripts/double_check.py TICKER --expiration YYYY-MM-DD [--quotes FILE] [--strikes 105C,95] [--session YYYY-MM-DD]
                                 [--spot PRICE] [--out DIR]

  --expiration  the expiry
  --quotes      Barchart's option table as CSV: type,strike,bid,ask,iv,delta,volume,open_interest (type call or put, iv in
                percent as shown, no thousands separators, an empty cell for a missing value; other columns are ignored).
                Without it the prices are Massive's alone: one source.
  --strikes     contracts to check besides the two strikes around the close: 105C, 95P, or 95 for both sides
  --session     the session of the quotes (default: the last finished one)
  --spot        the closing price of the stock (default: FMP's, else Massive's)
  --out         output folder (default ./oa-output/<TICKER>_<session>/)

For each checked contract Massive's trades of the last DOUBLE_CHECK_WINDOW_MIN minutes give a volume-weighted price, which
is moved to the stock's close with the contract's delta (the stock moved while they traded). It agrees when it lies inside
Barchart's bid and ask, give or take the tolerance. The status is "double-checked" when most contracts agree, among them
those of the ATM straddle, else "sources differ"; with one of the two missing it is "one source: ...". The forward, the ATM
straddle, its IV and the 1-sd range are computed as in surface.py. Writes double_check_<expiration>.json and prints the
same numbers.

Massive gives a session's trades after midnight New York, and 5 requests a minute: one for the stock, one per contract and,
without --quotes, one for the list of strikes. Exit codes: 0 done; 1 no usable data (the message says why); 2 bad arguments.
"""
from __future__ import annotations

import argparse
import csv
import json
import math
import re
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

import numpy as np
import pandas as pd

import analyze
import config as C
import chain as CH
import fetch
import fmp_client
import massive_client as MC
import surface as SF
from symbols import normalize, roots_for

SIDES = {"CALL": "C", "C": "C", "PUT": "P", "P": "P"}
STRIKE = re.compile(r"^(\d+(?:\.\d+)?)([CP]?)$")
BARS = "/v2/aggs/ticker/{ticker}/range/1/{unit}/{day}/{day}"
CONTRACTS = "/v3/reference/options/contracts"


class NoData(Exception):
    """The numbers cannot be computed; the message says why."""


# ---------------------------------------------------------------------------- Barchart's table
def read_quotes(text: str) -> dict[tuple[str, float], dict]:
    """{(type, strike): {bid, ask, iv, delta, volume, open_interest}} of the CSV; iv as a decimal, None when missing."""
    reader = csv.DictReader(text.lstrip("\ufeff").splitlines(), skipinitialspace=True)
    if not {"type", "strike", "bid", "ask"} <= {n.strip().lower() for n in reader.fieldnames or ()}:
        raise NoData("the quotes file needs a header line with at least type,strike,bid,ask")
    out = {}
    for n, row in enumerate(reader, 2):
        row = {k.strip().lower(): (v or "").strip().rstrip("%") for k, v in row.items() if k is not None}
        side = SIDES.get(row["type"].upper())
        try:
            num = {k: float(row[k]) if row.get(k) else None
                   for k in ("strike", "bid", "ask", "iv", "delta", "volume", "open_interest")}
        except ValueError as e:
            raise NoData(f"line {n} of the quotes file: {e}") from None
        if side is None or num["strike"] is None:
            raise NoData(f"line {n} of the quotes file needs a type (call or put) and a strike")
        if num["iv"] is not None:
            num["iv"] /= 100.0
        out[side, num.pop("strike")] = num
    return out


# ---------------------------------------------------------------------------- Massive's trades
class Trades:
    """Massive's bars of one session; `reason` says why there are none once a request failed."""

    def __init__(self, client, reason: str | None, session: date):
        self.client, self.reason, self.session = client, reason, session

    def _results(self, path: str, **params) -> list[dict]:
        if self.reason:
            return []
        try:
            return self.client.results(path, **params)
        except MC.RestrictedEndpoint as e:
            self.reason = f"Massive's free plan gives a session's trades after midnight New York ({e})"
        except MC.MassiveError as e:
            self.reason = f"Massive: {e}"
        return []

    def bars(self, ticker: str, unit: str = "minute") -> list[dict]:
        return self._results(BARS.format(ticker=ticker, unit=unit, day=self.session), limit=50000)

    def strikes(self, underlying: str, expiration: date) -> list[float]:
        rows = self._results(CONTRACTS, underlying_ticker=underlying, expiration_date=expiration.isoformat(), limit=1000)
        return sorted({float(r["strike_price"]) for r in rows})


def closing_trades(bars: list[dict], stock: list[dict], session: date) -> dict | None:
    """Volume-weighted price of the option's trades in the last DOUBLE_CHECK_WINDOW_MIN minutes of the session, the stock's
    price in the same minutes (same weights) and the volume; None without such trades."""
    end = CH.close_dt(session)
    start = end - timedelta(minutes=C.DOUBLE_CHECK_WINDOW_MIN)
    minutes = {b["t"]: float(b["vw"]) for b in stock}
    window = [b for b in bars if start.timestamp() * 1000 <= b["t"] < end.timestamp() * 1000 and b["t"] in minutes]
    volume = sum(b["v"] for b in window)
    if not volume:
        return None
    return {"vwap": sum(b["vw"] * b["v"] for b in window) / volume, "volume": int(volume),
            "stock": sum(minutes[b["t"]] * b["v"] for b in window) / volume,
            "last_minute": CH.iso(datetime.fromtimestamp(window[-1]["t"] / 1000, CH.NY))}


# ---------------------------------------------------------------------------- Black-76, one option
def _d1(f: float, k: float, sd: float) -> float:
    return (math.log(f / k) + 0.5 * sd * sd) / sd


def option_price(f: float, k: float, sig: float, t: float, side: str) -> float:
    """Undiscounted Black-76 price: this skill does not discount stock and ETF options."""
    sd = sig * math.sqrt(t)
    d1 = _d1(f, k, sd)
    sign = 1.0 if side == "C" else -1.0
    return sign * (f * SF.n_cdf(sign * d1) - k * SF.n_cdf(sign * (d1 - sd)))


def implied_vol(price: float, f: float, k: float, t: float, side: str) -> float | None:
    """sigma with option_price() == price by bisection; None when no solution exists."""
    lo, hi = C.IV_SOLVER_BOUNDS
    if not option_price(f, k, lo, t, side) < price < option_price(f, k, hi, t, side):
        return None
    while hi - lo > C.IV_SOLVER_TOL:
        mid = 0.5 * (lo + hi)
        if option_price(f, k, mid, t, side) > price:
            hi = mid
        else:
            lo = mid
    return 0.5 * (lo + hi)


def delta_of(f: float, k: float, sig: float, t: float, side: str) -> float:
    return SF.n_cdf(_d1(f, k, sig * math.sqrt(t))) - (0.0 if side == "C" else 1.0)


# ---------------------------------------------------------------------------- the expiry
def around(strikes, spot: float) -> list[float]:
    """The strikes next to the spot, one on each side (one strike when the spot is exactly on it)."""
    below, above = [k for k in strikes if k <= spot], [k for k in strikes if k >= spot]
    if not below or not above:
        raise NoData(f"no strikes on both sides of the stock price {spot:.2f}")
    return sorted({max(below), min(above)})


def contract_row(root: str, expiration: date, side: str, strike: float, quote: dict | None) -> dict:
    row = {"option": f"{root}{expiration:%y%m%d}{side}{round(strike * 1000):08d}", "type": side, "strike": strike,
           "bid": None, "ask": None, "price": None, "iv": None, "delta": None, "volume": None, "open_interest": None,
           "p_itm": None, "trades": None, "check": None}
    if quote:
        row.update(quote)
        if quote["bid"] and quote["ask"] and quote["ask"] >= quote["bid"]:
            row["price"] = (quote["bid"] + quote["ask"]) / 2.0
    return row


def add_trades(row: dict, trades: dict | None, spot: float, t: float, quoted: bool) -> None:
    """row["trades"] and row["check"]: Massive's closing price against Barchart's quote; without a quote it is the price."""
    if trades is None:
        row["check"] = "no_trades"
        return
    if row["delta"] is None:
        sig = implied_vol(trades["vwap"], trades["stock"], row["strike"], t, row["type"])
        row["delta"] = delta_of(trades["stock"], row["strike"], sig, t, row["type"]) if sig else None
    at_close = max(0.0, trades["vwap"] + (row["delta"] or 0.0) * (spot - trades["stock"]))
    row["trades"] = {**trades, "at_close": at_close}
    if not quoted:
        row["price"] = at_close
    elif row["bid"] is not None and row["ask"] is not None:
        tol = max(C.DOUBLE_CHECK_TOL, C.DOUBLE_CHECK_REL_TOL * (row["bid"] + row["ask"]) / 2.0)
        row["check"] = "agree" if row["bid"] - tol <= at_close <= row["ask"] + tol else "differ"


def expected_move(rows: list[dict], spot: float, t: float) -> dict:
    """Forward by put-call parity, ATM straddle, its IV and the 1-sd range, computed as in surface.py."""
    price = {(r["type"], r["strike"]): r["price"] for r in rows if r["price"] is not None}
    both = sorted(k for s, k in price if s == "C" and ("P", k) in price)
    pr = pd.DataFrame({"c_mid": [price["C", k] for k in both], "p_mid": [price["P", k] for k in both]}, index=both)
    f = SF.forward(pr, spot)
    if f is None:
        return {"available": False, "reason": "no strike near the stock price has both a call and a put price"}
    k = float(pr.index[int(np.argmin(np.abs(pr.index.to_numpy(dtype=float) - f)))])
    straddle = float(pr.at[k, "c_mid"] + pr.at[k, "p_mid"])
    sig = SF.implied_from_straddle(straddle, f, k, t, 1.0)
    if sig is None or abs(k / f - 1.0) > C.ATM_MAX_BRACKET:
        return {"available": False, "reason": "no straddle at the money", "forward": f}
    move = sig * math.sqrt(t)
    return {"available": True, "forward": f, "atm_strike": k, "straddle": straddle, "atm_iv": sig, "move_1sd_pct": move,
            "range_1sd": [spot * (1 - move), spot * (1 + move)]}


def stock_close(sym: dict, session: date, trades: Trades) -> tuple[float, str]:
    """(official close of the session, source): FMP's, else Massive's day bar."""
    client, _ = fetch.make_fmp()
    if client is not None:
        try:
            day = {"from": session.isoformat(), "to": session.isoformat()}
            for row in client.get(fetch.FULL, symbol=sym["fmp"], **day) or []:
                if str(row.get("date"))[:10] == session.isoformat() and row.get("close"):
                    return float(row["close"]), "FMP"
        except fmp_client.FMPError as e:
            print(f"[fmp] {e}", file=sys.stderr)
    bars = trades.bars(sym["key"], "day")
    if not bars:
        raise NoData(f"no closing price of {sym['key']} for {session}: give it with --spot"
                     + (f" ({trades.reason})" if trades.reason else ""))
    return float(bars[0]["c"]), "Massive"


def run(ticker: str, expiration: date, quotes: dict | None = None, strikes=(), session: date | None = None,
        spot: float | None = None, now=None, massive=None) -> dict:
    """The numbers of one expiry (the JSON of the module docstring). `massive`: a MassiveClient, else from the environment."""
    sym = normalize(ticker)
    if sym["kind"] == "index":
        raise NoData("stocks and ETFs only: Massive's free plan has no index prices")
    last = CH.last_closed_trading_day(now)
    session = session or last
    if session > last or not CH.is_trading_day(session):
        raise NoData(f"{session} is not a finished session; the last one is {last}")
    root = roots_for(sym["key"])[0]
    t = (CH.settle_dt(expiration, root) - CH.close_dt(session)).total_seconds() / C.YEAR_SECONDS
    if t <= 0:
        raise NoData(f"the {expiration} options have expired by the close of {session}")
    trades = Trades(massive, None, session) if massive is not None else Trades(*fetch.make_massive(), session)
    source = "given"
    if spot is None:
        spot, source = stock_close(sym, session, trades)
    listed = sorted({k for _, k in quotes}) if quotes else trades.strikes(sym["key"], expiration)
    if not listed:
        raise NoData(trades.reason or f"no {sym['key']} options expire on {expiration}")
    wanted = {(side, k) for k in around(listed, spot) for side in "CP"} | set(strikes)
    rows = {key: contract_row(root, expiration, *key, (quotes or {}).get(key)) for key in sorted(wanted | set(quotes or ()))}
    stock = trades.bars(sym["key"])
    for key in sorted(wanted, key=lambda c: (abs(c[1] - spot), c)):       # nearest first: a rate limit cuts the far ones
        bars = trades.bars("O:" + rows[key]["option"]) if stock else []
        if not trades.reason:
            add_trades(rows[key], closing_trades(bars, stock, session), spot, t, bool(quotes))
    em = expected_move(list(rows.values()), spot, t)
    f = em.get("forward") or spot
    for r in rows.values():
        if r["price"] is None:
            continue
        r["iv"] = r["iv"] or implied_vol(r["price"], f, r["strike"], t, r["type"])
        if r["iv"]:
            sd = r["iv"] * math.sqrt(t)
            d2 = _d1(f, r["strike"], sd) - sd
            r["p_itm"] = SF.n_cdf(d2 if r["type"] == "C" else -d2)
    if not any(r["price"] is not None for r in rows.values()):
        raise NoData(trades.reason or f"no trades of these contracts in the last {C.DOUBLE_CHECK_WINDOW_MIN} minutes of "
                     f"{session}")
    agree, differ = ([f"{k:g}{side}" for (side, k), r in rows.items() if r["check"] == what] for what in ("agree", "differ"))
    if not quotes:
        status = "one source: Massive"
    elif not agree and not differ:
        status = "one source: Barchart"
    elif len(differ) >= len(agree) or {f"{em.get('atm_strike') or 0:g}{side}" for side in "CP"} & set(differ):
        status = "sources differ"
    else:
        status = "double-checked"
    return {"mode": "double_check", "ticker": sym["key"], "expiration": expiration, "session": session,
            "dte": (expiration - session).days, "spot": spot, "spot_source": source, "status": status, "agree": agree,
            "differ": differ, "massive_reason": trades.reason, "expected_move": em, "contracts": list(rows.values()),
            "disclaimer": C.DISCLAIMER}


# ---------------------------------------------------------------------------- command line
def text(m: dict) -> str:
    """The numbers for the terminal: the expected move and the contracts that were checked."""
    em = m["expected_move"]
    move = (f"1sd +-{em['move_1sd_pct']:.1%} ({em['range_1sd'][0]:.2f}-{em['range_1sd'][1]:.2f}), {em['atm_strike']:g} "
            f"straddle {em['straddle']:.3f}, IV {em['atm_iv']:.1%}" if em["available"] else em["reason"])
    n = len(m["agree"]) + len(m["differ"])
    checked = f" ({len(m['agree'])} of {n} contracts agree)" if n else ""
    lines = [f"{m['ticker']} options expiring {m['expiration']}, on the close of {m['session']}: {m['status']}{checked}",
             f"  stock close   : {m['spot']:.2f} ({m['spot_source']})", f"  expected move : {move}",
             "  contract      bid     ask   price      IV   delta  P(ITM)  Massive  volume  check"]

    def cell(v, spec: str, width: int) -> str:
        return ("-" if v is None else format(v, spec)).rjust(width)

    for r in m["contracts"]:
        if r["check"] or r["trades"]:
            tr = r["trades"] or {}
            lines.append(f"  {r['strike']:g}{r['type']}".ljust(12) + cell(r["bid"], ".2f", 7) + cell(r["ask"], ".2f", 8)
                         + cell(r["price"], ".3f", 8) + cell(r["iv"], ".1%", 8) + cell(r["delta"], ".2f", 8)
                         + cell(r["p_itm"], ".0%", 8) + cell(tr.get("at_close"), ".3f", 9) + cell(tr.get("volume"), ",", 8)
                         + "  " + (r["check"] or "only source").replace("_", " "))
    if m["massive_reason"]:
        lines.append(f"  not checked   : {m['massive_reason']}")
    return "\n".join(lines)


def _strikes(value: str) -> set[tuple[str, float]]:
    out = set()
    for part in value.upper().replace(" ", "").split(","):
        m = STRIKE.match(part)
        if not m:
            raise argparse.ArgumentTypeError(f"{part!r} is not a strike such as 105C, 95P or 95")
        out |= {(side, float(m.group(1))) for side in m.group(2) or "CP"}
    return out


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="One expiry on the newest finished session: Barchart's quotes checked against "
                                             "Massive's trades.")
    ap.add_argument("ticker", help="a US stock or ETF, e.g. NVDA")
    ap.add_argument("--expiration", required=True, type=date.fromisoformat, help="the expiry, YYYY-MM-DD")
    ap.add_argument("--quotes", type=Path, help="Barchart's option table as CSV (type,strike,bid,ask,iv,delta,volume,"
                                                "open_interest)")
    ap.add_argument("--strikes", type=_strikes, default=set(), help="more contracts to check, e.g. 105C,95P,98")
    ap.add_argument("--session", type=date.fromisoformat, help="the session of the quotes (default: the last finished one)")
    ap.add_argument("--spot", type=float, help="the closing price of the stock (default: FMP's, else Massive's)")
    ap.add_argument("--out", type=Path, help="output folder (default ./oa-output/<TICKER>_<session>/)")
    return ap


def main(argv=None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
    try:
        from winenv import load_user_env
        load_user_env()
    except Exception:
        pass
    args = build_parser().parse_args(argv)
    try:
        quotes = read_quotes(args.quotes.read_text(encoding="utf-8")) if args.quotes else None
        m = run(args.ticker, args.expiration, quotes, args.strikes, args.session, args.spot)
    except (NoData, ValueError, OSError) as e:
        print(f"Cannot check {args.ticker} {args.expiration}: {e}", file=sys.stderr)
        return 1
    out = args.out or analyze.default_out_dir(m["ticker"], str(m["session"]))
    out.mkdir(parents=True, exist_ok=True)
    file = out / f"double_check_{m['expiration']}.json"
    file.write_text(analyze.dumps(analyze.json_clean(m)) + "\n", encoding="utf-8")
    print(text(m))
    print(f"  file          : {file}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
