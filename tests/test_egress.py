"""egress.py in the four data clients: a network that does not allow a host stops at the first request with a message that
says so, instead of being read as the data source's own 403 (an unknown symbol, a locked token, a plan limit)."""
import json
import urllib.error
import urllib.request

import pytest

import config as C
import egress
import fmp_client
import marketdata_client as MD
import massive_client as MC
from cboe_client import CboeClient, CboeUnreachable
from fakes import FakeTransport, http_error

# the three ways the proxy of a sandbox refuses a host
REFUSALS = {
    "tunnel": urllib.error.URLError(OSError("Tunnel connection failed: 403 Forbidden")),
    "header": {"status": 403, "headers": {"x-deny-reason": "host_not_allowed"}},
    "body": {"status": 403, "body": b"Host not in allowlist: example.com. Add this host to your network egress settings "
                                    b"to allow access."},
}


@pytest.fixture(params=REFUSALS)
def transport(request):
    return FakeTransport({"https://": [REFUSALS[request.param]]})


def no_sleep(seconds):
    raise AssertionError("a refused host is not worth waiting for")


def test_marketdata(transport, tmp_path):
    c = MD.MarketDataClient(token="secret-token", cache_dir=tmp_path, urlopen=transport, sleep=no_sleep, index=object())
    for _ in range(2):
        with pytest.raises(MD.Unavailable, match=r"does not allow api\.marketdata\.app\. Add it to the allowed hosts"):
            c.get_chain("NVDA")
    assert len(transport.calls) == 1


def test_cboe_names_both_hosts(transport, tmp_path):
    c = CboeClient(cache_dir=tmp_path, urlopen=transport, sleep=no_sleep, min_interval=0)
    for _ in range(2):
        with pytest.raises(CboeUnreachable, match=r"does not allow cdn\.cboe\.com and cdn-api\.cboe\.com\. Add them"):
            c.get_index_history("VIX")
    assert len(transport.calls) == 1
    assert {urllib.request.urlparse(u).hostname for u in (C.CBOE_CHAIN_URL, C.CBOE_INDEX_URL)} <= set(C.CBOE_HOSTS)


def test_massive(transport, tmp_path):
    c = MC.MassiveClient(api_key="k", cache_dir=tmp_path, urlopen=transport, sleep=no_sleep)
    for _ in range(2):
        with pytest.raises(MC.Unreachable, match=r"does not allow api\.massive\.com"):
            c.results(MC.NEWS, ticker="NVDA")
    assert len(transport.calls) == 1


@pytest.mark.parametrize("refusal", ["tunnel", "body"])
def test_fmp(refusal, tmp_path, monkeypatch):
    calls = []

    def urlopen(req, timeout=None, context=None):
        calls.append(req.full_url)
        step = REFUSALS[refusal]
        raise step if refusal == "tunnel" else http_error(req.full_url, 403, step["body"])
    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(fmp_client.time, "sleep", no_sleep)
    monkeypatch.delenv("FMP_BASE_URL", raising=False)
    c = fmp_client.FMPClient(api_key="k", cache_dir=tmp_path)
    for _ in range(2):
        with pytest.raises(fmp_client.Unreachable, match=r"does not allow financialmodelingprep\.com"):
            c.get("profile", symbol="NVDA")
    assert len(calls) == 1


@pytest.mark.parametrize("exc, headers, body", [
    (urllib.error.URLError(OSError("Tunnel connection failed: 407 Proxy Authentication Required")), None, b""),
    (urllib.error.URLError(TimeoutError("timed out")), None, b""),
    (None, {"server": "cloudflare"}, json.dumps({"s": "error", "errmsg": "Only one device is permitted."}).encode()),
    (None, None, ""),
])
def test_other_failures_are_not_the_network(exc, headers, body):
    assert not egress.refused(exc, headers, body)
