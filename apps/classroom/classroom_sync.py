"""apps.classroom.classroom_sync

Send-to-Classroom orchestration (issue #10, PRD §6.7 primary flow, GC-8).

For each Classroom course the teacher selected:

1. Check attachment eligibility via userProfiles.checkUserCapability
   (public preview; any API failure counts as ineligible — graceful
   degradation per PRD §6.7).
2. Eligible: create a draft CourseWork (no materials), then a
   CreateAddOnAttachment whose view URIs point at this deployment's
   /addon/teacher|student|review routes.
3. Ineligible: create the draft CourseWork with a Link Material pointing
   at the shareable /a/{assignment_id} page (students open content in a
   new tab). The URL pins its course (?course=<courseId>) so the share
   page (#14) keys each student's submission to the class they opened
   it from, even when an assignment is posted to several classes.
4. Persist the ClassroomLink in Campus (GC-8) via
   client.api.assignments[id].links.add — course_id + coursework_id
   always, attachment_id only when the add-on attachment exists.

One class failing never aborts the batch: every course gets an outcome
dict the picker UI renders per class. Re-sending to courses that are not
linked yet is allowed (retry after a partial failure); already-linked
courses are reported as already_linked, and the assignment's edit-lock
then applies as usual (routes/assignments.py).
"""

from __future__ import annotations

import base64

import campus.common.utils.url as campus_url

from . import classroom_auth as cauth
from . import text_render

# userProfiles.checkUserCapability capability gating attachment creation
# (PRD §6.7). Needs classroom.addons.teacher — already in the MVP connect
# set — and the V1_20240930_PREVIEW preview version (classroom_auth).
_CREATE_ADDON_CAPABILITY = "CREATE_ADD_ON_ATTACHMENT"

# Classroom CourseWork.description accepts at most 30,000 characters
# (courses.courseWork reference) — anything longer 400s the whole
# create, so a long staff description must be truncated defensively.
GC_DESCRIPTION_MAX = 30_000

# Stable outcome status values for the picker UI.
STATUS_ATTACHED = "attached"  # CourseWork + add-on attachment created
STATUS_LINKED = "linked"  # CourseWork with Link Material, no attachment
STATUS_ALREADY_LINKED = "already_linked"
STATUS_ERROR = "error"


def _share_url(assignment_id: str, course_id: str) -> str:
    """Absolute gated share URL for one course (the Link Material target).

    full_url_for = canonical origin (PUBLIC_URL) + flask.url_for, and
    url_for rides SCRIPT_NAME: behind campus-gateway this emits the
    namespaced /classroom/a/<id> — the gateway routes no bare /a, so a
    namespace-less material 404s (issue #204) — while the origin
    deployment keeps the root shape. The pinned course tells the share
    page (#14) which class a submission opened from.
    """
    return campus_url.full_url_for(
        "assignment_share", assignment_id=assignment_id, course=course_id)


def _view_uris() -> dict:
    """teacher/student/review view URIs for CreateAddOnAttachment.

    full_url_for keeps these on the canonical origin with the gateway
    namespace (Classroom iframes them from the public web; a bare
    /addon/* path 404s at campus.nyjc.app since the 2026-11-27 flip).
    Bare route URLs: Google Classroom appends courseId, itemId,
    attachmentId (and submissionId for review) itself when it iframes
    them. Real in-iframe context handling is session #4's scope.
    """
    return {
        "teacherViewUri": {"uri": campus_url.full_url_for("addon_teacher")},
        "studentViewUri": {"uri": campus_url.full_url_for("addon_student")},
        "studentWorkReviewUri": {
            "uri": campus_url.full_url_for("addon_review")},
    }


def _link_material(share_url: str, title: str) -> list[dict]:
    """CourseWork materials payload for the Link Material fallback."""
    return [{"link": {"url": share_url, "title": title}}]


def coursework_ui_link(course_id: str) -> str:
    """Deep link to a course's Classwork tab in the Classroom web UI.

    Teacher-facing — send outcomes point the teacher at where the
    (draft) post is actionable. Classroom encodes its ids base64url in
    web-UI URLs. The per-post shapes are wrong for drafts, verified
    live 2026-11-24 (JC1 HBL draft): Classroom's own alternateLink for
    a draft (/c/<course>/a/<coursework>/details) and the constructed
    /c/<course>/a/<coursework> both render the near-empty student
    details view until the teacher clicks Assign — the edit UI lives
    on the Classwork tab, where the draft is listed and clickable.
    """
    enc = base64.urlsafe_b64encode(course_id.encode()).decode().rstrip("=")
    return f"https://classroom.google.com/w/{enc}/t/all"


def coursework_description(description) -> str:
    """The Campus assignment description as a Classroom instruction.

    Classroom instructions are plain text, so staff markdown renders
    flattened (text_render.markdown_to_plain); overlong descriptions
    truncate at Classroom's cap rather than failing the whole create.
    """
    plain = text_render.markdown_to_plain(str(description))
    if len(plain) > GC_DESCRIPTION_MAX:
        plain = plain[:GC_DESCRIPTION_MAX - 1].rstrip() + "…"
    return plain


