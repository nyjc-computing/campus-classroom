"""Verify issue #200: the Submission page shows the student who submitted.

/submissions/<id> previously rendered no identity at all — a reviewer
(creator, co-tutor, or anyone arriving from a Classroom review chip)
landed on "Student Responses" + a status line with no email or name.
The fix resolves the identity server-side in submission_view and renders
"Student: <name> (<email>)" (email alone when no name resolves):

- email: always, from submission.student_id (campus ids ARE emails);
- name: campus users directory first (staff rows, self reads), then the
  Classroom roster of the assignment's linked courses on the viewer's
  connection (courses.students profile.name.fullName — the prod
  directory is staff-only, so the roster is the students' name source);
- both lookups degrade to email-only; a dying campus grant still
  propagates (the #98 re-auth contract).

No network and no real Campus/Google account are involved. The seams
are faked like verify_issue_105 does them (in-memory FakeCampus at
app.campus and the campus_python.Campus constructor, scripted
ClassroomClient.request, seeded verify_user sessions).

Covers:

1. Roster name shown for a student with no directory row.
2. Directory precedence: a directory row wins over the roster name.
3. No name anywhere (student not in the roster, no directory row):
   email alone, page still 200.
4. Bridge degradation (reviewer not connected; roster request fails):
   email alone, page still 200 — never a 500.
5. Owning student sees the same identity line on their own submission.
6. CampusSessionExpired from the directory lookup propagates (302 into
   the OAuth flow), NOT an email-only degrade.
7. course_students_name_map unit behavior: fullName extraction,
   no-email/no-name rows skipped, pagination.
8. ACL unchanged: a non-reviewer still 404s.

Usage: .venv/Scripts/python.exe scripts/verify_issue_200.py
"""

import os
import sys
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

# Repo root FIRST on sys.path (worktree trap: a borrowed venv resolves
# apps.classroom to the main checkout via its editable install).
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

# Test environment must be in place before apps.classroom imports (its
# load_dotenv() does not override variables that are already set).
os.environ["PUBLIC_URL"] = "http://localhost:5000"
os.environ["SECRET_KEY"] = "verify-issue-200-secret"
os.environ.setdefault("CLIENT_ID", "verify-client-id")
os.environ.setdefault("CLIENT_SECRET", "verify-client-secret")

import campus.flask_campus.context as flask_context  # noqa: E402
import campus_python  # noqa: E402
import flask  # noqa: E402

from apps.classroom import classroom_auth as cauth  # noqa: E402
from apps.classroom import create_app  # noqa: E402

# Production campus ids ARE the school email accounts (users.py: "The
# user's ID (their email account)") — so fixtures use email-shaped ids
# and seed id == email, the way live sessions look.
TEACHER = "teacher@nyjc.edu.sg"
STUDENT = "student@nyjc.edu.sg"
STUDENT2 = "student2@nyjc.edu.sg"
STUDENT3 = "student3@nyjc.edu.sg"
STUDENT_EXP = "student-exp@nyjc.edu.sg"
OTHER = "other@nyjc.edu.sg"

GRANT_SCOPES = list(cauth.CLASSROOM_SCOPES_MVP)

# --- fake Classroom backend ---------------------------------------------------

COURSES_BY_EMAIL: dict[str, list[dict]] = {}
TAUGHT_BY_EMAIL: dict[str, list[dict]] = {}
# course_id -> courses.students.list payload (page 1). A "p2" pageToken
# key serves the follow-up page (pagination coverage).
ROSTER_BY_COURSE: dict[str, dict] = {}
# Roster courses that fail the LIST call (the "Classroom down" degrade).
FAIL_ROSTER_COURSES: set[str] = set()


def _fake_classroom_request(self, method, path, *, params=None, json=None):  # noqa: ARG001
    """ClassroomClient.request stand-in: courses + students reads."""
    self._access_token()  # mirror the real flow: release before the call
    if path == "v1/courses":
        email = self._creds["email"]
        if params and params.get("teacherId") == "me":
            return {"courses": TAUGHT_BY_EMAIL.get(email, [])}
        return {"courses": COURSES_BY_EMAIL.get(email, [])}
    if path.endswith("/students") and method == "GET":
        course_id = path.split("/")[2]
        if course_id in FAIL_ROSTER_COURSES:
            raise cauth.ClassroomAPIError(500, "roster boom")
        page = ROSTER_BY_COURSE.get(course_id, {"students": []})
        if params and params.get("pageToken"):
            return ROSTER_BY_COURSE.get(params["pageToken"], {"students": []})
        return page
    raise AssertionError(f"unexpected Classroom call {method} {path!r}")


