"""Verify the issue #147 fix: /assignments/new is teachers-only.

The 2026-11-24 prod journey investigation saw six students receive the
creation page with HTTP 200 (week of 11-17→11-24). PR #151 gated both
layers:

- the PAGE route (apps/classroom/__init__.py) demands taught courses:
  a signed-in non-teacher with a live Classroom connection gets a plain
  403; a user with no google.classroom connection, or one whose grant
  predates the required scope, gets the share_connect page (403) with
  the reconnect reason where applicable;
- the CREATE route (POST /api/v1/assignments,
  apps/classroom/routes/assignments.py) runs the same gate BEFORE
  payload validation — fail-closed: an auth-bridge failure answers the
  502 envelope, never a create.

The Classroom bridge is faked at its two seams (campus.auth broker
release, Classroom REST courses.list honoring teacherId=me) so no
network and no real Google account are involved (CI-safe,
verify_issue_130 style).

Usage: python scripts/verify_issue_147.py
"""

import os
import sys
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

# Test environment must be in place before apps.classroom imports (its
# load_dotenv() does not override variables that are already set).
os.environ["PUBLIC_URL"] = "http://localhost:5000"
os.environ["SECRET_KEY"] = "verify-issue-147-secret"
os.environ["CLIENT_ID"] = "verify-issue-147"
os.environ["CLIENT_SECRET"] = "verify-issue-147"

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

import campus.flask_campus.context as flask_context  # noqa: E402
import campus_python  # noqa: E402
import flask  # noqa: E402
from campus_python import errors as campus_errors  # noqa: E402

from apps.classroom import classroom_auth as cauth  # noqa: E402
from apps.classroom import create_app  # noqa: E402

# ---------------------------------------------------------------------------
# Fake Campus backend: in-memory assignments + call recording
# ---------------------------------------------------------------------------
TEACHER = "uid-user-teacher"     # teaches course-1
STUDENT = "uid-user-student"     # student in course-1 (not a teacher)


class FakeAssignment:
    def __init__(self, id, created_by, title):
        self.id = id
        self.created_by = created_by
        self.title = title
        self.description = None
        self.questions = []
        self.classroom_links = []
        self.created_at = "2026-11-20T00:00:00Z"

    def to_resource(self):
        return {
            "id": self.id, "created_by": self.created_by, "title": self.title,
            "description": None, "questions": self.questions,
            "classroom_links": [], "created_at": self.created_at,
        }


class FakeAssignments:
    def __init__(self, store, calls):
        self._store = store
        self._calls = calls

    def __getitem__(self, assignment_id):
        store, calls = self._store, self._calls

        class _Handle:
            def get(self):
                calls.append(("assignments.get", assignment_id))
                item = store.get(assignment_id)
                if item is None:
                    raise RuntimeError(f"Assignment {assignment_id} not found")
                return item

        return _Handle()

    def new(self, title, description=None, questions=None,  # noqa: ARG002
            classroom_links=None):  # noqa: ARG002
        self._calls.append(("assignments.new", title))
        assignment_id = f"a-new-{len(self._store) + 1}"
        item = FakeAssignment(assignment_id, "uid-user-teacher", title)
        self._store[assignment_id] = item
        return item


class FakeAPI:
    def __init__(self, assignments):
        self.assignments = assignments


# --- Fake auth bridge seams ---------------------------------------------------
# Keyed by the signed-in user's email. BROKER_CONNECTED=False simulates
# no google.classroom connection (NotConnectedError); GRANTED_SCOPES=[]
# simulates a stale pre-mirror-scope grant (MissingClassroomScopesError);
# BRIDGE_DOWN=True makes every Classroom call raise ClassroomAPIError.

CURRENT_EMAIL: str | None = None
BROKER_CONNECTED_BY_EMAIL: dict[str, bool] = {}
GRANTED_SCOPES_BY_EMAIL: dict[str, list[str]] = {}
BRIDGE_DOWN_BY_EMAIL: dict[str, bool] = {}
COURSES_BY_EMAIL: dict[str, list[dict]] = {}