def send_assignment_to_classroom(
    campus_client,
    classroom: cauth.ClassroomClient,
    assignment,
    course_ids: list[str],
) -> list[dict]:
    """Post one Campus assignment to one or more Classroom courses.

    Args:
        campus_client: authenticated Campus user session (the open
            campus.with_user_session() context).
        classroom: ready ClassroomClient (the open with_classroom_session()
            context, granted the Send scopes).
        assignment: Campus Assignment resource
            (client.api.assignments[assignment_id].get()).
        course_ids: Classroom course IDs the teacher selected.

    Returns:
        One outcome dict per requested course (deduplicated, order kept):
        {course_id, status, coursework_id, attachment_id, message,
        coursework_url} — coursework_url lands the teacher on the
        course's Classwork tab in the Classroom web UI
    """
    links_by_course = {
        link.course_id: link for link in (assignment.classroom_links or [])
    }
    linked_course_ids = set(links_by_course)

    outcomes: list[dict] = []
    for course_id in dict.fromkeys(course_ids):  # dedupe, keep order
        if course_id in linked_course_ids:
            link = links_by_course[course_id]
            coursework_id = getattr(link, "coursework_id", None)
            outcomes.append({
                "course_id": course_id,
                "status": STATUS_ALREADY_LINKED,
                "coursework_id": coursework_id,
                "attachment_id": getattr(link, "attachment_id", None),
                "message": "This class already has this assignment posted.",
                "coursework_url": coursework_ui_link(course_id),
            })
            continue
        outcomes.append(_send_to_course(
            campus_client, classroom, assignment, course_id,
            _share_url(assignment.id, course_id),
        ))
    return outcomes


def _send_to_course(
    campus_client, classroom, assignment, course_id, share_url
) -> dict:
    """Send one assignment to one course; never raises for API failures."""
    base = {
        "course_id": course_id,
        "coursework_id": None,
        "attachment_id": None,
        "message": "",
    }

    eligible = classroom.check_user_capability(_CREATE_ADDON_CAPABILITY)
    coursework_body: dict = {
        "title": assignment.title,
        "state": "DRAFT",
        "workType": "ASSIGNMENT",
    }
    if assignment.description:
        coursework_body["description"] = coursework_description(
            assignment.description)
    if not eligible:
        coursework_body["materials"] = _link_material(share_url, assignment.title)

    try:
        coursework = classroom.coursework_create(course_id, coursework_body)
    except cauth.ClassroomAPIError as err:
        return {**base, "status": STATUS_ERROR, "message": err.message}
    coursework_id = coursework.get("id", "")
    if not coursework_id:
        return {
            **base,
            "status": STATUS_ERROR,
            "message": "Classroom did not return an assignment ID for the "
                       "created draft; nothing was linked.",
        }
    # The teacher lands on the Classwork tab, where the draft is
    # listed and editable — alternateLink (and the constructed per-post
    # URL) is the student details view, which renders near-empty while
    # the post is still a draft (verified live 2026-11-24).
    coursework_url = coursework_ui_link(course_id)

    attachment_id = None
    if eligible:
        try:
            attachment = classroom.addon_attachment_create(
                course_id, coursework_id,
                {"title": assignment.title, **_view_uris()},
            )
            attachment_id = attachment.get("id")
        except cauth.ClassroomAPIError as err:
            # The capability check passed but creation was refused — e.g.
            # the developer project is not Marketplace-approved yet
            # (session #3). Degrade to the Link Material fallback: patch
            # the link onto the existing draft and store the link without
            # attachment_id (the ClassroomLink model allows that).
            fallback_ok = _try_patch_link_material(
                classroom, course_id, coursework_id, share_url, assignment.title,
            )
            message = (
                f"Add-on attachment was refused ({err.message}); "
                + ("posted with the assignment link instead."
                   if fallback_ok else
                   "the assignment link could not be added — add it in "
                   "Classroom manually.")
            )
            return _persist_link(
                campus_client, assignment, course_id, coursework_id,
                None, STATUS_LINKED, message, coursework_url,
            )

    status = STATUS_ATTACHED if attachment_id else STATUS_LINKED
    return _persist_link(
        campus_client, assignment, course_id, coursework_id,
        attachment_id, status, base["message"], coursework_url,
    )


def _try_patch_link_material(
    classroom, course_id, coursework_id, share_url, title
) -> bool:
    """Best-effort: add a Link Material to an existing draft CourseWork."""
    try:
        classroom.coursework_patch(course_id, coursework_id, {
            "materials": _link_material(share_url, title),
        })
        return True
    except cauth.ClassroomAPIError:
        return False


def _persist_link(campus_client, assignment, course_id, coursework_id,
                  attachment_id, status, message, coursework_url) -> dict:
    """Store the ClassroomLink in Campus (GC-8) and shape the outcome."""
    try:
        campus_client.api.assignments[assignment.id].links.add(
            course_id=course_id,
            coursework_id=coursework_id,
            attachment_id=attachment_id,
        )
    except Exception as err:  # Campus failure must not lose the batch
        return {
            "course_id": course_id,
            "status": STATUS_ERROR,
            "coursework_id": coursework_id,
            "attachment_id": attachment_id,
            "message": f"Classroom accepted the draft but Campus could not "
                       f"record the link ({err}); retry sending to this "
                       "class may create a duplicate draft.",
            "coursework_url": coursework_url,
        }
    return {
        "course_id": course_id,
        "status": status,
        "coursework_id": coursework_id,
        "attachment_id": attachment_id,
        "message": message,
        "coursework_url": coursework_url,
    }
