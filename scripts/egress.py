"""
A network that refuses a host before the request reaches the data source: a sandbox with a list of allowed hosts
(claude.ai, Claude Duet, a cloud session) or a company proxy. All four data clients ask refused() before they read a
403 as the source's own answer (an unknown symbol, a locked token, an endpoint outside the plan), and stop at once with
message() instead of trying again.
"""
from __future__ import annotations

DENY_HEADER = "x-deny-reason"                       # claude.ai's proxy names its reason here ("host_not_allowed")
DENY_TEXT = "not in allowlist"                      # ... or answers "Host not in allowlist: api.example.com. ..."
TUNNEL_REFUSED = "Tunnel connection failed: 403"    # http.client, when the proxy refuses the CONNECT of an HTTPS request


def refused(exc: BaseException | None = None, headers=None, body: bytes | str = b"") -> bool:
    """True when an exception of urllib, or the headers and body of an HTTP 403, come from the network's own proxy."""
    if exc is not None:
        return TUNNEL_REFUSED in str(getattr(exc, "reason", exc))
    if headers is not None and headers.get(DENY_HEADER):
        return True
    text = body.decode("utf-8", errors="replace") if isinstance(body, bytes) else body
    return DENY_TEXT in text[:1000].lower()


def message(*hosts: str) -> str:
    """What to tell the user about hosts that this network does not let through."""
    return (f"the network of this session does not allow {' and '.join(hosts)}. Add {'it' if len(hosts) == 1 else 'them'} "
            "to the allowed hosts (on claude.ai: Settings > Capabilities > Additional allowed domains, then a new chat; "
            "SKILL.md, claude.ai and the phone)")
