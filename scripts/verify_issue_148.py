"""Verify the issue #148 fix: one broker ask per /a/{id} view; mirror
failures surface a reconnect CTA.

The 2026-11-24 prod journey investigation measured double-broker
/a/{id} views at 2.5-3.6 s (one hit 25.8 s): a view ran two
differently-scoped Classroom sessions (the review gate's taught check,
then the enrollment/mirror ask), each asking the broker separately.
PR #150 memoizes broker releases per request on flask.g (a cached
release satisfies a later demand its granted scopes cover; nothing
survives the request) and surfaces the submit mirror's outcome — the
share page now renders a reconnect CTA when the mirror reports
`failed_relink` (and a softer notice for `failed` /
`skipped_missing_scope`).

Checks (Classroom bridge faked at its two seams, CI-safe):

1. A student /a/{id} view asks the broker EXACTLY once (was two);
   a second view asks once again — the memo never leaks across
   requests. The owner's render-only preview asks ZERO times (the
   creator short-circuit in can_review).
2. The submit route passes the mirror outcome through in the
   response's "mirror" key (failed_relink / failed), and the share
   page statically carries the showMirrorNotice wiring (the reconnect
   CTA with the campus-profile integrations URL).

Usage: python scripts/verify_issue_148.py
"""

import os
import sys
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

# Test environment must be in place before apps.classroom imports (its
# load_dotenv() does not override variables that are already set).
os.environ["PUBLIC_URL"] = "http://localhost:5000"
os.environ["SECRET_KEY"] = "verify-issue-148-secret"
os.environ["CLIENT_ID"] = "verify-issue-148"
os.environ["CLIENT_SECRET"] = "verify-issue-148"

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

import campus.flask_campus.context as flask_context  # noqa: E402
import campus_python  # noqa: E402
import flask  # noqa: E402
from campus_python import errors as campus_errors  # noqa: E402

from apps.classroom import classroom_auth as cauth  # noqa: E402
from apps.classroom import (  # noqa: E402
    create_app,
    enrollment,
    submission_mirror,
)

# ---------------------------------------------------------------------------
# Fake Campus backend: in-memory assignments/submissions + call recording
# ---------------------------------------------------------------------------
TEACHER = "uid-user-teacher"  # a1's creator
STUDENT = "uid-user-student"  # in course-1, owns the submission

QUESTIONS = [{"id": "q1", "prompt": None, "question": "Root question"}]


class FakeAssignment:
    def __init__(self, id, created_by, title, questions=None):
        self.id = id
        self.created_by = created_by
        self.title = title
        self.questions = questions or []
        self.classroom_links = []
        self.created_at = "2026-11-20T00:00:00Z"

    def to_resource(self):
        return {
            "id": self.id, "created_by": self.created_by, "title": self.title,
            "description": None, "questions": self.questions,
            "classroom_links": [], "created_at": self.created_at,
        }


class FakeSubmission:
    def __init__(self, id, assignment_id, student_id, course_id="course-1"):
        self.id = id
        self.assignment_id = assignment_id
        self.student_id = student_id
        self.course_id = course_id
        self.responses = []
        self.feedback = []
        self.submitted_at = None

    def to_resource(self):
        return {
            "id": self.id, "assignment_id": self.assignment_id,
            "student_id": self.student_id, "course_id": self.course_id,
            "responses": self.responses, "feedback": self.feedback,
            "submitted_at": self.submitted_at,
        }


class FakeSubmissions:
    def __init__(self, store, calls):
        self._store = store
        self._calls = calls

    def __getitem__(self, submission_id):
        store, calls = self._store, self._calls

        class _Handle:
            def get(self):
                calls.append(("submissions.get", submission_id))
                item = store.get(submission_id)
                if item is None:
                    raise RuntimeError(f"Submission {submission_id} not found")
                return item

            def submit(self):
                item = store.get(submission_id)
                if item is None:
                    raise RuntimeError(f"Submission {submission_id} not found")
                item.submitted_at = "2026-11-20T01:00:00Z"

            def unsubmit(self):
                item = store.get(submission_id)
                if item is None:
                    raise RuntimeError(f"Submission {submission_id} not found")
                item.submitted_at = None

        return _Handle()

    def new(self, assignment_id, student_id, course_id, responses=None):
        self._calls.append(("submissions.new", assignment_id))
        submission_id = f"s-new-{len(self._store) + 1}"
        item = FakeSubmission(submission_id, assignment_id, student_id,
                              course_id)
        if responses:
            item.responses = responses
        self._store[submission_id] = item
        return item

    def list(self, assignment_id=None, student_id=None, course_id=None):
        return [
            s for s in self._store.values()
            if (assignment_id in (None, s.assignment_id))
            and (student_id in (None, s.student_id))
            and (course_id in (None, s.course_id))
        ]