COURSES_READONLY = "https://www.googleapis.com/auth/classroom.courses.readonly"


class FakeBroker:
    """auth.broker stand-in: releases a courses.readonly-scoped token,
    404s (NotFoundError) when the user is scripted as disconnected."""

    def token(self, provider, integration, *, min_scopes=None):  # noqa: ARG002
        assert (provider, integration) == ("google", "classroom")
        email = CURRENT_EMAIL
        if not BROKER_CONNECTED_BY_EMAIL.get(email, True):
            raise campus_errors.NotFoundError(
                404,
                f"No google.classroom credential for user {email}",
                details={},
            )
        granted = GRANTED_SCOPES_BY_EMAIL.get(email, [COURSES_READONLY])
        return {
            "provider": "google.classroom",
            "user_id": email,
            "access_token": "broker-access-1",
            "token_type": "Bearer",
            "expires_in": 3600,
            "scope": " ".join(granted),
        }


def _fake_classroom_request(self, method, path, *, params=None, json=None):  # noqa: ARG001
    """ClassroomClient.request stand-in: courses.list honoring teacherId=me;
    raises ClassroomAPIError when the user's bridge is scripted down."""
    self._access_token()  # mirror the real flow: release before the call
    if BRIDGE_DOWN_BY_EMAIL.get(self._creds["email"]):
        raise cauth.ClassroomAPIError(503, "coursework backend unavailable")
    assert path == "v1/courses", f"unexpected Classroom path {path!r}"
    email = self._creds["email"]
    courses = COURSES_BY_EMAIL.get(email, [])
    if (params or {}).get("teacherId") == "me":
        courses = [c for c in courses if c.get("role") == "TEACHER"]
    return {"courses": [
        {k: v for k, v in c.items() if k != "role"} for c in courses
    ]}


class FakeCampus:
    """Stands in for campus_python.Campus; both session flavors yield self."""

    def __init__(self, assignments, calls):
        self.api = FakeAPI(FakeAssignments(assignments, calls))
        self.auth = SimpleNamespace(broker=FakeBroker())

    @contextmanager
    def with_app_session(self):
        yield self

    @contextmanager
    def with_user_session(self):
        global CURRENT_EMAIL
        CURRENT_EMAIL = getattr(flask.g.get("user"), "email", None)
        try:
            yield self
        finally:
            CURRENT_EMAIL = None


ASSIGNMENTS = {
    "a1": FakeAssignment("a1", TEACHER, "Existing Worksheet"),
}
CALLS: list = []
FAKE_CAMPUS = FakeCampus(ASSIGNMENTS, CALLS)

cauth.ClassroomClient.request = _fake_classroom_request

TEACHER_EMAIL = f"{TEACHER}@nyjc.edu.sg"
STUDENT_EMAIL = f"{STUDENT}@nyjc.edu.sg"

# Both are in course-1; only TEACHER as a teacher.
COURSES_BY_EMAIL.update({
    TEACHER_EMAIL: [{"id": "course-1", "name": "CampusClass",
                     "role": "TEACHER"}],
    STUDENT_EMAIL: [{"id": "course-1", "name": "CampusClass",
                     "role": "STUDENT"}],
})


# --- App with a faked Campus login ---------------------------------------------
def _fake_push_context(*_args):  # noqa: ARG001 (context seam patch; args unused)
    flask.g.user = None
    flask.g.device = None
    user = flask.session.get("verify_user")
    if user:
        flask.g.user = SimpleNamespace(id=user["id"], email=user["email"])


flask_context.push_context = _fake_push_context

app = create_app()
app.campus = FAKE_CAMPUS
campus_python.Campus = lambda timeout=None: FAKE_CAMPUS  # noqa: ARG005

failures = []


def check(name, cond, detail=""):
    print(("PASS  " if cond else "FAIL  ") + name
          + (f"  [{detail}]" if (detail and not cond) else ""))
    if not cond:
        failures.append(name)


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