cauth.ClassroomClient.request = _fake_classroom_request

# --- fake Campus backend ------------------------------------------------------

CURRENT_EMAIL: str | None = None


class FakeBroker:
    """auth.broker stand-in: releases the scripted per-user grant."""

    def token(self, provider, integration, *, min_scopes=None):  # noqa: ARG002
        assert (provider, integration) == ("google", "classroom")
        if CURRENT_EMAIL in NOT_CONNECTED_EMAILS:
            raise cauth.NotConnectedError()
        return {
            "provider": "google.classroom",
            "user_id": CURRENT_EMAIL,
            "access_token": "broker-access-1",
            "token_type": "Bearer",
            "expires_in": 3600,
            "scope": " ".join(GRANT_SCOPES),
        }


class FakeUsers:
    """api.users stand-in: the campus users directory."""

    def __init__(self, directory):
        self._directory = directory
        self.calls: list[str] = []

    def get(self, user_id):
        self.calls.append(user_id)
        record = self._directory.get(user_id)
        if isinstance(record, Exception):
            raise record
        if record is None:
            raise RuntimeError(f"User not found: {user_id}")
        return dict(record)


class FakeAssignment:
    def __init__(self, id, created_by, title, created_at,
                 classroom_links=None):
        self.id = id
        self.created_by = created_by
        self.title = title
        self.created_at = created_at
        self.questions = [
            {"id": "q1", "question": "Sample?", "type": "free-response"},
        ]
        self.classroom_links = classroom_links or []

    def to_resource(self):
        return {
            "id": self.id,
            "created_by": self.created_by,
            "title": self.title,
            "created_at": self.created_at,
            "questions": self.questions,
            "classroom_links": [
                {"course_id": link.course_id, "coursework_id": link.coursework_id,
                 "attachment_id": None}
                for link in self.classroom_links
            ],
        }


class FakeSubmission:
    def __init__(self, id, assignment_id, student_id, course_id="course-1",
                 submitted_at=None):
        self.id = id
        self.assignment_id = assignment_id
        self.student_id = student_id
        self.course_id = course_id
        self.submitted_at = submitted_at
        self.responses = []
        self.feedback = []
        self.updated_at = "2026-11-12T00:00:00Z"

    def to_resource(self):
        return {
            "id": self.id,
            "assignment_id": self.assignment_id,
            "student_id": self.student_id,
            "course_id": self.course_id,
            "responses": self.responses,
            "feedback": self.feedback,
            "submitted_at": self.submitted_at,
            "updated_at": self.updated_at,
        }


class FakeAssignments:
    def __init__(self, store):
        self._store = store

    def list(self):
        return list(self._store.values())

    def __getitem__(self, assignment_id):
        record = self._store.get(assignment_id)
        if record is None:
            raise RuntimeError("Assignment not found")
        return SimpleNamespace(get=lambda: record)


class FakeSubmissions:
    def __init__(self, store):
        self._store = store

    def by_assignment(self, assignment_id):
        return [
            s for s in self._store.values()
            if s.assignment_id == assignment_id
        ]

    def __getitem__(self, submission_id):
        store = self._store

        class _Handle:
            def get(self):
                item = store.get(submission_id)
                if item is None:
                    raise RuntimeError("Submission not found")
                return item

        return _Handle()


class FakeAPI:
    def __init__(self, assignments, submissions, users):
        self.assignments = FakeAssignments(assignments)
        self.submissions = FakeSubmissions(submissions)
        self.users = users


class FakeCampus:
    """Stands in for campus_python.Campus; sessions yield self."""

    def __init__(self, assignments, submissions, users):
        self.api = FakeAPI(assignments, submissions, users)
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


NOT_CONNECTED_EMAILS = {"teacher2@nyjc.edu.sg"}