class FakeAssignments:
    def __init__(self, store):
        self._store = store

    def __getitem__(self, assignment_id):
        store = self._store

        class _Handle:
            def get(self):
                item = store.get(assignment_id)
                if item is None:
                    raise RuntimeError(f"Assignment {assignment_id} not found")
                return item

        return _Handle()


class FakeAPI:
    def __init__(self, assignments, submissions):
        self.assignments = FakeAssignments(assignments)
        self.submissions = submissions


# --- Fake auth bridge seams ---------------------------------------------------
CURRENT_EMAIL: str | None = None
BROKER_ASKS: list[str] = []  # one entry per broker token release
COURSES_BY_EMAIL: dict[str, list[dict]] = {}

COURSES_READONLY = "https://www.googleapis.com/auth/classroom.courses.readonly"
# The real broker releases the user's connected grant AS-IS (the vault
# cap includes the mirror scope since campus#1095) — not just min_scopes.
# The full grant is what lets one release cover BOTH /a/ demands.
FULL_GRANT = [COURSES_READONLY, *cauth.CLASSROOM_SCOPES_MIRROR]
# Pre-#1095 grants lack the mirror scope; keyed per user email.
GRANTED_SCOPES_BY_EMAIL: dict[str, list[str]] = {}


class FakeBroker:
    """auth.broker stand-in that RECORDS every token release.

    The released identity is the REQUEST's signed-in user (flask.g),
    not whatever session nesting happens to be open — deterministic
    across the /a/ route's app-scope-first, user-scope-fallback reads.
    """

    def token(self, provider, integration, *, min_scopes=None):  # noqa: ARG002
        assert (provider, integration) == ("google", "classroom")
        email = getattr(flask.g.get("user"), "email", None) or CURRENT_EMAIL
        if email not in COURSES_BY_EMAIL:
            raise campus_errors.NotFoundError(
                404,
                f"No google.classroom credential for user {email}",
                details={},
            )
        BROKER_ASKS.append(email)
        return {
            "provider": "google.classroom",
            "user_id": email,
            "access_token": "broker-access-1",
            "token_type": "Bearer",
            "expires_in": 3600,
            "scope": " ".join(GRANTED_SCOPES_BY_EMAIL.get(email, FULL_GRANT)),
        }


def _fake_classroom_request(self, method, path, *, params=None, json=None):  # noqa: ARG001
    """ClassroomClient.request stand-in: courses.list honoring teacherId=me."""
    self._access_token()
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

    def __init__(self, assignments, submissions):
        self.api = FakeAPI(assignments, submissions)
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
    "a1": FakeAssignment("a1", TEACHER, "Algebra Worksheet",
                         questions=QUESTIONS),
}
SUBMISSIONS: dict = {}
FAKE_CAMPUS = FakeCampus(ASSIGNMENTS, FakeSubmissions(SUBMISSIONS, []))

cauth.ClassroomClient.request = _fake_classroom_request

TEACHER_EMAIL = f"{TEACHER}@nyjc.edu.sg"
STUDENT_EMAIL = f"{STUDENT}@nyjc.edu.sg"
STALE = "uid-user-stale"  # connected, but with a pre-#1095 grant
STALE_EMAIL = f"{STALE}@nyjc.edu.sg"

COURSES_BY_EMAIL.update({
    STUDENT_EMAIL: [{"id": "course-1", "name": "CampusClass",
                     "role": "STUDENT"}],
    TEACHER_EMAIL: [{"id": "course-1", "name": "CampusClass",
                     "role": "TEACHER"}],
    STALE_EMAIL: [{"id": "course-1", "name": "CampusClass",
                   "role": "STUDENT"}],
})
ASSIGNMENTS["a1"].classroom_links = [
    SimpleNamespace(course_id="course-1", coursework_id="cw-1")
]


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


student_client = _ajaxify(client_for(STUDENT))
teacher_client = client_for(TEACHER)

# --- 1. One broker ask per /a/{id} view ----------------------------------------
# The enrollment course cache (60s TTL) legitimately suppresses Classroom
# demands on repeat views, so clear it between scenarios — each check then
# measures the per-demand path the release memo serves.
enrollment._courses_cache.clear()

