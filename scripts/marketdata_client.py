#!/usr/bin/env python3
"""
Client for MarketData.app's end-of-day option chains: the chain source whenever MARKETDATA_TOKEN is set
(fetch.make_chain). The free plan ("Free Forever": 100 credits a day, no card) is enough.

- get_chain("NVDA" | "_SPX" | "BRK.B") -> the whole chain (every expiry and strike) of the latest session the plan
  gives, in the format of CBOE's feed (to_cboe), so everything behind the client reads both sources alike.
- get_index_history("VIX") -> CBOE's volatility-index history, through cboe_client.py (no key, no credits).
- Which session: the last closed one. The free plan releases a session's chain at 09:30 New York on the next trading
  day; before that MarketData answers HTTP 402 and names the latest session it gives, which is then asked for and
  remembered until the next release (latest.json).
- Credits: a chain costs 1 credit per 1,000 contracts and an error none. The chain of a closed session does not
  change, so each one is downloaded once and then read from the cache, also with refresh=True (which only asks again
  which session is the latest).
- The token is read from MARKETDATA_TOKEN (or MARKETDATA) and sent only in the Authorization header. It never appears
  in a URL, a cache file or printed output, and redirects are never followed (the token would go with them).
- HTTPS certificates are always verified (tls.py: the operating system's store, certifi, SSL_CERT_FILE).
- A rejected token (401), a token used from another internet address in the last 5 minutes (403), no credits left
  (429), a network that does not allow the host (egress.py) and no usable answer after MARKETDATA_ATTEMPTS tries raise
  Unavailable; the client's later requests then fail at once with the same reason.

Cache ($OA_CACHE_DIR/marketdata, default ~/.cache/cboe-options/marketdata): the latest chain of each symbol, as
MarketData sent it, and latest.json.

CLI:
  python marketdata_client.py check [SYMBOL]   certificates trusted, token, credits left, the latest session and the
                                               symbol's chain, downloaded even when cached (default AAPL, which
                                               costs no credits)
  python marketdata_client.py clear-cache      delete the cached chains
"""
from __future__ import annotations

import gzip
import http.client
import json
import os
import re
import shutil
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from datetime import date, datetime
from pathlib import Path

import config as C
import chain as CH
import egress
import tls
from cboe_client import CboeClient, _is_cert_error, _net_reason, _write_atomic, default_cache_dir
from massive_client import _plain, build_opener

# MarketData's column -> the field of CBOE's feed (same units: IV as a decimal, theta per calendar day, vega per
# volatility point)
FIELDS = {"optionSymbol": "option", "bid": "bid", "bidSize": "bid_size", "ask": "ask", "askSize": "ask_size",
          "last": "last_trade_price", "volume": "volume", "openInterest": "open_interest", "iv": "iv",
          "delta": "delta", "gamma": "gamma", "theta": "theta", "vega": "vega"}
COLUMNS = (*FIELDS, "underlyingPrice", "updated")
LATEST_FILE = "latest.json"
_SYMBOL = re.compile(r"^[A-Z0-9.]{1,12}$")
_LATEST = re.compile(r"latest available is (\d{4}-\d{2}-\d{2})")


class MarketDataError(CH.ChainError):
    """Any failure getting usable data from MarketData.app."""
    source, script = "MarketData.app", "marketdata_client.py"


class NotFound(MarketDataError, CH.SymbolNotFound):
    """MarketData.app has no option chain for the symbol."""


class Unavailable(MarketDataError):
    """Nothing else in this run can work either: token rejected, address locked, out of credits or no answer."""


def token_from_env() -> str:
    """The token in the first variable of MARKETDATA_TOKEN_ENV that is set, without a pasted "Bearer " in front."""
    for name in C.MARKETDATA_TOKEN_ENV:
        value = os.environ.get(name, "").strip()
        if value:
            return value.removeprefix("Bearer ").strip()
    return ""


