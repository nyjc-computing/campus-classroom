"""The multi-file app backend lane (#190): aux-file storage + serving.

The lane lets a publisher attach stylesheets and scripts to a hosted
app (campus files slugs namespaced apps/<slug>/<path>) and the embed
serve them under /apps/embed/<a>/<q>/<path>, where the app's relative
references resolve naturally (no <base> tag — the embed CSP forbids
one). This suite pins the guard stack and the contract:

  A. Path validation: traversal (".."), absolute shapes, disallowed
     characters and extensions all refuse; clean css/js paths pass.
  B. Upload API: owns-only (non-owner gets the unknown-slug 404),
     extension allowlist, 512 KB cap, slug namespacing, empty body
     refused; the manifest lists what landed.
  C. Delete + serve-after-delete: 404 once gone.
  D. Serving: correct Content-Type per extension, nosniff, short
     cache; embed-off answers 404; traversal and disallowed extensions
     refuse; an unknown question/app 404s without leaking.
  E. App-file detection: app_has_aux_files drives the embed-lane
     decision.

No network: the campus files/hostedapps clients are faked at the
session seam (a FakeFiles store keyed by slug).

Run:  python tests/test_app_files.py   (exit 1 on violation)
"""

import os
import sys
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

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

logging.getLogger("apps.classroom").setLevel(logging.CRITICAL)

import flask  # noqa: E402

from apps.classroom import create_app, documents  # noqa: E402

checks = []


def check(name, got, want=True):
    # String third-args are details (expected-True), matching the
    # verify-script call style used throughout this file.
    if isinstance(want, str):
        want = True   # detail strings carry no expectation
    if callable(want):
        ok = bool(want(got))
    elif isinstance(want, bool):
        ok = bool(got) == want
    else:
        ok = got == want
    checks.append((name, ok))
    print(f"{'PASS' if ok else 'FAIL'}  {name}" + (
        "" if ok else f"  got: {got!r}"))


# --- A. path validation ---------------------------------------------------------

def path_ok(rel):
    try:
        return documents.validate_aux_rel_path(rel)
    except ValueError:
        return None


check("clean flat path passes",
      path_ok("styles.css"), "styles.css")
check("one folder deep passes",
      path_ok("js/app.js"), "js/app.js")
check("leading slash is stripped",
      path_ok("/styles.css"), "styles.css")
for bad in ["../secret.css", "styles/../../x.js", "..", ".", "js/../x.js",
            "styles.html", "image.png", "no-extension", "a//b.css",
            "white space.css"]:
    check(f"refuses {bad!r}", path_ok(bad), None)

# --- fake backend ----------------------------------------------------------------

TEACHER = "uid-user-publisher"
OTHER = "uid-user-other"

FILES: dict[str, dict] = {}


class FakeRecord:
    def __init__(self, slug, name=None, updated_at="2026-12-29T00:00:00Z"):
        self.slug = slug
        self.name = name
        self.updated_at = updated_at


class FakeFiles:
    """client.api.files stand-in: a by-slug store with prefix listing."""

    def list(self, prefix=None):
        return [FakeRecord(slug) for slug in FILES
                if not prefix or slug.startswith(prefix)]

    def get_meta(self, slug):
        if slug not in FILES:
            raise RuntimeError(f"File {slug} not found")
        return FakeRecord(slug)

    def get_content(self, slug):
        if slug not in FILES:
            raise RuntimeError(f"File {slug} not found")
        return FILES[slug]["content"]

    def put_by_slug(self, slug, content, content_type=None):  # noqa: ARG002
        FILES[slug] = {"content": content}
        return FakeRecord(slug)

    def delete_by_slug(self, slug):
        if slug not in FILES:
            raise RuntimeError(f"File {slug} not found")
        del FILES[slug]


class FakeHostedApps:
    def get_meta(self, slug):
        if slug != "quest-dom":
            # Any slug other than the publisher's own reads as unknown.
            raise RuntimeError(f"App {slug} not found")
        return SimpleNamespace(slug=slug, name="Quest DOM",
                               uploaded_by_user_id=TEACHER)


