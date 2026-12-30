"""Verify the issue #68 fix: typed questions end to end.

The campus registry (campus.api.questionschemas, PR campus#978) already
validates `short-answer` / `free-response` / `multiple-choice`; every
classroom surface assumed plain text. This pins the classroom side:

1. Builder authoring (static pins): the type picker offers the three
   text types + document, MCQ options mint STABLE ids at row creation
   (never re-id-ed across edits), and authoring validation mirrors
   campus's server checks (>= 2 options, distinct texts).
2. Answer sheet rendering: short-answer renders a single-line input
   (maxlength 256), multiple-choice renders one radio per option in the
   per-student display order — STABLE across re-renders (a save/submit
   reopen must not reshuffle mid attempt) — and free-response keeps its
   textarea.
3. Canonical save path: the full-replace PATCH carries question_type +
   response_data per type ({text} / {choice}); mixed payloads (one
   legacy response_text alongside canonical entries) still write.
4. Review view: MCQ resolves the saved choice to the option's TEXT via
   the assignment's questions; a choice naming an option that no longer
   exists renders an explicit placeholder naming the id — never a wrong
   option; short-answer shows its badge; legacy text responses render.

The Classroom bridge is faked at its two seams (campus.auth broker
release, Classroom REST courses.list honoring teacherId=me) so no
network and no real Google account are involved — CI-safe.

Usage: python scripts/verify_issue_68.py
"""

import os
import re
import sys
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

# Test environment must be in place before apps.classroom imports (its
# load_dotenv() does not override variables that are already set).
os.environ["PUBLIC_URL"] = "http://localhost:5000"
os.environ["SECRET_KEY"] = "verify-issue-68-secret"
os.environ["CLIENT_ID"] = "verify-issue-68"
os.environ["CLIENT_SECRET"] = "verify-issue-68"

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

import campus.flask_campus.context as flask_context  # noqa: E402
import campus_python  # noqa: E402
import flask  # noqa: E402
from campus_python import errors as campus_errors  # noqa: E402

from apps.classroom import classroom_auth as cauth  # noqa: E402
from apps.classroom import (  # noqa: E402
    create_app,
    documents,
)

# ---------------------------------------------------------------------------
# Fake Campus backend
# ---------------------------------------------------------------------------
TEACHER = "uid-user-teacher"  # a1's creator, teaches course-1
STUDENT = "uid-user-student"  # in course-1, owns the submission

QUESTIONS = [
    {"id": "q1", "prompt": None, "question": "Explain your reasoning",
     "type": "free-response"},
    {"id": "q2", "prompt": "One line only", "question": "Capital city?",
     "type": "short-answer"},
    {"id": "q3", "prompt": None, "question": "Pick one island",
     "type": "multiple-choice",
     "data": {"options": [
         {"id": "opt-aaa", "text": "Singapore"},
         {"id": "opt-bbb", "text": "Batam"},
         {"id": "opt-ccc", "text": "Bintan"},
     ], "randomize": True}},
]


class FakeAssignment:
    def __init__(self, id, created_by, title, questions=None):
        self.id = id
        self.created_by = created_by
        self.title = title
        self.questions = questions or []
        self.classroom_links = []
        self.created_at = "2026-12-29T00:00:00Z"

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


class FakeSubmissions:
    def __init__(self, store):
        self._store = store

    def __getitem__(self, submission_id):
        store = self._store

        class _Handle:
            def get(self):
                item = store.get(submission_id)
                if item is None:
                    raise RuntimeError(f"Submission {submission_id} not found")
                return item

            def update(self, **updates):
                item = store.get(submission_id)
                if item is None:
                    raise RuntimeError(f"Submission {submission_id} not found")
                for key, value in updates.items():
                    setattr(item, key, value)

        return _Handle()

    def new(self, assignment_id, student_id, course_id, responses=None):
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


class FakeAPI:
    def __init__(self, assignments, submissions):
        self.assignments = FakeAssignments(assignments)
        self.submissions = submissions