# The users directory: campus ids are emails; prod carries staff rows
# only. STUDENT2 has a row (with a name deliberately different from
# their roster name, to prove directory precedence); STUDENT and
# STUDENT3 do not (the realistic student case); STUDENT_EXP raises the
# stale-grant error class.
DIRECTORY: dict[str, object] = {
    STUDENT2: {"id": STUDENT2, "email": STUDENT2,
               "name": "Directory Name S2"},
    STUDENT_EXP: cauth.CampusSessionExpiredError(),
}

LINK = SimpleNamespace(course_id="course-1", coursework_id="cw-1")
ASSIGNMENTS = {
    "a-linked": FakeAssignment(
        "a-linked", TEACHER, "Algebra Worksheet", "2026-11-10T00:00:00Z",
        classroom_links=[LINK]),
    "a-nc": FakeAssignment(
        "a-nc", "teacher2@nyjc.edu.sg", "Degradation fixture",
        "2026-11-07T00:00:00Z",
        classroom_links=[SimpleNamespace(
            course_id="course-nc", coursework_id="cw-nc")]),
}

SUBMISSIONS = {
    "sub-1": FakeSubmission("sub-1", "a-linked", STUDENT,
                            submitted_at="2026-11-11T09:00:00Z"),
    "sub-2": FakeSubmission("sub-2", "a-linked", STUDENT2),
    "sub-3": FakeSubmission("sub-3", "a-linked", STUDENT3),
    "sub-exp": FakeSubmission("sub-exp", "a-linked", STUDENT_EXP),
    "sub-nc": FakeSubmission("sub-nc", "a-nc", STUDENT3),
}

FAKE_CAMPUS = FakeCampus(ASSIGNMENTS, SUBMISSIONS, FakeUsers(DIRECTORY))

# Courses + rosters. Roster rows carry profile.name.fullName where a
# Google-side name exists; STUDENT3's row has an email but NO name (the
# row must be skipped, not crash).
COURSES_BY_EMAIL[TEACHER] = [{"id": "course-1", "name": "17S1-CSC"}]
TAUGHT_BY_EMAIL[TEACHER] = [{"id": "course-1", "name": "17S1-CSC"}]
COURSES_BY_EMAIL[STUDENT] = [{"id": "course-1", "name": "17S1-CSC"}]
ROSTER_BY_COURSE["course-1"] = {
    "students": [
        {"profile": {"id": "gid-1", "emailAddress": STUDENT,
                     "name": {"fullName": "Roster Name S1"}}},
        {"profile": {"id": "gid-3", "emailAddress": STUDENT3}},
    ],
    "nextPageToken": "p2",
}
ROSTER_BY_COURSE["p2"] = {
    "students": [
        {"profile": {"id": "gid-2", "emailAddress": STUDENT2,
                     "name": {"fullName": "Roster Name S2"}}},
    ],
}

# --- app + login seam ---------------------------------------------------------

def _fake_push_context(*_args):
    flask.g.user = None
    flask.g.device = None
    user = flask.session.get("verify_user")
    if user:
        flask.g.user = SimpleNamespace(id=user["id"], email=user["email"])


flask_context.push_context = _fake_push_context

app = create_app()
app.campus = FAKE_CAMPUS
# _broker_release builds its own throwaway Campus per release (#92) —
# the constructor is the release-side seam; hand it FAKE_CAMPUS too.
campus_python.Campus = lambda timeout=None: FAKE_CAMPUS  # noqa: ARG005

failures = []


def check(name, cond, detail=""):
    print(("PASS  " if cond else "FAIL  ") + name
          + (f"  [{detail}]" if (detail and not cond) else ""))
    if not cond:
        failures.append(name)


def seed_user(client, user_id):
    with client.session_transaction() as sess:
        sess["verify_user"] = {"id": user_id, "email": user_id}


teacher_client = app.test_client()
seed_user(teacher_client, TEACHER)

student_client = app.test_client()
seed_user(student_client, STUDENT)

other_client = app.test_client()
seed_user(other_client, OTHER)

teacher2_client = app.test_client()
seed_user(teacher2_client, "teacher2@nyjc.edu.sg")

anonymous_client = app.test_client()


