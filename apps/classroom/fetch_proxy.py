"""apps.classroom.fetch_proxy

Same-origin fetch proxy for the apphost deployment (#106).

Hosted apps (the page-viewer in particular) load pages by URL through
PUBLIC CORS proxies, and the school content filter blocks every one of
them — "Load page from URL" fails entirely on campus networks
(user-verified 2026-11-12). This module is the agreed "option 1"
replacement: the embed fetches ITS OWN origin (`GET /fetch?url=...`,
no CORS, nothing for the filter to block) and this server does the
cross-origin fetch from Railway, which is not behind the filter.

The route lives in routes/documents.py, gated to EMBED_MODE=1 like the
rest of the /apps/ surface. This module holds the parts that must be
rigorous and are unit-testable without a network:

- target validation: http/https only, no userinfo, bounded length;
- SSRF refusal: every address the hostname resolves to must be GLOBAL
  (not private / loopback / link-local / reserved / multicast) — a
  public-looking name that resolves into the datacenter is still a no;
- bounded manual redirect following: each hop re-validates from
  scratch, because an open proxy that follows redirects blindly is an
  SSRF bypass even with a perfect first-hop check;
- a hard response cap and an html-only focus;
- a per-client fixed-window rate limit.

Auth posture (#106 decision): the already-shipped page-viewer client
(js/mdn.js) calls the relative `/fetch` with no extra parameters, so
the HMAC embed-token option would break it. The route therefore runs
ungated BUT embed-mode-only, behind the full guard stack + rate limit,
until the prod approval-gating lane lands (the issue sanctions exactly
this). Served responses carry `Content-Security-Policy: sandbox`, so
fetched HTML can never execute on the apphost origin even if a user
navigates to /fetch directly.
"""

import ipaddress
import socket
import threading
import time
from urllib.parse import urljoin, urlsplit

import requests

MAX_URL_LENGTH = 2048
MAX_BYTES = 2_000_000          # the 2 MB pattern from #106
FETCH_TIMEOUT_SECONDS = 10
MAX_REDIRECTS = 3
RATE_LIMIT_MAX_REQUESTS = 30
RATE_LIMIT_WINDOW_SECONDS = 60
ALLOWED_SCHEMES = ("http", "https")

# Served-page hardening: an opaque sandboxed origin no matter how the
# document is reached, and no accordion mime-sniffing.
RESPONSE_HARDENING_HEADERS = {
    "Content-Security-Policy": "sandbox",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
}