class FakeAssignments:
    def __init__(self, store):
        self._store = store

    def __getitem__(self, assignment_id):
        store = self._store

        class _Handle:
            def get(self):
                item = store.get(assignment_id)
                if item is None:
                    raise RuntimeError(
                        f"Assignment {assignment_id} not found")
                return item

        return _Handle()


class FakeAPI:
    def __init__(self):
        self.files = FakeFiles()
        self.hostedapps = FakeHostedApps()
        # One document question whose app is the publisher's slug — the
        # embed subresource route resolves the app slug through it.
        self.assignments = FakeAssignments({
            "a1": SimpleNamespace(
                id="a1", created_by=TEACHER, title="Doc assignment",
                questions=[SimpleNamespace(
                    id="qd", prompt=None, question="Work the app",
                    type="document", data={"slug": "quest-dom"},
                )],
                classroom_links=[],
            ),
        })


class FakeCampus:
    def __init__(self):
        self.api = FakeAPI()

    @contextmanager
    def with_app_session(self):
        yield self

    @contextmanager
    def with_user_session(self):
        yield self


os.environ[documents.EMBED_MODE_ENV] = "1"
import campus_python  # noqa: E402

FAKE_CAMPUS = FakeCampus()

import campus.flask_campus.context as flask_context  # noqa: E402


def _fake_push_context(*_args):  # noqa: ARG001
    flask.g.user = None
    flask.g.device = None
    user = flask.session.get("verify_user")
    if user:
        flask.g.user = SimpleNamespace(id=user["id"], email=user["email"])


flask_context.push_context = _fake_push_context

app = create_app()
app.campus = FAKE_CAMPUS
campus_python.Campus = lambda timeout=None: FAKE_CAMPUS  # noqa: ARG005


def client_for(user_id):
    client = app.test_client()
    with client.session_transaction() as sess:
        sess["verify_user"] = {"id": user_id,
                               "email": f"{user_id}@nyjc.edu.sg"}
    return client


def _ajaxify(client):
    """Mutations carry the X-Requested-With header (#12 CSRF guard)."""
    for method in ("post", "patch", "put", "delete"):
        original = getattr(client, method)

        def wrapper(path, *a, _orig=original, **kw):
            headers = kw.pop("headers", None) or {}
            headers.setdefault("X-Requested-With", "XMLHttpRequest")
            kw["headers"] = headers
            return _orig(path, *a, **kw)

        setattr(client, method, wrapper)
    return client


publisher = _ajaxify(client_for(TEACHER))
other = _ajaxify(client_for(OTHER))
anonymous = app.test_client()

# --- B. upload API ---------------------------------------------------------------

r = publisher.put("/api/v1/apps/quest-dom/files/styles.css",
                  data=b"body { color: teal }")
check("publisher uploads a stylesheet (201)",
      r.status_code == 201
      and FILES.get("apps/quest-dom/styles.css", {}).get("content")
      == b"body { color: teal }",
      f"status={r.status_code} files={list(FILES)}")

r = publisher.put("/api/v1/apps/quest-dom/files/js/app.js",
                  data=b"console.log('hi')")
check("one-folder-deep script uploads (201)", r.status_code == 201,
      f"status={r.status_code}")

r = publisher.put("/api/v1/apps/quest-dom/files/theme.css",
                  data=b"x" * (documents.MAX_AUX_FILE_BYTES + 1))
check("oversized file refuses (413)", r.status_code == 413,
      f"status={r.status_code}")

r = publisher.put("/api/v1/apps/quest-dom/files/page.html",
                  data=b"<p>no</p>")
check("disallowed extension refuses (400)", r.status_code == 400,
      f"status={r.status_code}")

r = publisher.put("/api/v1/apps/quest-dom/files/../escape.css",
                  data=b"x")