def to_cboe(body: bytes, symbol: str) -> dict:
    """MarketData's chain (JSON with one list per column) as a payload in the format of CBOE's feed. The underlying's
    price is both close and current price, and the time of the quotes (the session's close) both feed time and last
    trade time. What MarketData does not give is left out and read as missing: iv30, the day's change of the
    underlying, rho, the theoretical value and the time of each contract's last trade."""
    try:
        data = json.loads(body)
        cols = [data[c] for c in COLUMNS]
        if not cols[0] or any(len(c) != len(cols[0]) for c in cols):
            raise ValueError("empty or uneven columns")
        when = datetime.fromtimestamp(max(data["updated"]), CH.NY)
    except (KeyError, TypeError, ValueError, OverflowError, OSError) as e:
        raise MarketDataError(f"unexpected answer for {symbol} ({type(e).__name__}: {_plain(str(e))})") from None
    price = next((p for p in data["underlyingPrice"] if p), None)
    if price is None or not any(data["iv"]):
        what = "underlying price" if price is None else "implied volatilities"
        raise MarketDataError(f"no {what} in MarketData.app's chain of {symbol}: the analysis needs them")
    return {
        "source": "marketdata", "symbol": symbol, "timestamp": f"{when.astimezone(CH.UTC):%Y-%m-%d %H:%M:%S}",
        "data": {"options": [dict(zip(FIELDS.values(), row)) for row in zip(*cols[:len(FIELDS)])], "symbol": symbol,
                 "current_price": price, "close": price, "last_trade_time": f"{when:%Y-%m-%dT%H:%M:%S}"},
    }


