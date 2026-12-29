"""The apphost /fetch same-origin proxy guards (#106).

The proxy must be usable from the school network (its whole point) but
must never become an open door: these checks pin the guard stack.

  A. Target validation (syntactic): http/https only, no credentials,
     bounded length, host required.
  B. SSRF refusal (resolved): every address a hostname resolves to must
     be global — loopback, private ranges, link-local (the cloud
     metadata address included), CGNAT, multicast and the unspecified
     address all refuse; a host resolving to ANY non-global record
     refuses; redirect hops re-validate.
  C. Fetch bounds: 2 MB cap (declared and actual), text/html focus,
     upstream error mapping, timeout, redirect chain following.
  D. Rate limit: the 31st request in a window refuses; the table resets.
  E. Route behavior: 404 off the apphost (EMBED_MODE), 400 without
     ?url=, 200 passthrough carries the hardening headers
     (CSP: sandbox / nosniff / no-referrer / no-store).

No network anywhere: DNS is stubbed at socket.getaddrinfo and the HTTP
layer at fetch_proxy.requests.get (both the seam the module is written
against).

Run:  python tests/test_fetch_proxy.py   (exit 1 on violation)
"""

import os
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

for key, value in {
    "SECRET_KEY": "test",
    "CLIENT_ID": "ci-dummy",
    "CLIENT_SECRET": "ci-dummy",
    "PUBLIC_URL": "http://localhost:5000",
    "BASE_URL": "https://campus.test",
}.items():
    os.environ.setdefault(key, value)

import logging  # noqa: E402
import socket  # noqa: E402

logging.getLogger("apps.classroom").setLevel(logging.CRITICAL)

from apps.classroom import create_app, documents, fetch_proxy  # noqa: E402

checks = []


def check(name, got, want=True):
    ok = want(got) if callable(want) else got == want
    checks.append((name, ok))
    print(f"{'PASS' if ok else 'FAIL'}  {name}" + (
        "" if ok else f"  got: {got!r}"))


def expect_error(fn, status):
    try:
        fn()
    except fetch_proxy.FetchProxyError as e:
        return e.status == status
    return False


# --- A. syntactic validation ---------------------------------------------------

check("https url accepted",
      fetch_proxy.validate_fetch_target("https://example.com/page"),
      "https://example.com/page")
check("http url accepted",
      fetch_proxy.validate_fetch_target("http://example.com/"),
      "http://example.com/")
check("missing url refused",
      expect_error(lambda: fetch_proxy.validate_fetch_target(None), 400))
check("empty url refused",
      expect_error(lambda: fetch_proxy.validate_fetch_target(""), 400))
check("ftp scheme refused",
      expect_error(lambda: fetch_proxy.validate_fetch_target(
          "ftp://example.com/x"), 400))
check("data: url refused",
      expect_error(lambda: fetch_proxy.validate_fetch_target(
          "data:text/html,hello"), 400))
check("javascript: url refused",
      expect_error(lambda: fetch_proxy.validate_fetch_target(
          "javascript:alert(1)"), 400))
check("hostless url refused",
      expect_error(lambda: fetch_proxy.validate_fetch_target(
          "https:///pathOnly"), 400))
check("credentials-in-url refused",
      expect_error(lambda: fetch_proxy.validate_fetch_target(
          "https://user:pass@example.com/"), 400))
check("oversized url refused",
      expect_error(lambda: fetch_proxy.validate_fetch_target(
          "https://example.com/" + "a" * 3000), 400))

# --- B. SSRF refusal via resolution ---------------------------------------------
_real_getaddrinfo = socket.getaddrinfo
RESOLVED: list[str] = []


def _stub_resolve(host, *args, **kwargs):  # noqa: ARG001
    import socket as s
    return [(s.AF_INET, None, None, "", (RESOLVED[0], 0))] if RESOLVED else [
        (s.AF_INET, None, None, "", ("93.184.216.34", 0))]