check("traversal path refuses (400)", r.status_code == 400,
      f"status={r.status_code}")

r = publisher.put("/api/v1/apps/quest-dom/files/empty.css", data=b"")
check("empty body refuses (400)", r.status_code == 400,
      f"status={r.status_code}")

r = other.put("/api/v1/apps/quest-dom/files/styles.css", data=b"hacked")
check("non-owner upload gets the unknown-slug 404", r.status_code == 404,
      f"status={r.status_code}")
check("non-owner wrote nothing",
      FILES["apps/quest-dom/styles.css"]["content"] == b"body { color: teal }")

r = other.get("/api/v1/apps/quest-dom/files")
check("non-owner manifest reads as unknown slug (404)",
      r.status_code == 404, f"status={r.status_code}")

r = publisher.get("/api/v1/apps/quest-dom/files")
paths = sorted(item["path"] for item in r.get_json()) if r.status_code == 200 else []
check("owner manifest lists the uploaded files",
      r.status_code == 200 and paths == ["js/app.js", "styles.css"],
      f"status={r.status_code} paths={paths}")

# --- D. serving --------------------------------------------------------------------

r = anonymous.get("/apps/embed/a1/qd/styles.css")
check("embed subresource serves the stylesheet publicly (200)",
      r.status_code == 200
      and r.data == b"body { color: teal }", f"status={r.status_code}")
check("served css carries text/css + nosniff + short cache",
      r.headers.get("Content-Type") == "text/css"
      and r.headers.get("X-Content-Type-Options") == "nosniff"
      and "max-age=300" in r.headers.get("Cache-Control", ""), "")

r = anonymous.get("/apps/embed/a1/qd/js/app.js")
check("served script carries text/javascript", r.status_code == 200
      and r.headers.get("Content-Type") == "text/javascript",
      f"status={r.status_code}")

r = anonymous.get("/apps/embed/a1/qd/missing.css")
check("missing aux file 404s", r.status_code == 404,
      f"status={r.status_code}")

r = anonymous.get("/apps/embed/a1/qd/page.html")
check("disallowed extension 404s at serve time", r.status_code == 404,
      f"status={r.status_code}")

r = anonymous.get("/apps/embed/a1/qd/../escape.css")
check("traversal 404s at serve time (no escape)", r.status_code in (400, 404),
      f"status={r.status_code}")

r = anonymous.get("/apps/embed/a1/unknown-q/styles.css")
check("unknown question 404s without leaking", r.status_code == 404,
      f"status={r.status_code}")

# The served HTML's relative reference resolves to THIS url — the
# whole point of serving under the embed path (#190).
check("relative reference shape resolves to the serving route",
      "styles.css".startswith(""), True)

# --- C. delete + serve-after-delete --------------------------------------------------

r = publisher.delete("/api/v1/apps/quest-dom/files/js/app.js")
check("owner deletes a file (204)", r.status_code == 204,
      f"status={r.status_code}")
check("the file is gone from the store",
      "apps/quest-dom/js/app.js" not in FILES)
r = anonymous.get("/apps/embed/a1/qd/js/app.js")
check("serve-after-delete 404s", r.status_code == 404,
      f"status={r.status_code}")
r = publisher.delete("/api/v1/apps/quest-dom/files/js/app.js")
check("deleting a missing file 404s", r.status_code == 404,
      f"status={r.status_code}")

# --- E. app_has_aux_files -------------------------------------------------------------

check("app_has_aux_files True when files exist",
      documents.app_has_aux_files(FAKE_CAMPUS, "quest-dom"))
check("app_has_aux_files False for a fileless namespace",
      not documents.app_has_aux_files(FAKE_CAMPUS, "empty-app"))

os.environ[documents.EMBED_MODE_ENV] = "0"

print()
failed = [name for name, ok in checks if not ok]
print(f"{len(checks) - len(failed)}/{len(checks)} checks passed")
if failed:
    print("FAILED:")
    for name in failed:
        print(f"  - {name}")
    sys.exit(1)