class MarketDataClient:
    """The CboeClient interface over MarketData.app; index histories come from the CboeClient in .index."""

    def __init__(self, token=None, cache_dir=None, use_cache=True, refresh=False, min_interval=C.CBOE_MIN_INTERVAL,
                 timeout=C.MARKETDATA_TIMEOUT, urlopen=None, sleep=time.sleep, now=None, read_certificate=None,
                 index=None):
        self.token = token or token_from_env()
        if not self.token:
            raise MarketDataError("MARKETDATA_TOKEN is not set (Windows: setx MARKETDATA_TOKEN \"your_token\", then open "
                                  "a new terminal)")
        if not (self.token.isascii() and self.token.isprintable()):
            raise MarketDataError("MARKETDATA_TOKEN contains characters that cannot be sent (typographic quotes or "
                                  "invisible characters copied with it?): set it again with the token alone")
        self.cache_dir = Path(cache_dir) if cache_dir else default_cache_dir() / C.MARKETDATA_CACHE_SUBDIR
        self.use_cache, self.refresh, self.timeout = bool(use_cache), bool(refresh), timeout
        self.index = index if index is not None else CboeClient(use_cache=use_cache, refresh=refresh,
                                                                min_interval=min_interval, now=now)
        self._urlopen = urlopen or self._open
        self._read_certificate = read_certificate or (tls.presented_certificate if urlopen is None else None)
        self._sleep, self._now_arg = sleep, now
        self._trust = self._opener = None
        self._latest: date | None = None          # the latest session the plan gives, once known
        self._down: str | None = None             # why every later request fails at once
        self._calls = self._hits = 0
        self.credits = {"used": 0, "remaining": None, "limit": None, "reset": None}     # reset: New York ISO time
        self.fetch_info: dict[str, dict] = {}     # per symbol: where the chain came from and when
        self.keep_raw = False                       # snapshot.py --raw: keep the gzip JSON of the chain returned
        self.last_raw: bytes | None = None

    # ------------------------------------------------------------------ public API
    def get_chain(self, cboe_symbol: str) -> dict:
        """The whole option chain of a symbol (NVDA, _SPX, BRK.B) as a payload in CBOE's format."""
        name = str(cboe_symbol or "").strip().upper()
        symbol = name.lstrip("_")
        if not _SYMBOL.match(symbol):
            raise NotFound(f"{cboe_symbol!r} is not a US option symbol")
        self.last_raw = None
        now = CH.to_ny(self._now_arg)
        day = self._first_session(now)
        for _ in range(C.MARKETDATA_MAX_STEPS):
            file = self.cache_dir / f"{symbol}_{day}.json.gz"
            body, source, fetched = self._read(file), "cache", now
            if body is None:
                source = "network"
                body, earlier = self._download(symbol, day, now)
                if body is None:
                    day = earlier
                    continue
            payload = to_cboe(body, name)
            if source == "cache":
                self._hits += 1
                fetched = datetime.fromtimestamp(file.stat().st_mtime, CH.NY)
            elif self.use_cache:
                self._write(file, gzip.compress(body, compresslevel=5))
                for old in self.cache_dir.glob(f"{symbol}_*.json.gz"):     # one session per symbol is enough
                    if old.name < file.name:
                        old.unlink(missing_ok=True)
            if self.keep_raw:
                self.last_raw = gzip.compress(body, compresslevel=5)
            self.fetch_info[name] = {"source": source, "fetched_at": CH.iso(fetched), "as_of": day.isoformat()}
            return payload
        raise MarketDataError(f"no session with a chain of {symbol} in {C.MARKETDATA_MAX_STEPS} tries, back to {day}")

    def get_index_history(self, index: str) -> list[dict]:
        """[{date, close}] oldest first of a CBOE volatility index (cboe_client.py)."""
        return self.index.get_index_history(index)

    @property
    def stats(self) -> dict:
        """Network calls and cache hits, those of the index histories included."""
        return {"network_calls": self._calls + self.index.stats["network_calls"],
                "cache_hits": self._hits + self.index.stats["cache_hits"]}

    def describe(self) -> dict:
        """The connection for the chains; "index" describes the CBOE client of the index histories."""
        return {"source": C.CHAIN_LABELS["marketdata"], "base": C.MARKETDATA_BASE, "calls": self._calls,
                "credits": dict(self.credits), "index": self.index.describe()}

    def account(self) -> None:
        """Ask for the account's credits (costs none) and fill .credits; Unavailable when the token is rejected."""
        status, body = self._fetch("/user/")
        if status != 200:
            raise MarketDataError(f"HTTP {status} from {C.MARKETDATA_BASE}/user/: {self._message(body)}")

    @property
    def trust(self) -> tls.Trust:
        """The HTTPS context of this client and what it trusts (built on first use)."""
        if self._trust is None:
            self._trust = tls.trust()
        return self._trust

    # ------------------------------------------------------------------ which session
    def _first_session(self, now: datetime) -> date:
        """The latest session the plan gives when it is known for now, else the last closed one."""
        if self._latest is None and self.use_cache and not self.refresh:
            try:
                known = json.loads((self.cache_dir / LATEST_FILE).read_text(encoding="utf-8"))
                if now < datetime.fromisoformat(known["until"]):
                    self._latest = date.fromisoformat(known["session"])
            except (OSError, ValueError, KeyError, TypeError):
                pass
        return self._latest or CH.last_closed_trading_day(now)

    def _download(self, symbol: str, day: date, now: datetime) -> tuple[bytes | None, date | None]:
        """(the answer, None) with the chain of one session, or (None, an earlier session to ask for instead)."""
        status, body = self._fetch(f"/v1/options/chain/{symbol}/", {"date": day.isoformat(), "expiration": "all",
                                                                    "columns": ",".join(COLUMNS)})
        if status in (200, 203):
            return body, None
        msg, latest, before = self._message(body), day, CH.prev_trading_day(day)
        if status == 402:                                    # the plan does not give this session, or not yet
            m = _LATEST.search(msg)
            latest = date.fromisoformat(m.group(1)) if m else before if now < _release(day) else day
        elif status == 404 and "closed" in msg.lower():      # a closure that config.MARKET_HOLIDAYS does not list
            latest = before
        elif status == 404 and now < _release(day):          # this symbol's chain is not out yet, or there is none
            return None, before
        elif status == 404:
            raise NotFound(f"no option chain for {symbol} (session {day})")
        if latest >= day:
            raise MarketDataError(f"HTTP {status} for {symbol} (session {day}): {msg}")
        self._latest = latest
        if self.use_cache:                                   # valid until the next session's chain is released
            known = {"session": latest.isoformat(), "until": CH.iso(_release(CH.next_trading_day(latest)))}
            self._write(self.cache_dir / LATEST_FILE, json.dumps(known).encode("utf-8"))
        return None, latest

    # ------------------------------------------------------------------ cache
    def _read(self, file: Path) -> bytes | None:
        """The cached answer, or None (no cache, no file, a damaged file)."""
        try:
            return gzip.decompress(file.read_bytes()) if self.use_cache else None
        except (OSError, EOFError, zlib.error):
            return None

    @staticmethod
    def _write(file: Path, data: bytes) -> None:
        try:
            _write_atomic(file, data)
        except OSError as e:                               # a read-only or full disk must not stop the analysis
            print(f"note: could not write the MarketData.app cache ({e.__class__.__name__}: {e})", file=sys.stderr)

    # ------------------------------------------------------------------ HTTP
    def _open(self, req, timeout=None):
        if self._opener is None:
            self._opener = build_opener(self.trust.context)
        return self._opener.open(req, timeout=timeout)

    def _message(self, body: bytes) -> str:
        """MarketData's explanation of an error ({"s": "error" or "no_data", "errmsg": ...}), or "no explanation"."""
        try:
            text = json.loads(body).get("errmsg")
        except (ValueError, AttributeError):
            text = None
        return (_plain(text, 200) or "no explanation").replace(self.token, "***")

    def _stop(self, why: str) -> None:
        """This request and every later one of the client fail with `why`."""
        self._down = why.replace(self.token, "***")
        raise Unavailable(self._down) from None

    def _fetch(self, path: str, params: dict | None = None) -> tuple[int, bytes]:
        """(HTTP status, body) of one GET, tried again on HTTP 502 and above and when no response arrives."""
        if self._down:
            raise Unavailable(self._down)
        url = C.MARKETDATA_BASE + path + ("?" + urllib.parse.urlencode(params, safe=",") if params else "")
        host, last = urllib.parse.urlsplit(url).netloc, ""
        for attempt in range(C.MARKETDATA_ATTEMPTS):
            if attempt:
                self._sleep(C.MARKETDATA_BACKOFF[min(attempt, len(C.MARKETDATA_BACKOFF)) - 1])
            req = urllib.request.Request(url, headers={"Authorization": f"Bearer {self.token}",
                                                       "Accept": "application/json", "User-Agent": C.USER_AGENT})
            self._calls += 1
            try:
                try:
                    with self._urlopen(req, timeout=self.timeout) as resp:
                        status, headers, body = resp.status, resp.headers, resp.read()
                except urllib.error.HTTPError as e:
                    status, headers, body = e.code, e.headers, e.read()
            except (urllib.error.URLError, OSError, http.client.HTTPException) as e:
                if _is_cert_error(e):
                    self._stop(self._cert_failure(url, host, e))
                if egress.refused(e):
                    self._stop(egress.message(host))
                last = _net_reason(e)
                continue
            if status >= 502:
                last = f"HTTP {status}"
                continue
            self._note_credits(headers)
            if status == 401:
                self._stop("the token was rejected (HTTP 401): set MARKETDATA_TOKEN to a valid token from your "
                           "MarketData.app dashboard")
            if status == 403 and egress.refused(headers=headers, body=body):
                self._stop(egress.message(host))
            if status == 403:
                self._stop("access refused (HTTP 403). MarketData.app lets a token work from one internet address at a "
                           "time: when it was just used elsewhere (another computer, a VPN), wait 5 minutes and run "
                           f"again. MarketData.app says: {self._message(body)}")
            if status == 429:
                limit, reset = self.credits["limit"], self.credits["reset"]
                self._stop(f"no credits left (HTTP 429{f'; the plan gives {limit:,} a day' if limit else ''}): new ones "
                           f"arrive {f'at {_when(reset)}' if reset else 'every day at 09:30'} New York")
            return status, body
        self._stop(f"no usable answer from {host} after {C.MARKETDATA_ATTEMPTS} tries: {last}")

    def _cert_failure(self, url: str, host: str, exc) -> str:
        cert = None
        if self._read_certificate is not None:
            try:
                cert = self._read_certificate(url, min(float(self.timeout or 15), 15.0))
            except Exception:                              # a diagnostic must never replace the real error
                cert = None
        return f"TLS certificate verification failed for {host}: {tls.explain(exc, self.trust, cert)}"

    def _note_credits(self, headers) -> None:
        """Read the X-Api-Ratelimit-* headers (credits used by this answer, left, per day, time of the next ones)."""
        values = {}
        for name in ("Consumed", "Remaining", "Limit", "Reset"):
            try:
                values[name] = int(headers[f"X-Api-Ratelimit-{name}"])
            except (TypeError, ValueError):
                values[name] = None
        self.credits["used"] += values["Consumed"] or 0
        if values["Limit"] and values["Remaining"] is not None:
            self.credits.update(remaining=values["Remaining"], limit=values["Limit"])
        if values["Reset"]:
            self.credits["reset"] = CH.iso(datetime.fromtimestamp(values["Reset"], CH.NY))