def resolve_to(*addresses):
    """Stub getaddrinfo to answer every lookup with these addresses."""
    import socket as s
    RESOLVED.clear()
    records = [(s.AF_INET, None, None, "", (addr, 0)) for addr in addresses]
    socket.getaddrinfo = lambda *a, **k: records  # noqa: ARG005


def public_host_ok(hostname):
    resolve_to("93.184.216.34")
    try:
        fetch_proxy.assert_public_host(hostname)
        return True
    except fetch_proxy.FetchProxyError:
        return False


def host_blocked(addresses, hostname="example.com"):
    resolve_to(*addresses)
    try:
        fetch_proxy.assert_public_host(hostname)
        return False
    except fetch_proxy.FetchProxyError:
        return True


check("public hostname passes",
      public_host_ok("example.com"))
for label, addr in [
    ("loopback v4", "127.0.0.1"),
    ("loopback v6", "::1"),
    ("private 10/8", "10.0.0.5"),
    ("private 172.16/12", "172.16.0.9"),
    ("private 192.168/16", "192.168.1.1"),
    ("link-local (cloud metadata)", "169.254.169.254"),
    ("CGNAT 100.64/10", "100.64.0.1"),
    ("reserved 240/4", "240.0.0.1"),
    ("multicast", "224.0.0.1"),
    ("unspecified", "0.0.0.0"),
    ("link-local v6", "fe80::1"),
    ("unique-local v6", "fc00::1"),
]:
    check(f"{label} refuses", host_blocked([addr]))

resolve_to(["93.184.216.34", "10.0.0.5"])
check("a host resolving to public AND private refuses (any bad record "
      "poisons it)",
      expect_error(lambda: fetch_proxy.assert_public_host("example.com"),
                   400))

# The full-hop guard reports redirects distinctly.
resolve_to("10.0.0.5")
try:
    fetch_proxy.fetch_page("https://example.com/redirecting")
    check("redirect into a private address refuses", False)
except fetch_proxy.FetchProxyError as e:
    check("redirect into a private address refuses",
          e.status == 400 and "Redirect" in e.message, True)
socket.getaddrinfo = _stub_resolve

# --- C. fetch bounds (HTTP layer stubbed) ---------------------------------------
import requests as requests_lib  # noqa: E402


class StubResponse:
    def __init__(self, status_code=200, headers=None, content=b"<html>ok</html>",
                 url="https://example.com/page"):
        self.status_code = status_code
        self.headers = headers or {"Content-Type": "text/html; charset=utf-8"}
        self._content = content
        self.url = url

    def iter_content(self, chunk_size=65536):  # noqa: ARG002
        yield self._content

    def close(self):
        pass


def stub_http(handler):
    """Replace requests.get with a per-URL handler."""
    def get(url, **kwargs):  # noqa: ARG001
        return handler(url)
    fetch_proxy.requests.get = get
    return get