teacher_client = _ajaxify(client_for(TEACHER))
student_client = _ajaxify(client_for(STUDENT))

# --- 1. The page route ---------------------------------------------------------
r = teacher_client.get("/assignments/new")
check("connected teacher gets the creation page (200)",
      r.status_code == 200 and b"question-builder" in r.data,
      f"status={r.status_code}")

r = student_client.get("/assignments/new")
check("connected student does NOT get the page (plain 403)",
      r.status_code == 403, f"status={r.status_code}")
check("the 403 leaks no creation form",
      b"question-builder" not in r.data)

NOTCONNECTED = "uid-user-nogc"
BROKER_CONNECTED_BY_EMAIL[f"{NOTCONNECTED}@nyjc.edu.sg"] = False
r = _ajaxify(client_for(NOTCONNECTED)).get("/assignments/new")
check("user with no Classroom connection gets the connect page (403)",
      r.status_code == 403
      and b"Connect your Google Classroom first" in r.data,
      f"status={r.status_code}")
del BROKER_CONNECTED_BY_EMAIL[f"{NOTCONNECTED}@nyjc.edu.sg"]

STALE = "uid-user-stale"
GRANTED_SCOPES_BY_EMAIL[f"{STALE}@nyjc.edu.sg"] = []
r = _ajaxify(client_for(STALE)).get("/assignments/new")
check("stale-scope user gets the reconnect page (403)",
      r.status_code == 403 and b"econnect" in r.data,
      f"status={r.status_code}")
del GRANTED_SCOPES_BY_EMAIL[f"{STALE}@nyjc.edu.sg"]

# --- 2. The create route: the gate precedes validation -------------------------
body = {"title": "Sneaky Assignment", "questions": []}

r = student_client.post("/api/v1/assignments", json=body)
check("student create answers 403 BEFORE payload validation",
      r.status_code == 403, f"status={r.status_code} body={r.get_json()}")
check("no assignment was created for the student",
      "assignments.new" not in [c[0] for c in CALLS], f"calls={CALLS}")

CALLS.clear()
r = teacher_client.post("/api/v1/assignments", json=body)
check("teacher create succeeds (201)",
      r.status_code == 201 and r.get_json()["title"] == "Sneaky Assignment",
      f"status={r.status_code} body={r.get_json()}")

# --- 3. Fail-closed: a bridge failure must not create --------------------------
DOWN = "uid-user-down"
CALLS.clear()
BRIDGE_DOWN_BY_EMAIL[f"{DOWN}@nyjc.edu.sg"] = True
r = _ajaxify(client_for(DOWN)).post("/api/v1/assignments", json=body)
check("auth-bridge failure on create answers the 502 envelope",
      r.status_code == 502 and "error" in (r.get_json() or {}),
      f"status={r.status_code} body={r.get_json()}")
check("no assignment was created on the bridge failure",
      "assignments.new" not in [c[0] for c in CALLS], f"calls={CALLS}")
del BRIDGE_DOWN_BY_EMAIL[f"{DOWN}@nyjc.edu.sg"]

# --- 4. Static: both gate sites pinned ------------------------------------------
init_src = (Path(app.root_path) / "__init__.py").read_text(encoding="utf-8")
routes_src = (Path(app.root_path) / "routes" / "assignments.py").read_text(
    encoding="utf-8")
page_slice = init_src[init_src.index('def create_assignment_page')
                      if 'def create_assignment_page' in init_src
                      else init_src.index('"/assignments/new"'):]
page_slice = page_slice[:page_slice.index("@app.") + 400]
create_slice = routes_src[routes_src.index("def api_create_assignment"):
                          routes_src.index("def api_get_assignment")]
check("page route gate is taught_courses",
      "enrollment.taught_courses()" in page_slice)
check("create route gate is taught_courses (fail-closed 502 nearby)",
      "enrollment.taught_courses()" in create_slice
      and "502" in create_slice)

print()
if failures:
    print(f"FAILED: {len(failures)} check(s): {failures}")
    raise SystemExit(1)
print("ALL CHECKS PASSED")