r = student_client.get("/a/a1")
asks_after_first = len(BROKER_ASKS)
check("student /a/a1 view renders (200)",
      r.status_code == 200, f"status={r.status_code}")
check("student /a/a1 view asks the broker EXACTLY once (was two pre-#150: "
      "the wider mirror demand is served from the first release)",
      asks_after_first == 1, f"broker_asks={BROKER_ASKS}")

enrollment._courses_cache.clear()
r = student_client.get("/a/a1")
check("a fresh view (cold cache) asks exactly once more (memo never leaks "
      "across requests)",
      len(BROKER_ASKS) == asks_after_first + 1,
      f"broker_asks={BROKER_ASKS}")

r = teacher_client.get("/a/a1")
check("owner preview renders (200) and asks the broker ZERO times "
      "(owners skip the enrollment block entirely)",
      r.status_code == 200 and len(BROKER_ASKS) == asks_after_first + 1,
      f"status={r.status_code} broker_asks={BROKER_ASKS}")

# --- 1b. A pre-#1095 grant correctly escapes the memo ---------------------------
# The memo must NOT serve a narrower cached release for a wider demand:
# a stale grant (no coursework.me) makes the /a/ student view re-ask and
# land on the reconnect gate (#141 contract, the reason the demand is wide).
GRANTED_SCOPES_BY_EMAIL[STALE_EMAIL] = [COURSES_READONLY]
stale_client = client_for(STALE)
enrollment._courses_cache.clear()
before_stale = len(BROKER_ASKS)
r = stale_client.get("/a/a1")
check("stale (pre-#1095) grant: /a/ view lands on the reconnect gate (403)",
      r.status_code == 403 and b"econnect" in r.data,
      f"status={r.status_code}")
check("stale grant: the wider demand was NOT served from the narrow cache "
      "(the view re-asked the broker twice: taught check + mirror demand)",
      len(BROKER_ASKS) == before_stale + 2,
      f"asks_before={before_stale} broker_asks={BROKER_ASKS}")
del GRANTED_SCOPES_BY_EMAIL[STALE_EMAIL]

# --- 2. The mirror outcome rides the submit response ----------------------------
r = student_client.post("/api/v1/submissions", json={
    "assignment_id": "a1", "course_id": "course-1",
    "responses": [{"question_id": "q1", "response_text": "my answer"}],
})
check("student creates a submission",
      r.status_code == 201, f"status={r.status_code}")
submission_id = r.get_json()["id"]

_original_mirror = submission_mirror.mirror_submit
try:
    submission_mirror.mirror_submit = (
        lambda assignment, updated: "failed_relink")  # noqa: ARG005
    r = student_client.post(f"/api/v1/submissions/{submission_id}/submit")
    check("submit with a failed_relink mirror answers 200 + relink status",
          r.status_code == 200
          and r.get_json().get("mirror") == "failed_relink",
          f"status={r.status_code} body={r.get_json()}")

    submission_mirror.mirror_submit = (
        lambda assignment, updated: "failed")  # noqa: ARG005
    r = student_client.post(f"/api/v1/submissions/{submission_id}/unsubmit")
    r = student_client.post(f"/api/v1/submissions/{submission_id}/submit")
    check("submit with a failed mirror answers 200 + failed status",
          r.status_code == 200 and r.get_json().get("mirror") == "failed",
          f"status={r.status_code} body={r.get_json()}")
finally:
    submission_mirror.mirror_submit = _original_mirror

# --- 3. Static: the reconnect CTA wiring is pinned -------------------------------
share_src = (Path(app.root_path) / "templates" / "assignments"
             / "share.html").read_text(encoding="utf-8")
check("share page carries the failed_relink reconnect CTA",
      "failed_relink" in share_src and "Reconnect Google Classroom" in share_src)
check("share page carries the softer failed/skipped notice",
      "skipped_missing_scope" in share_src)
check("the CTA links the campus-profile integrations URL",
      "profileIntegrationsUrl" in share_src)
mirror_src = (Path(app.root_path) / "submission_mirror.py").read_text(
    encoding="utf-8")
check("submission_mirror documents the failed_relink status",
      "failed_relink" in mirror_src)

print()
if failures:
    print(f"FAILED: {len(failures)} check(s): {failures}")
    raise SystemExit(1)
print("ALL CHECKS PASSED")