class FetchProxyError(Exception):
    """A guard rejection or upstream failure, with an HTTP status the
    route answers with and a client-safe message."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


def validate_fetch_target(url: str | None) -> str:
    """Scheme/shape checks on the requested target; returns the url.

    Raise FetchProxyError(400) otherwise. DNS and IP checks live in
    assert_public_host — this function is purely syntactic.
    """
    if not url:
        raise FetchProxyError(400, "Missing ?url= parameter.")
    if len(url) > MAX_URL_LENGTH:
        raise FetchProxyError(400, "URL too long.")
    try:
        parts = urlsplit(url)
    except ValueError as e:
        raise FetchProxyError(400, "Malformed URL.") from e
    if parts.scheme.lower() not in ALLOWED_SCHEMES:
        raise FetchProxyError(
            400, "Only http and https URLs can be fetched.")
    if not parts.hostname:
        raise FetchProxyError(400, "URL has no host.")
    if parts.username is not None or parts.password is not None:
        # user:pass@host shapes are a classic filter/proxy confusion
        # trick and never legitimate for a page fetch.
        raise FetchProxyError(400, "URLs with credentials are not "
                                   "supported.")
    return url


def assert_public_host(hostname: str) -> None:
    """Resolve the hostname and refuse anything non-global.

    Every resolved address must be a global unicast address: private
    ranges, loopback, link-local, reserved and multicast blocks all
    refuse (the apphost's own datacenter neighbors included). Resolution
    happens here — NOT on the client-supplied literal alone — so encoded
    host tricks (decimal/hex/octal IP spellings, decimal 2130706433)
    collapse to their real address before the check.
    """
    try:
        infos = socket.getaddrinfo(hostname, None)
    except socket.gaierror as e:
        raise FetchProxyError(
            400, "Could not resolve that host.") from e
    if not infos:
        raise FetchProxyError(400, "Could not resolve that host.")
    for info in infos:
        address = info[4][0]
        try:
            ip = ipaddress.ip_address(address)
        except ValueError as e:
            raise FetchProxyError(
                400, "Host resolved to an unusable address.") from e
        # is_global covers private/loopback/link-local/reserved; the
        # explicit extras keep multicast and the unspecified address out
        # even if a platform's is_global disagrees.
        if not ip.is_global or ip.is_multicast or ip.is_unspecified:
            raise FetchProxyError(
                400, "That host is not reachable from here (private or "
                     "reserved address).")


def _validate_hop(url: str) -> None:
    """Full guard for one redirect hop: syntactic + resolved."""
    target = validate_fetch_target(url)
    hostname = urlsplit(target).hostname
    try:
        assert_public_host(hostname)
    except FetchProxyError as e:
        raise FetchProxyError(
            e.status, f"Redirect target refused: {e.message}") from e


def fetch_page(url: str) -> tuple[str, str]:
    """Fetch a page following up to MAX_REDIRECTS validated hops.

    Returns (html, final_url). Anything that is not text/html, exceeds
    MAX_BYTES, or times out raises FetchProxyError with a route-ready
    status. Redirect targets re-run the full guard stack — a 302 into
    the datacenter must fail exactly like a direct request would.
    """
    current = url
    for _ in range(MAX_REDIRECTS + 1):
        _validate_hop(current)
        try:
            response = requests.get(
                current,
                allow_redirects=False,
                stream=True,
                timeout=FETCH_TIMEOUT_SECONDS,
                headers={"User-Agent": "campus-classroom-fetch-proxy/1"},
            )
        except requests.Timeout as e:
            raise FetchProxyError(
                504, "The page took too long to fetch.") from e
        except requests.RequestException as e:
            raise FetchProxyError(
                502, "Could not fetch that page.") from e

        if 300 <= response.status_code < 400:
            location = response.headers.get("Location")
            response.close()
            if not location:
                raise FetchProxyError(
                    502, "The page redirected without a target.")
            current = _resolve_location(str(response.url), location)
            continue
        break
    else:
        raise FetchProxyError(
            508, "Too many redirects while fetching that page.")

    if response.status_code >= 400:
        response.close()
        raise FetchProxyError(
            502, f"The page answered HTTP {response.status_code}.")

    content_type = (response.headers.get("Content-Type") or "").lower()
    if content_type and not content_type.startswith("text/html"):
        response.close()
        raise FetchProxyError(
            415, "Only HTML pages can be fetched here.")

    declared = response.headers.get("Content-Length")
    if declared and declared.isdigit() and int(declared) > MAX_BYTES:
        response.close()
        raise FetchProxyError(
            413, "That page is too large to fetch (limit 2 MB).")

    chunks = []
    received = 0
    try:
        for chunk in response.iter_content(chunk_size=65536):
            received += len(chunk)
            if received > MAX_BYTES:
                raise FetchProxyError(
                    413, "That page is too large to fetch (limit 2 MB).")
            chunks.append(chunk)
    except FetchProxyError:
        raise
    except requests.RequestException as e:
        raise FetchProxyError(
            502, "Could not fetch that page.") from e
    finally:
        response.close()

    html = b"".join(chunks).decode("utf-8", errors="replace")
    return html, str(response.url)


def _resolve_location(base_url: str, location: str) -> str:
    """Resolve a redirect Location against the current URL (stdlib)."""
    return urljoin(base_url, location)


# --- per-client fixed-window rate limit ---------------------------------------
# In-memory, so gunicorn workers each count separately — a soft cap by
# design (the point is blunting abuse, not metering). Fail-open on any
# internal error: the proxy must not take the apphost down.

_RATE_LOCK = threading.Lock()
_RATE_HITS: dict[str, tuple[float, int]] = {}


def rate_limit(key: str) -> bool:
    """True when the key may proceed this window."""
    now = time.monotonic()
    try:
        with _RATE_LOCK:
            window_start, hits = _RATE_HITS.get(key, (now, 0))
            if now - window_start >= RATE_LIMIT_WINDOW_SECONDS:
                window_start, hits = now, 0
            hits += 1
            _RATE_HITS[key] = (window_start, hits)
            # Opportunistic sweep so idle keys cannot grow the dict.
            if len(_RATE_HITS) > 10_000:
                for stale in [k for k, (start, _) in _RATE_HITS.items()
                              if now - start >= RATE_LIMIT_WINDOW_SECONDS]:
                    _RATE_HITS.pop(stale, None)
            return hits <= RATE_LIMIT_MAX_REQUESTS
    except Exception:  # noqa: BLE001 — fail open, by contract
        return True


def reset_rate_limits() -> None:
    """Test seam: clear the window table."""
    with _RATE_LOCK:
        _RATE_HITS.clear()