def _release(session: date) -> datetime:
    """When the free plan gives a session's chain: 09:30 New York on the next trading day."""
    return CH.open_dt(CH.next_trading_day(session))


def _when(iso: str) -> str:
    """"2026-12-22 09:30" of an ISO time."""
    return iso[:16].replace("T", " ")


# ---------------------------------------------------------------------- CLI
def check(symbol: str = "AAPL") -> int:
    """Test the token and download one chain, printing what came back. 0 = OK, 1 = problem."""
    from symbols import normalize
    try:
        info = normalize(symbol, allow_futures_settled=True)
        client = MarketDataClient(use_cache=False)
        print(f"MarketData.app check: {info['key']}")
        trust = client.trust
        print(f"  certificates    {trust.description}"
              + (f" ({' and '.join(trust.missing)} not installed: python -m pip install -r requirements.txt)"
                 if trust.missing else ""))
        client.account()
        cr = client.credits
        print("  token           accepted")
        if None not in cr.values():
            print(f"  credits         {cr['remaining']:,} of {cr['limit']:,} left; new ones at {_when(cr['reset'])} "
                  "New York")
        payload = client.get_chain(info["cboe"])
    except (ValueError, MarketDataError) as e:
        print(f"  error           {e}")
        return 1
    session, _frame, _live, q = CH.load_payload(payload, info["key"])
    print(f"  latest session  {session['as_of']}: quotes of {session['feed_time']:%H:%M} New York, underlying "
          f"{session['spot']:,.2f}")
    print(f"  contracts       {q['contracts_total']:,} in the response, {q['contracts_live']:,} live standard-root "
          f"contracts, {q['expirations']} expirations")
    print(f"  cost            {cr['used']} credits")
    print("OK")
    return 0


def main(argv=None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except (AttributeError, ValueError):
            pass
    try:
        from winenv import load_user_env
        load_user_env()
    except Exception:                                      # registry access is best effort
        pass
    args = list(sys.argv[1:] if argv is None else argv)
    if args[:1] == ["check"] and len(args) <= 2:
        return check(*args[1:])
    if args == ["clear-cache"]:
        folder = default_cache_dir() / C.MARKETDATA_CACHE_SUBDIR
        shutil.rmtree(folder, ignore_errors=True)
        print(f"Cleared {folder}")
        return 0
    print(__doc__.strip().split("CLI:")[-1].rstrip())
    return 0 if args and args[0] in ("-h", "--help") else 2


if __name__ == "__main__":
    sys.exit(main())