original_get = fetch_proxy.requests.get
try:
    stub_http(lambda url: StubResponse(url=url))
    html, final = fetch_proxy.fetch_page("https://example.com/page")
    check("plain 200 text/html passthrough",
          html == "<html>ok</html>" and final == "https://example.com/page")

    stub_http(lambda url: StubResponse(
        headers={"Content-Type": "application/json"}, url=url))
    check("non-html content type refuses (415)",
          expect_error(lambda: fetch_proxy.fetch_page(
              "https://example.com/api"), 415))

    stub_http(lambda url: StubResponse(
        headers={"Content-Type": "text/html", "Content-Length": str(
            fetch_proxy.MAX_BYTES + 1)}, url=url))
    check("oversized Content-Length refuses (413)",
          expect_error(lambda: fetch_proxy.fetch_page(
              "https://example.com/huge"), 413))

    stub_http(lambda url: StubResponse(
        content=b"x" * (fetch_proxy.MAX_BYTES + 1), url=url))
    check("oversized body without Content-Length refuses (413)",
          expect_error(lambda: fetch_proxy.fetch_page(
              "https://example.com/huge"), 413))

    stub_http(lambda url: StubResponse(status_code=404, url=url))
    check("upstream 404 maps to 502",
          expect_error(lambda: fetch_proxy.fetch_page(
              "https://example.com/gone"), 502))

    def timeout_get(url, **kwargs):  # noqa: ARG001
        raise requests_lib.Timeout("slow")
    fetch_proxy.requests.get = timeout_get
    check("upstream timeout maps to 504",
          expect_error(lambda: fetch_proxy.fetch_page(
              "https://example.com/slow"), 504))

    hops = {"n": 0}

    def redirect_get(url, **kwargs):  # noqa: ARG001
        hops["n"] += 1
        if hops["n"] <= 2:
            return StubResponse(status_code=302, headers={
                "Location": f"https://example.com/hop{hops['n']}"},
                content=b"")
        return StubResponse(content=b"<html>after hops</html>",
                            url="https://example.com/landing")
    fetch_proxy.requests.get = redirect_get
    hops["n"] = 0
    html, final = fetch_proxy.fetch_page("https://example.com/start")
    check("redirect chain follows to the landing page",
          html == "<html>after hops</html>"
          and final == "https://example.com/landing")

    def infinite_get(url, **kwargs):  # noqa: ARG001
        return StubResponse(status_code=302, headers={
            "Location": "https://example.com/next"}, content=b"")
    fetch_proxy.requests.get = infinite_get
    check("redirect loops refuse (508)",
          expect_error(lambda: fetch_proxy.fetch_page(
              "https://example.com/loop"), 508))
finally:
    fetch_proxy.requests.get = original_get
    socket.getaddrinfo = _stub_resolve

# --- D. rate limit ---------------------------------------------------------------

fetch_proxy.reset_rate_limits()
burst = [fetch_proxy.rate_limit("1.2.3.4") for _ in range(
    fetch_proxy.RATE_LIMIT_MAX_REQUESTS + 1)]
check(f"the first {fetch_proxy.RATE_LIMIT_MAX_REQUESTS} requests pass",
      all(burst[:-1]))
check("the next request in the window refuses", burst[-1] is False)
fetch_proxy.reset_rate_limits()
check("a reset reopens the window", fetch_proxy.rate_limit("1.2.3.4"))
check("a different client has its own window",
      fetch_proxy.rate_limit("5.6.7.8"))

# --- E. route behavior -----------------------------------------------------------

app = create_app()
client = app.test_client()

os.environ[documents.EMBED_MODE_ENV] = "0"
check("/fetch answers 404 off the apphost",
      client.get("/fetch?url=https://example.com/").status_code == 404)

os.environ[documents.EMBED_MODE_ENV] = "1"
fetch_proxy.reset_rate_limits()
check("/fetch without ?url= answers 400",
      client.get("/fetch").status_code == 400)

resolve_to("10.0.0.5")
check("/fetch refuses a private target (400)",
      client.get("/fetch?url=https://example.com/x").status_code == 400)

stub_http(lambda url: StubResponse(url=url))
resolve_to("93.184.216.34")
fetch_proxy.reset_rate_limits()
r = client.get("/fetch?url=https://example.com/page")
check("/fetch serves the fetched page (200)",
      r.status_code == 200 and b"<html>ok</html>" in r.data, True)
check("response hardening: CSP sandbox",
      r.headers.get("Content-Security-Policy") == "sandbox")
check("response hardening: nosniff + no-referrer + no-store",
      r.headers.get("X-Content-Type-Options") == "nosniff"
      and r.headers.get("Referrer-Policy") == "no-referrer"
      and r.headers.get("Cache-Control") == "no-store")
check("response provenance names the final url",
      r.headers.get("X-Fetched-Url") == "https://example.com/page")

fetch_proxy.reset_rate_limits()
os.environ[documents.EMBED_MODE_ENV] = "0"

print()
failed = [name for name, ok in checks if not ok]
print(f"{len(checks) - len(failed)}/{len(checks)} checks passed")
if failed:
    print("FAILED:")
    for name in failed:
        print(f"  - {name}")
    sys.exit(1)