def consts(html):
    """Pull the two identity consts out of the page's inline script."""
    email = name = None
    for line in html.splitlines():
        stripped = line.strip()
        if stripped.startswith("const studentEmail = "):
            email = stripped.removeprefix("const studentEmail = ").rstrip(";")
        if stripped.startswith("const studentName = "):
            name = stripped.removeprefix("const studentName = ").rstrip(";")
    return email, name


# --- 1/2/3. identity resolution on the review page -----------------------------
print("== identity line on /submissions/<id> (#200) ==")

r = teacher_client.get("/submissions/sub-1")
html = r.get_data(as_text=True)
email, name = consts(html)
check("roster name + email render for a directory-absent student",
      r.status_code == 200
      and email == f'"{STUDENT}"'
      and name == '"Roster Name S1"'
      and "Student: ${escapeHtml(studentLabel)}" in html,
      f"status={r.status_code} email={email!r} name={name!r}")

FAKE_CAMPUS.api.users.calls.clear()
r = teacher_client.get("/submissions/sub-2")
html = r.get_data(as_text=True)
email, name = consts(html)
check("directory name wins over the roster name",
      r.status_code == 200
      and name == '"Directory Name S2"'
      and STUDENT2 in FAKE_CAMPUS.api.users.calls,
      f"status={r.status_code} name={name!r}")

r = teacher_client.get("/submissions/sub-3")
html = r.get_data(as_text=True)
email, name = consts(html)
check("no name anywhere degrades to the bare email, page stays 200",
      r.status_code == 200
      and email == f'"{STUDENT3}"'
      and name == "null"
      and "Student: ${escapeHtml(studentLabel)}" in html,
      f"status={r.status_code} name={name!r}")

# --- 4. bridge degradation -----------------------------------------------------
print("== degradation ==")

r = teacher2_client.get("/submissions/sub-nc")
html = r.get_data(as_text=True)
email, name = consts(html)
check("not-connected reviewer: email-only, never a 500",
      r.status_code == 200 and email == f'"{STUDENT3}"'
      and name == "null",
      f"status={r.status_code} name={name!r}")

FAIL_ROSTER_COURSES.add("course-1")
r = teacher_client.get("/submissions/sub-1")
html = r.get_data(as_text=True)
email, name = consts(html)
FAIL_ROSTER_COURSES.discard("course-1")
check("roster request failure: email-only, never a 500",
      r.status_code == 200
      and email == f'"{STUDENT}"' and name == "null",
      f"status={r.status_code} name={name!r}")

# --- 5. owning student ---------------------------------------------------------
print("== owning student ==")

r = student_client.get("/submissions/sub-1")
html = r.get_data(as_text=True)
email, name = consts(html)
check("the student sees the same identity line on their own submission",
      r.status_code == 200
      and email == f'"{STUDENT}"'
      and name == '"Roster Name S1"',
      f"status={r.status_code} name={name!r}")

# --- 6. expiry propagation -----------------------------------------------------
print("== #98 contract ==")

r = teacher_client.get("/submissions/sub-exp")
check("a dying campus grant redirects to re-auth (not an email-only 200)",
      r.status_code == 302 and "/login" in r.headers.get("Location", ""),
      f"status={r.status_code} location={r.headers.get('Location', '')!r}")

# --- 7. course_students_name_map unit behavior ----------------------------------
print("== course_students_name_map ==")

client = cauth.ClassroomClient(())
client._creds = {"email": TEACHER,
                 "access_token": "t", "expires_at": 9_999_999_999}
names = client.course_students_name_map("course-1")
check("fullName extraction, nameless rows skipped, two pages joined",
      names == {
          STUDENT: "Roster Name S1",
          STUDENT2: "Roster Name S2",
      },
      f"got {names!r}")

# --- 8. ACL regression ----------------------------------------------------------
print("== ACL unchanged ==")

r = other_client.get("/submissions/sub-1")
check("a non-reviewer still 404s",
      r.status_code == 404, f"status={r.status_code}")

r = anonymous_client.get("/submissions/sub-1")
check("anonymous still redirects to login",
      r.status_code in (301, 302), f"status={r.status_code}")

print()
if failures:
    print(f"FAILED ({len(failures)}): " + ", ".join(failures))
    sys.exit(1)
print("All checks passed.")