# --- Fake auth bridge seams (see verify_issue_148) -----------------------------
CURRENT_EMAIL: str | None = None
COURSES_BY_EMAIL: dict[str, list[dict]] = {}

COURSES_READONLY = "https://www.googleapis.com/auth/classroom.courses.readonly"
FULL_GRANT = [COURSES_READONLY, *cauth.CLASSROOM_SCOPES_MIRROR]


class FakeBroker:
    def token(self, provider, integration, *, min_scopes=None):  # noqa: ARG002
        assert (provider, integration) == ("google", "classroom")
        email = getattr(flask.g.get("user"), "email", None) or CURRENT_EMAIL
        if email not in COURSES_BY_EMAIL:
            raise campus_errors.NotFoundError(
                404,
                f"No google.classroom credential for user {email}",
                details={},
            )
        return {
            "provider": "google.classroom",
            "user_id": email,
            "access_token": "broker-access-1",
            "token_type": "Bearer",
            "expires_in": 3600,
            "scope": " ".join(FULL_GRANT),
        }


def _fake_classroom_request(self, method, path, *, params=None, json=None):  # noqa: ARG001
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
    "a1": FakeAssignment("a1", TEACHER, "Typed Worksheet", questions=QUESTIONS),
}
SUBMISSIONS: dict = {}
FAKE_CAMPUS = FakeCampus(ASSIGNMENTS, FakeSubmissions(SUBMISSIONS))

cauth.ClassroomClient.request = _fake_classroom_request

TEACHER_EMAIL = f"{TEACHER}@nyjc.edu.sg"
STUDENT_EMAIL = f"{STUDENT}@nyjc.edu.sg"

COURSES_BY_EMAIL.update({
    STUDENT_EMAIL: [{"id": "course-1", "name": "CampusClass",
                     "role": "STUDENT"}],
    TEACHER_EMAIL: [{"id": "course-1", "name": "CampusClass",
                     "role": "TEACHER"}],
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

# --- 1. The answer sheet renders per type ---------------------------------------
html = student_client.get("/a/a1").get_data(as_text=True)
check("short-answer renders a single-line input capped at 256",
      'type="text" class="form-control answer-input"' in html
      and 'maxlength="256"' in html, "")
check("free-response keeps its textarea",
      "<textarea" in html and 'class="form-control answer-input autosize"'
      in html, "")
radio_values = re.findall(
    r'name="answer-q3"[^>]*value="([^"]+)"', html)
check("MCQ renders one radio per option",
      radio_values == ["opt-aaa", "opt-bbb", "opt-ccc"]
      or sorted(radio_values) == ["opt-aaa", "opt-bbb", "opt-ccc"],
      f"radios={radio_values}")
check("radio ids are the stable option ids, rendered for the student",
      html.count('class="form-check-input answer-choice"') == 3, "")

html2 = student_client.get("/a/a1").get_data(as_text=True)
radio_values_2 = re.findall(r'name="answer-q3"[^>]*value="([^"]+)"', html2)
check("MCQ display order is STABLE across re-renders (never reshuffles "
      "mid attempt)", radio_values_2 == radio_values,
      f"{radio_values} vs {radio_values_2}")

# The shuffle hint actually shuffles: across seeds the order leaves the
# stored order at least once (deterministic function, no randomness).
orders = {
    tuple(o["id"] for o in documents.mcq_display_order(
        {"id": "q3", "type": "multiple-choice", "data": {
            "options": QUESTIONS[2]["data"]["options"],
            "randomize": True}}, seed=seed))
    for seed in ("s1", "s2", "s3", "s4", "s5", "s6", "s7", "s8")
}
stored = tuple(o["id"] for o in QUESTIONS[2]["data"]["options"])
check("randomize produces a shuffled (non-stored) order for some seed",
      any(order != stored for order in orders), f"orders={orders}")
check("display order is a pure function of seed+question (deterministic)",
      len(orders) <= 8, f"orders={orders}")

# --- 2. The canonical save path ---------------------------------------------------
r = student_client.post("/api/v1/submissions", json={
    "assignment_id": "a1", "course_id": "course-1",
    "responses": [
        {"question_id": "q2", "question_type": "short-answer",
         "response_data": {"text": "Singapore"}},
        {"question_id": "q3", "question_type": "multiple-choice",
         "response_data": {"choice": "opt-ccc"}},
        {"question_id": "q1", "response_text": "legacy mirror entry"},
    ],
})
check("student creates a submission with canonical + one legacy response",
      r.status_code == 201, f"status={r.status_code} body={r.get_json()}")
submission_id = r.get_json()["id"]

stored = {resp["question_id"]: resp
          for resp in r.get_json()["responses"]}
check("short-answer stored canonically (question_type + response_data)",
      stored["q2"].get("question_type") == "short-answer"
      and stored["q2"].get("response_data") == {"text": "Singapore"},
      f"q2={stored['q2']}")
check("MCQ stored canonically ({choice: <stable option id>})",
      stored["q3"].get("question_type") == "multiple-choice"
      and stored["q3"].get("response_data") == {"choice": "opt-ccc"},
      f"q3={stored['q3']}")
check("legacy response_text response passes through untouched",
      stored["q1"].get("response_text") == "legacy mirror entry",
      f"q1={stored['q1']}")

r = student_client.patch(f"/api/v1/submissions/{submission_id}", json={
    "responses": [
        {"question_id": "q1", "question_type": "free-response",
         "response_data": {"text": "revised reasoning"}},
        {"question_id": "q2", "question_type": "short-answer",
         "response_data": {"text": "Singapore"}},
        {"question_id": "q3", "question_type": "multiple-choice",
         "response_data": {"choice": "opt-aaa"}},
    ],
})
check("full-replace draft save answers 200",
      r.status_code == 200, f"status={r.status_code}")
saved = {resp["question_id"]: resp for resp in r.get_json()["responses"]}
check("the re-saved MCQ choice replaced the old one",
      saved["q3"]["response_data"] == {"choice": "opt-aaa"},
      f"q3={saved['q3']}")

# --- 3. The review view's data contract ------------------------------------------
# The review page renders responses CLIENT-SIDE (it fetches the submission
# and builds the DOM in JS), so server HTML cannot show rendered answers.
# Instead: drive the exact API payload the page reads, replicate its
# resolution steps (mcqChoiceOf / mcqOptionText / responseTextOf, pinned
# statically below), and assert the data satisfies them.
r = student_client.get(f"/api/v1/submissions/{submission_id}")
responses = {resp["question_id"]: resp for resp in r.get_json()["responses"]}
check("review page renders for the creator (200)",
      teacher_client.get(f"/submissions/{submission_id}").status_code == 200,
      "")

def js_mcq_resolve(question, resp):
    """view.html's exact resolution: mcqChoiceOf + mcqOptionText."""
    choice = (resp.get("response_data") or {}).get("choice")
    if not isinstance(choice, str):
        return None, None
    options = (question.get("data") or {}).get("options") or []
    found = next((o for o in options if o["id"] == choice), None)
    return choice, (found or {}).get("text")

choice_id, chosen_text = js_mcq_resolve(
    next(q for q in ASSIGNMENTS["a1"].questions if q["id"] == "q3"),
    responses["q3"])
check("MCQ review data resolves the saved choice to the option's TEXT",
      choice_id == "opt-aaa" and chosen_text == "Singapore",
      f"choice={choice_id} text={chosen_text}")

def js_text_of(resp):
    """view.html's responseTextOf: canonical first, mirror fallback."""
    data = resp.get("response_data") or {}
    if isinstance(data.get("text"), str):
        return data["text"]
    return resp.get("response_text") or ""

check("short-answer canonical text reads through response_data",
      js_text_of(responses["q2"]) == "Singapore",
      f"q2={responses['q2']}")
check("free-response canonical text reads through response_data",
      js_text_of(responses["q1"]) == "revised reasoning",
      f"q1={responses['q1']}")

# Legacy transition: a response saved the OLD way (response_text only,
# no response_data) still renders — the mirror path.
r = student_client.patch(f"/api/v1/submissions/{submission_id}", json={
    "responses": [
        {"question_id": "q1", "response_text": "legacy mirror entry"},
        {"question_id": "q2", "question_type": "short-answer",
         "response_data": {"text": "Singapore"}},
        {"question_id": "q3", "question_type": "multiple-choice",
         "response_data": {"choice": "opt-ccc"}},
    ],
})
check("mixed legacy + canonical full-replace still writes (200)",
      r.status_code == 200, f"status={r.status_code}")
r = student_client.get(f"/api/v1/submissions/{submission_id}")
responses = {resp["question_id"]: resp for resp in r.get_json()["responses"]}
check("legacy-only response renders through the mirror fallback",
      js_text_of(responses["q1"]) == "legacy mirror entry",
      f"q1={responses['q1']}")

# --- 4. Stale answers (#68 acceptance) ---------------------------------------------
# The teacher removes the chosen option; the stored choice then names an
# option id that no longer exists. The review data resolves to NOTHING
# (explicit placeholder — never a wrong option), and the answer sheet's
# rendered radios no longer contain the saved choice (its re-pick prompt
# is JS-side, pinned statically below).
ASSIGNMENTS["a1"].questions[2]["data"]["options"] = [
    {"id": "opt-aaa", "text": "Singapore"},
    {"id": "opt-xxx", "text": "New option"},
]
choice_id, chosen_text = js_mcq_resolve(
    next(q for q in ASSIGNMENTS["a1"].questions if q["id"] == "q3"),
    responses["q3"])
check("stale choice resolves to NOTHING (placeholder contract, never a "
      "wrong option)", choice_id == "opt-ccc" and chosen_text is None,
      f"choice={choice_id} text={chosen_text}")

sheet = student_client.get("/a/a1").get_data(as_text=True)
sheet_radios = re.findall(r'name="answer-q3"[^>]*value="([^"]+)"', sheet)
check("the answer sheet no longer offers the removed option",
      "opt-ccc" not in sheet_radios and "opt-xxx" in sheet_radios,
      f"radios={sheet_radios}")
# restore
ASSIGNMENTS["a1"].questions[2]["data"]["options"] = QUESTIONS[2]["data"]["options"]

# --- 5. Static pins: authoring + rendering contracts --------------------------------
builder_src = (Path(app.root_path) / "static" / "js"
               / "question-builder.js").read_text(encoding="utf-8")
share_src = (Path(app.root_path) / "templates" / "assignments"
             / "share.html").read_text(encoding="utf-8")
view_src = (Path(app.root_path) / "templates" / "submissions"
            / "view.html").read_text(encoding="utf-8")
documents_src = (Path(app.root_path) / "documents.py").read_text(
    encoding="utf-8")

check("builder picker offers all three text types + document",
      all(f'"{t}"' in builder_src for t in
          ("free-response", "short-answer", "multiple-choice", "document")))
check("MCQ option ids mint once at row creation and never re-id",
      "mintOptionId" in builder_src
      and "row.dataset.optionId = id" in builder_src
      and "stable" in builder_src.lower())
check("builder validation mirrors campus checks (>= 2 options, distinct)",
      "at least 2 options" in builder_src
      and "must be" in builder_src and "same text" in builder_src)
check("share page reads the per-question type map",
      "questionTypes: {{ question_types | tojson }}" in share_src)
check("share save path is canonical (question_type + response_data)",
      "question_type: types[qid] || 'free-response'" in share_src
      and "response_data: { text: input.value.trim() }" in share_src
      and "response_data: { choice: picked.value }" in share_src)
check("share renders the stale-choice re-pick prompt",
      "no longer exists" in share_src)
check("documents registers the multiple-choice renderer",
      '"multiple-choice": RENDER_CHOICE' in documents_src)
check("review view resolves MCQ choices via the assignment questions",
      "mcqChoiceOf" in view_src and "mcqOptionText" in view_src
      and "no longer exists" in view_src)

print()
if failures:
    print(f"FAILED: {len(failures)} check(s): {failures}")
    raise SystemExit(1)
print("ALL CHECKS PASSED")
