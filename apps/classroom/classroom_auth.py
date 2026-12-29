"""apps.classroom.classroom_auth

Google Classroom auth bridge (issue #9; broker swap issue #30).

Campus.auth is the sole custodian of Google Classroom credentials (the
namespaced `google.classroom` integration; design campus#730 §2.4–2.5,
tracker campus#733). This module releases the signed-in user's Classroom
access token from campus.auth's token broker so other sessions can call
`with_classroom_session()` and get a ready Classroom API client.

Architecture (docs/auth-bridge.md has the full rationale):

- Token release: `with_classroom_session()` asks the campus.auth token
  broker through the client library (`auth.broker.token("google",
  "classroom", ...)`, api#82) inside the user's campus session
  (`campus.with_user_session()`, which resolves the campus bearer the
  broker requires and refreshes it when expired). The broker answers
  with a live access token, its expiry and its scope — never a refresh
  token. When it nears expiry the app simply asks the broker again
  (campus refreshes its stored credential silently server-side).
  Tokens live in memory for at most one request's duration; nothing is
  persisted anywhere.
- Connecting: the user grants the `google.classroom` integration once via
  the campus-profile integrations page (campus.auth's connect flow). This
  app has no connect UX of its own; NotConnectedError points there.
- Identity mapping is enforced campus-side at connect time (consenting
  Google email must equal the campus session user), so the release path
  needs no local identity check.
"""

from __future__ import annotations

import contextlib
import logging
import os
import time
from contextlib import contextmanager
from typing import Iterator

import campus_python
import flask
import requests
from campus_python.errors import (
    APIError as CampusClientError,
)
from campus_python.errors import (
    AuthenticationError as CampusAuthenticationError,
)
from campus_python.errors import (
    MalformedResponseError as CampusMalformedResponseError,
)
from campus_python.errors import (
    NotFoundError as CampusNotFoundError,
)

logger = logging.getLogger(__name__)


# --- Scope inventory (PRD §6.4 MVP set, issue #9) ---------------------------

# Identity scopes: not requested by any classroom call, but part of the
# google.classroom vault grant (enforced campus-side at connect), so they
# stay in the broker ask-floor below for documentation.
GOOGLE_IDENTITY_SCOPES = (
    "https://www.googleapis.com/auth/userinfo.email",
    "https://www.googleapis.com/auth/userinfo.profile",
)

# MVP Classroom scopes. Scope names are taken from the GCP "Data access"
# list (the canonical set), NOT the PRD §6.4 table — the PRD has two wrong
# names, found by Google at first real consent (issue #9 smoke test):
#   - "classroom.coursework.readonly" does not exist; the real scope is
#     "classroom.course-work.readonly" (hyphenated).
#   - "classroom.coursework.students.readonly" is a noncanonical alias of
#     "classroom.student-submissions.students.readonly" (requesting both is
#     rejected as redundant).
# courses.readonly is required for courses.list() (course pickers, the
# /classroom live check) despite not being in PRD §6.4's table — that
# table's post-MVP "classroom.courses" is the read-write scope.
# Still excluded (do NOT request): drive.readonly (Drive shortcuts),
# classroom.push-notifications (feedback release, session #16 — request
# incrementally when that lands).
CLASSROOM_SCOPES_MVP = (
    "https://www.googleapis.com/auth/classroom.courses.readonly",
    "https://www.googleapis.com/auth/classroom.addons.teacher",
    "https://www.googleapis.com/auth/classroom.addons.student",
    "https://www.googleapis.com/auth/classroom.course-work.readonly",
    "https://www.googleapis.com/auth/classroom.student-submissions.me.readonly",
    "https://www.googleapis.com/auth/classroom.student-submissions.students.readonly",
    "https://www.googleapis.com/auth/classroom.rosters.readonly",
)

# classroom.coursework.students (write) is needed by issue #10's
# Send-to-Classroom flow: courses.courseWork.create / .patch (draft
# CourseWork, Link Material) require it per the Classroom discovery doc —
# the MVP classroom.course-work.readonly is listing-only. PRD §6.4 defers
# it to post-MVP (feedback release needs it too, session #16), but
# CourseWork creation comes first, so it is a FEATURE scope: never
# requested at connect, demanded by the send flow via
# with_classroom_session(required_scopes=...) — a missing grant raises
# MissingClassroomScopesError. (The PRD §6.4 table's "classroom.courses"
# is course-level management — not needed here.)
#
# NOTE (issue #30, corrected 2026-10-03 on live verification): the dev
# vault's SCOPES cap turned out WIDER than first recorded — the profile
# connect grants 11 scopes (7 MVP + coursework.students + userinfo pair +
# openid) — so this scope IS grantable and the send flow works through the
# broker. The seam still does not ASK the broker for it (see
# _BROKER_ASKABLE below); it is enforced locally against the returned grant.
CLASSROOM_SCOPES_SEND = (
    "https://www.googleapis.com/auth/classroom.coursework.students",
)

# classroom.coursework.me is needed by issue #104's submission mirror:
# the STUDENT-side verbs courses.courseWork.studentSubmissions.turnIn /
# .reclaim / :modifyAttachments require it (scope coursework.me ONLY —
# the send flow's teacher-write coursework.students does not cover them;
# state/late are read-only to everyone). Same FEATURE-scope pattern as
# CLASSROOM_SCOPES_SEND: never requested at connect, demanded by the
# mirror via with_classroom_session(required_scopes=CLASSROOM_SCOPES_MIRROR)
# and enforced locally against the returned grant — a credential without
# it raises MissingClassroomScopesError, which the mirror degrades to a
# logged skip (campus#1095 tracks adding the scope to the vault cap and
# the GCP OAuth client so reconnects can grant it; until then the mirror
# simply stays skipped).
CLASSROOM_SCOPES_MIRROR = (
    "https://www.googleapis.com/auth/classroom.coursework.me",
)


# Refresh the access token this many seconds before it actually expires.
_EXPIRY_SKEW_SECONDS = 60

# courses.list pages followed before stopping (page size 100 → a 2000-course
# ceiling; a real school account never gets close, the cap only bounds a
# pathological token loop).
_COURSES_MAX_PAGES = 20

# Public preview version for userProfiles.checkUserCapability (PRD §6.7).
_CAPABILITY_PREVIEW_VERSION = "V1_20240930_PREVIEW"

_HTTP_TIMEOUT = 30

# Google Classroom REST API root (the only Google endpoint this app calls
# directly; tokens for it come from the campus.auth broker).
CLASSROOM_API_BASE = "https://classroom.googleapis.com"

# --- campus.auth token broker (issue #30, library resource api#82) -----------

# Scopes the broker may be ASKED for: the conservative floor (MVP +
# identity) plus the mirror scope (#104) — the one feature scope whose
# missing-scope answer the design wants broker-authoritative, because a
# MissingClassroomScopesError 403 there feeds the mirror's skip + flag
# (campus#1095 widens the vault cap so the ask succeeds after reconnect).
# Until that cap widening lands, asking for the mirror scope is rejected
# as 400 AUTH_INVALID_SCOPE → BrokerConfigError; the mirror maps that to
# the same designed skip (WARNING + skipped status) instead of failing
# loudly on every submit. SEND (coursework.students) stays OUT of the
# ask floor: its grant can never 403 as missing-scope (vault cap already
# covers it), so the local scope gate does that job just as correctly.
# Asking beyond a deployment's cap is a 400 AUTH_INVALID_SCOPE — a
# configuration bug, not a re-consent situation — so never widen this
# set beyond scopes a deployment's cap is expected to carry.
_BROKER_ASKABLE = (
    frozenset(CLASSROOM_SCOPES_MVP)
    | frozenset(GOOGLE_IDENTITY_SCOPES)
    | frozenset(CLASSROOM_SCOPES_MIRROR)
)

# campus-profile origins (the integrations/connect host). development is
# the Railway dev deployment; staging/production ride the production
# Railway host — the campus.nyjc.dev/.app subdomains this map once
# guessed were never provisioned in DNS (NXDOMAIN, probed 2026-11-20).
# CAMPUS_PROFILE_URL overrides explicitly.
_PROFILE_DEVELOPMENT_URL = "https://campus-profile-development.up.railway.app"
_PROFILE_URLS = {
    "development": _PROFILE_DEVELOPMENT_URL,
    "staging": "https://campus-profile.up.railway.app",
    "production": "https://campus-profile.up.railway.app",
}


def profile_integrations_url() -> str:
    """Origin of the campus-profile app that hosts the connect UX."""
    explicit = os.environ.get("CAMPUS_PROFILE_URL", "")
    if explicit:
        return explicit.rstrip("/")
    env_name = os.environ.get("ENV", os.environ.get("CAMPUS_ENV", "development"))
    return _PROFILE_URLS.get(env_name, _PROFILE_DEVELOPMENT_URL)


# --- Errors ------------------------------------------------------------------

class ClassroomAuthError(Exception):
    """Base class for auth-bridge failures.

    `message` is safe to show to users; `code` is a stable machine-readable
    identifier for JSON error responses. Nothing here should surface as a 500.
    """

    code = "classroom_auth_error"

    def __init__(self, message: str):
        super().__init__(message)
        self.message = message


class NotConnectedError(ClassroomAuthError):
    """campus.auth holds no google.classroom credential for the user."""

    code = "classroom_not_connected"

    def __init__(self):
        super().__init__(
            "This action needs a Google Classroom connection. Connect your "
            "Google account once on the Campus profile integrations page: "
            f"{profile_integrations_url()}/profile/integrations"
        )


class UpstreamConnectionRevokedError(ClassroomAuthError):
    """The user's stored Google grant was revoked at Google's side.

    campus.auth's silent refresh met invalid_grant ("Token has been
    expired or revoked" — a Google-account security event: password
    change, app-access revoke, Workspace admin action). The Campus
    sign-in is fine; only the GOOGLE connection is dead, so the remedy
    is a reconnect on the campus-profile integrations page — Campus
    re-login cannot fix it. Observed live 2026-12-01 (ong.jia.hao): the
    pre-UPSTREAM_GRANT_REVOKED contract surfaced this as a campus
    re-login prompt and the student looped.
    """

    code = "classroom_connection_revoked"

    def __init__(self):
        super().__init__(
            "Your Google Classroom connection was disconnected at "
            "Google's side (often caused by a recent password change). "
            "Reconnect Google Classroom on the Campus profile "
            "integrations page: "
            f"{profile_integrations_url()}/profile/integrations"
        )


class MissingClassroomScopesError(ClassroomAuthError):
    """The released credential lacks scopes the caller requires.

    `missing` scopes can be granted by reconnecting via the campus-profile
    integrations page (the dev vault's cap covers every scope this app
    asks for — verified 2026-10-03).
    """

    code = "classroom_missing_scopes"

    def __init__(self, missing: list[str], granted: list[str]):
        self.missing = list(missing)
        self.granted = list(granted)
        super().__init__(
            "Your Google account has not granted some Classroom permissions "
            "this action needs. Reconnect Google Classroom to grant them."
        )


class OAuthFlowError(ClassroomAuthError):
    """The campus.auth broker could not be reached or returned a response
    that does not carry a usable access token."""

    code = "classroom_oauth_flow_error"


class CampusSessionExpiredError(ClassroomAuthError):
    """The user's Campus login session cannot back a broker release.

    The broker requires a live campus bearer bound to the user; when none
    can be obtained (no login session, or the stored campus credential is
    gone/unrefreshable) the user must sign in to Campus again.
    """

    code = "campus_session_expired"

    def __init__(self):
        super().__init__(
            "Your Campus sign-in has expired. Sign in to Campus again."
        )


class BrokerConfigError(ClassroomAuthError):
    """campus.auth rejected the release as a caller/configuration error.

    Raised for 400 AUTH_INVALID_SCOPE (min_scopes vs allowlist/vault cap)
    and 403 bridge-guard denials (client flags): deployment configuration
    bugs, logged loudly at the raise site, never swallowed.
    """

    code = "classroom_broker_config"


class ClassroomAPIError(ClassroomAuthError):
    """A Classroom REST API call failed after any token-refresh retry."""

    code = "classroom_api_error"

    def __init__(self, status_code: int, detail: str):
        self.status_code = status_code
        super().__init__(f"Classroom API call failed ({status_code}): {detail}")


def missing_scopes(required, granted) -> list[str]:
    """Scopes in `required` that are absent from `granted` (order-stable)."""
    granted_set = set(granted or ())
    return [scope for scope in required if scope not in granted_set]


# --- campus.auth broker access (issue #30, library resource api#82) -----------

def _broker_error(err: CampusClientError) -> ClassroomAuthError:
    """Translate a library APIError from the broker release into the app
    error the routes translate for users (issue #30 semantics preserved):

        404 no connected credential   -> NotConnectedError (profile pointer)
        401 bad/expired campus bearer -> CampusSessionExpiredError (re-login)
        UPSTREAM_GRANT_REVOKED        -> UpstreamConnectionRevokedError:
            the user's GOOGLE grant was revoked at the provider
            (password change, app-access revoke) — reconnect, never
            re-login (2026-12-01 live case)
        400 oauth invalid_grant       -> CampusSessionExpiredError: the
            login session or the stored campus grant is gone/expired
            (#98) — re-login, not a configuration bug
        403 + details.missing_scopes  -> MissingClassroomScopesError
        400 AUTH_INVALID_SCOPE / other 403 -> BrokerConfigError, logged
            loudly: an allowlist/vault-cap/bridge-flag mismatch is a
            deployment configuration bug and must not be swallowed.
    """
    if isinstance(err, CampusNotFoundError):
        return NotConnectedError()
    if isinstance(err, CampusAuthenticationError):
        return CampusSessionExpiredError()
    if err.error == "UPSTREAM_GRANT_REVOKED":
        # campus.auth's silent refresh met invalid_grant at the upstream
        # provider: the user's GOOGLE grant was revoked there (password
        # change, app-access revoke, Workspace action). Reconnect, not
        # re-login — mapping this to CampusSessionExpiredError (as the
        # bare invalid_grant below does for the campus bearer mint) sent
        # affected students into Campus re-login loops (2026-12-01).
        return UpstreamConnectionRevokedError()
    if err.oauth_error == "invalid_grant":
        # The login-session token route refused to mint the campus
        # bearer the broker release runs under: the login session or
        # the stored campus grant is gone/expired (#98). Not a
        # configuration problem — the same remedy as a 401, sign in
        # to Campus again.
        return CampusSessionExpiredError()
    missing = (err.details or {}).get("missing_scopes")
    if missing:
        return MissingClassroomScopesError(list(missing), [])
    flask.current_app.logger.error(
        "campus.auth broker rejected the google.classroom release "
        "(HTTP %s, %s): %s",
        err.status_code, err.error or "no error code", err,
    )
    return BrokerConfigError(
        "Campus refused the Classroom token request "
        f"(HTTP {err.status_code}, {err.error or 'no error code'}); this is a "
        "deployment configuration problem."
    )


def _broker_release(min_scopes: list[str]) -> dict:
    """Release the user's google.classroom token via the client library.

    `campus.with_user_session()` supplies the campus bearer the broker
    requires, refreshing an expired one itself — the dance the retired
    `_campus_bearer()` used to hand-roll. Transport failures and
    unusable releases map to OAuthFlowError; APIErrors go through
    `_broker_error` so callers keep their issue #30 error contract.

    The broker session runs on a THROWAWAY Campus instance, not the
    app-wide one. Two reasons — one historical, one structural:

    - Historical (#92): a nested session's teardown used to reset the
      shared clients to app credentials, stripping the route's user
      bearer mid-request (fixed in campus-api-python#159; this repo
      pins SDK >= 0.7.1, so nesting is safe again).
    - Structural (why the throwaway STAYS even with #159 fixed): the
      token mint at with_user_session() ENTRY must authenticate as the
      client (Basic), never with a session bearer — the login-session
      token route denies user principals outright (campus#963/A10;
      verified live 2026-11-10: bearer-only mint -> 403 FORBIDDEN).

      Since campus-api-python 0.11.1 (#189) the bearer is CONTEXT-local,
      not instance-local, so a fresh instance alone no longer helped:
      created inside a route's campus_session.user_session() block —
      where the save, submit and export routes run their enrollment
      gate — a session inherited the outer user's bearer and its mint
      403'd (#168; prod 2026-11-27). 0.11.3 (campus-api-python#193,
      PR #194) suspends the override at the entry mint, and the #172
      app-side shim (_context_bearer_suspended) was dropped once that
      was pinned. tests/test_broker_release_isolation.py keeps the
      contract enforced: if a future SDK regression reintroduces a
      bearer-carried entry mint, it fails loudly here.
    """
    campus = campus_python.Campus(timeout=60)

    def _release_once() -> dict:
        with campus.with_user_session() as client:
            return client.auth.broker.token(
                "google", "classroom", min_scopes=min_scopes or None,
            )

    try:
        try:
            data = _release_once()
        except CampusClientError as err:
            if (err.oauth_error or "") != "invalid_grant":
                raise
            # A transient failure on the auth service's token store
            # surfaces with the exact invalid_grant a dead grant
            # produces (#98 investigation, 2026-11-10): retry the mint
            # once before translating — a grant that is genuinely gone
            # fails the retry too and lands in _broker_error as usual.
            logger.warning(
                "Campus grant mint rejected (%s: %s) during the broker "
                "release; retrying once before surfacing re-auth (#98)",
                err.oauth_error, err,
            )
            data = _release_once()
    except CampusMalformedResponseError as err:
        raise OAuthFlowError(
            "Campus token broker returned a malformed response."
        ) from err
    except CampusClientError as err:
        raise _broker_error(err) from err
    except requests.RequestException as err:
        raise OAuthFlowError(
            "Could not reach the Campus token broker; try again shortly."
        ) from err

    if not isinstance(data, dict) or not data.get("access_token"):
        raise OAuthFlowError(
            "Campus token broker returned a malformed response."
        )
    return data


def _request_release_cache() -> list[dict]:
    """Broker releases reused within one request, on flask.g.

    A /a/{id} view runs two differently-scoped Classroom sessions (the
    review gate's taught check, then the enrollment/mirror ask); without
    this each asked the broker separately — ~0.3–0.7 s per round trip,
    and double-broker views measured 2.5–3.6 s end-to-end (2026-11-24
    journey investigation, classroom#148). A cached release satisfies a
    later demand when its granted scopes cover the demand; nothing
    survives the request.
    """
    cache = getattr(flask.g, "_classroom_broker_releases", None)
    if cache is None:
        cache = []
        flask.g._classroom_broker_releases = cache
    return cache


def _cached_release(min_scopes: list[str]) -> dict | None:
    """A live cached release whose granted scopes cover min_scopes.

    None outside a request context (fixtures, scripts): nothing is
    cached or served without a request to scope the cache to.
    """
    try:
        cache = _request_release_cache()
    except RuntimeError:
        return None
    demanded = set(min_scopes)
    now = time.time()
    for creds in cache:
        if now >= float(creds["expires_at"]) - _EXPIRY_SKEW_SECONDS:
            continue
        if demanded <= set(creds["scopes"]):
            return creds
    return None


def _remember_release(creds: dict) -> None:
    """Cache a fresh release for sibling demands in the same request."""
    with contextlib.suppress(RuntimeError):
        _request_release_cache().append(creds)


def drop_cached_releases() -> None:
    """Forget this request's cached releases.

    Called when Google rejects a cached token with a 401: every cached
    release derives from the same grant, so all of them are suspect and
    the next demand must ask the broker fresh.
    """
    with contextlib.suppress(RuntimeError):
        _request_release_cache().clear()


def fetch_broker_credential(min_scopes: list[str] | None = None) -> dict:
    """One broker release as a credential dict, for in-memory use only.

    `min_scopes=None` returns the user's connected grant as-is (allowlist-
    gated campus-side) — what the /classroom status page shows. A list
    enforces the minimum on the broker. Never persisted: the caller holds
    the token until `expires_in` at most, then asks the broker again.

    Releases are memoized per request (classroom#148): a later demand
    whose min_scopes the cached release's granted scopes already cover is
    served from flask.g instead of a second broker round trip. Only an
    explicit scope demand serves from the cache — the `min_scopes=None`
    grant view always asks, so the status page shows the real grant.
    """
    demanded = list(min_scopes or [])
    if demanded:
        cached = _cached_release(demanded)
        if cached is not None:
            return cached
    data = _broker_release(demanded)
    access_token = data.get("access_token") if isinstance(data, dict) else None
    if not access_token:
        raise OAuthFlowError("Campus token broker returned a malformed response.")
    creds = {
        "access_token": str(access_token),
        "expires_at": time.time() + max(int(data.get("expires_in") or 0), 0),
        "scopes": sorted(str(data.get("scope") or "").split()),
        "email": str(data.get("user_id") or ""),
    }
    _remember_release(creds)
    return creds


# --- Classroom API client ------------------------------------------------------

class ClassroomClient:
    """Minimal Google Classroom REST client backed by the campus.auth broker.

    Holds one released access token in memory; asks the broker again when
    it nears expiry or after a 401 (campus refreshes its stored credential
    server-side — no refresh token ever reaches this app, and nothing is
    persisted). Other sessions add typed methods as needed; `request()`
    covers everything else.
    """

    def __init__(self, required: tuple[str, ...] = ()):
        self._required = tuple(required)
        self._creds: dict | None = None

    # -- token handling --

    def _ensure_token(self) -> None:
        """Release (or re-release) a broker token, then gate required scopes.

        The broker is asked only for the conservative floor
        (_BROKER_ASKABLE, see the comment there); any further requirement
        (feature scopes) is checked locally against the returned grant.
        """
        if (self._creds is not None
                and time.time()
                < float(self._creds["expires_at"]) - _EXPIRY_SKEW_SECONDS):
            return
        ask = [scope for scope in self._required if scope in _BROKER_ASKABLE]
        creds = fetch_broker_credential(ask)
        if self._required:
            missing = missing_scopes(self._required, creds["scopes"])
            if missing:
                raise MissingClassroomScopesError(missing, creds["scopes"])
        self._creds = creds

    def _access_token(self) -> str:
        self._ensure_token()
        return self._creds["access_token"]

    def close(self) -> None:
        """Nothing to persist: broker tokens are never stored."""

    # -- API calls --

    def request(self, method: str, path: str, *, params=None, json=None):
        """Call a Classroom REST endpoint; returns the decoded JSON body.

        `path` is relative to the API base, e.g. "v1/courses".
        """
        url = f"{CLASSROOM_API_BASE}/{path.lstrip('/')}"
        for attempt in (1, 2):
            resp = requests.request(
                method,
                url,
                params=params,
                json=json,
                headers={
                    "Authorization": f"Bearer {self._access_token()}",
                    "Content-Type": "application/json",
                },
                timeout=_HTTP_TIMEOUT,
            )
            if resp.status_code == 401 and attempt == 1:
                # Access token revoked/expired server-side ahead of
                # schedule: release a fresh one from the broker, retry once.
                self._creds = None
                # A cached release served this token — drop the request's
                # whole cache, or the retry would be served the same token.
                drop_cached_releases()
                continue
            break
        if not resp.ok:
            raise ClassroomAPIError(resp.status_code, resp.text[:500])
        return resp.json() if resp.content else {}

    def courses_list(
        self, *, page_size: int = 30, teacher_only: bool = False
    ) -> list[dict]:
        """List the user's Classroom courses (courses.list).

        `teacher_only` uses teacherId=me — courses.list has no `teacherMe`
        parameter (Google rejects it with 400 INVALID_ARGUMENT; found by the
        issue #10 smoke test against the real API). Follows nextPageToken
        (capped at _COURSES_MAX_PAGES): enrollment matching and the #14
        listing must see courses beyond the first page.
        """
        params: dict = {"pageSize": min(page_size, 100)}
        if teacher_only:
            params["teacherId"] = "me"
        courses: list[dict] = []
        for _ in range(_COURSES_MAX_PAGES):
            data = self.request("GET", "v1/courses", params=params)
            courses.extend(data.get("courses", []))
            next_token = data.get("nextPageToken")
            if not next_token:
                return courses
            params["pageToken"] = next_token
        return courses

    # -- Send-to-Classroom (issue #10, PRD §6.7) --

    def check_user_capability(self, capability: str) -> bool:
        """userProfiles.checkUserCapability (public preview).

        Returns the `allowed` flag. An API failure means "cannot answer"
        rather than "allowed", and per PRD §6.7 unavailability degrades to
        the Link Material fallback — so errors return False, never raise.
        """
        try:
            data = self.request(
                "POST",
                "v1/userProfiles/me:checkUserCapability",
                params={"previewVersion": _CAPABILITY_PREVIEW_VERSION},
                json={"capability": capability},
            )
        except ClassroomAPIError:
            return False
        return bool(data.get("allowed", False))

    def coursework_create(self, course_id: str, body: dict) -> dict:
        """Create a CourseWork post (courses.courseWork.create)."""
        return self.request("POST", f"v1/courses/{course_id}/courseWork", json=body)

    def coursework_get(self, course_id: str, coursework_id: str) -> dict:
        """Fetch one CourseWork post (courses.courseWork.get).

        #105's dashboard badges read its `state`: Send-to-Classroom
        creates the post as a DRAFT that students cannot see until the
        teacher clicks Assign in the Classroom UI.
        """
        return self.request(
            "GET", f"v1/courses/{course_id}/courseWork/{coursework_id}"
        )

    def coursework_patch(self, course_id: str, coursework_id: str, body: dict) -> dict:
        """Update mutable CourseWork fields (courses.courseWork.patch)."""
        return self.request(
            "PATCH", f"v1/courses/{course_id}/courseWork/{coursework_id}", json=body
        )

    def addon_attachment_create(
            self, course_id: str, coursework_id: str, body: dict,
    ) -> dict:
        """Create an add-on attachment under a CourseWork post
        (courses.courseWork.addOnAttachments.create; addOnToken is optional
        for partner-first creation)."""
        return self.request(
            "POST",
            f"v1/courses/{course_id}/courseWork/{coursework_id}/addOnAttachments",
            json=body,
        )

    # -- Submission mirror (issue #104) --

    # All four methods run on the OWNING STUDENT's released credential
    # (with_classroom_session(required_scopes=CLASSROOM_SCOPES_MIRROR)):
    # turnIn/reclaim are student-only verbs (scope coursework.me ONLY)
    # and modifyAttachments is allowed to the owning student too.
    # teachers would use .patch/.return instead — not needed here.

    def student_submissions_list(
            self, course_id: str, coursework_id: str,
    ) -> list[dict]:
        """List the caller's student submissions for one CourseWork
        (courses.courseWork.studentSubmissions.list with userId=me —
        Classroom resolves 'me' against the released token's user, which
        is the owning student; a student can only ever see their own
        submission). Follows nextPageToken, capped like courses_list.
        """
        params: dict = {"userId": "me"}
        submissions: list[dict] = []
        for _ in range(_COURSES_MAX_PAGES):
            data = self.request(
                "GET",
                f"v1/courses/{course_id}/courseWork/{coursework_id}"
                f"/studentSubmissions",
                params=params,
            )
            submissions.extend(data.get("studentSubmissions", []))
            next_token = data.get("nextPageToken")
            if not next_token:
                return submissions
            params["pageToken"] = next_token
        return submissions

    def student_submissions_list_all(
            self, course_id: str, coursework_id: str,
    ) -> list[dict]:
        """List EVERY student's submission for one CourseWork (staff view).

        Same endpoint as student_submissions_list but without the
        userId filter: a caller holding
        classroom.student-submissions.students.readonly (in
        CLASSROOM_SCOPES_MVP, so the default connect grant suffices)
        sees the whole course's rows. Runs on the VIEWING STAFF's
        released credential. Follows nextPageToken, capped like
        courses_list.
        """
        params: dict = {}
        submissions: list[dict] = []
        for _ in range(_COURSES_MAX_PAGES):
            data = self.request(
                "GET",
                f"v1/courses/{course_id}/courseWork/{coursework_id}"
                f"/studentSubmissions",
                params=params,
            )
            submissions.extend(data.get("studentSubmissions", []))
            next_token = data.get("nextPageToken")
            if not next_token:
                return submissions
            params["pageToken"] = next_token
        return submissions

    def course_students_email_map(self, course_id: str) -> dict[str, str]:
        """Google student id -> school email for one course's roster
        (courses.students.list; classroom.rosters.readonly, in
        CLASSROOM_SCOPES_MVP).

        The join key between Classroom studentSubmissions (whose
        `userId` is Google's obfuscated id) and Campus submissions
        (keyed by the student's school email). Follows nextPageToken,
        capped like courses_list.
        """
        params: dict = {}
        mapping: dict[str, str] = {}
        for _ in range(_COURSES_MAX_PAGES):
            data = self.request(
                "GET",
                f"v1/courses/{course_id}/students",
                params=params,
            )
            for student in data.get("students", []):
                profile = student.get("profile") or {}
                if profile.get("id") and profile.get("emailAddress"):
                    mapping[profile["id"]] = profile["emailAddress"]
            next_token = data.get("nextPageToken")
            if not next_token:
                return mapping
            params["pageToken"] = next_token
        return mapping

    def course_students_name_map(self, course_id: str) -> dict[str, str]:
        """School email -> Google profile full name for one course's
        roster (same courses.students.list call as the email map;
        classroom.rosters.readonly, in CLASSROOM_SCOPES_MVP).

        The student display name for review surfaces (#200): the campus
        users directory carries staff rows only, so the Classroom
        roster is the authoritative name source for students. Students
        absent from the roster simply miss the map. Follows
        nextPageToken, capped like courses_list.
        """
        params: dict = {}
        names: dict[str, str] = {}
        for _ in range(_COURSES_MAX_PAGES):
            data = self.request(
                "GET",
                f"v1/courses/{course_id}/students",
                params=params,
            )
            for student in data.get("students", []):
                profile = student.get("profile") or {}
                email = profile.get("emailAddress")
                fullname = (profile.get("name") or {}).get("fullName")
                if email and fullname:
                    names[email] = fullname
            next_token = data.get("nextPageToken")
            if not next_token:
                return names
            params["pageToken"] = next_token
        return names

    def student_submission_modify_attachments(
            self, course_id: str, coursework_id: str, submission_id: str,
            add_attachments: list[dict],
    ) -> dict:
        """Add attachments to a student submission
        (courses.courseWork.studentSubmissions.modifyAttachments). Link
        entries are url-only — Classroom fetches title/thumbnail itself."""
        return self.request(
            "POST",
            f"v1/courses/{course_id}/courseWork/{coursework_id}"
            f"/studentSubmissions/{submission_id}:modifyAttachments",
            json={"addAttachments": add_attachments},
        )

    def student_submission_turn_in(
            self, course_id: str, coursework_id: str, submission_id: str,
    ) -> dict:
        """Turn in a student submission
        (courses.courseWork.studentSubmissions.turnIn; owning student
        only, coursework.me scope). An empty assignmentSubmission turns
        in legally — the Campus snapshot stays the source of truth."""
        return self.request(
            "POST",
            f"v1/courses/{course_id}/courseWork/{coursework_id}"
            f"/studentSubmissions/{submission_id}:turnIn",
            json={},
        )

    def student_submission_reclaim(
            self, course_id: str, coursework_id: str, submission_id: str,
    ) -> dict:
        """Reclaim a turned-in student submission
        (courses.courseWork.studentSubmissions.reclaim; owning student
        only, coursework.me scope). A FAILED_PRECONDITION (409) means
        there is nothing to reclaim (already NEW/reclaimed) — callers
        treat that as success."""
        return self.request(
            "POST",
            f"v1/courses/{course_id}/courseWork/{coursework_id}"
            f"/studentSubmissions/{submission_id}:reclaim",
            json={},
        )

    # -- Iframe context (issue #12, PRD §4.4 GC-7) --

    def get_addon_context(
            self, course_id: str, item_id: str, *,
            attachment_id: str | None = None,
            add_on_token: str | None = None,
    ) -> dict:
        """Read the add-on context for one iframe open
        (courses.courseWork.getAddOnContext).

        Google's docs recommend calling this on every iframe open: it
        validates the URL parameters against the real post and returns the
        user's role (TEACHER/STUDENT) — the only role authority, since
        Campus has none (PRD §6.9). Runs on the user's own credential (the
        broker release), never an app credential. ``attachment_id`` is
        required by Google for every iframe type except Attachment
        Discovery; ``add_on_token`` is optional (needed only when the
        add-on has no attachments on the post and its project didn't
        create the post).
        """
        params: dict = {}
        if attachment_id:
            params["attachmentId"] = attachment_id
        if add_on_token:
            params["addOnToken"] = add_on_token
        return self.request(
            "GET",
            f"v1/courses/{course_id}/courseWork/{item_id}/addOnContext",
            params=params,
        )


@contextmanager
def with_classroom_session(
        required_scopes: "list[str] | tuple[str, ...] | None" = None,
) -> Iterator[ClassroomClient]:
    """Run a block with a ready Classroom client for the signed-in user.

    The user's google.classroom access token is released from campus.auth's
    token broker — eagerly, so NotConnectedError / MissingClassroomScopesError
    raise before the block runs, as they always have — and held in memory
    only. Callers are unchanged by the broker swap (issue #30).

    Usage:
        with with_classroom_session() as classroom:
            courses = classroom.courses_list()

    Raises (never a bare 500 — routes/handlers translate these):
        CampusSessionExpiredError: the campus sign-in is too stale to
            release a token; the user must sign in again.
        NotConnectedError: user has not connected google.classroom via the
            campus-profile integrations page yet.
        MissingClassroomScopesError: the grant lacks `required_scopes`;
            `err.missing` feeds the reconnect guidance (reconnect via the
            campus-profile integrations page).

    Pass `required_scopes=()` to skip the scope gate for calls that only
    need whatever was granted.
    """
    required = (
        tuple(required_scopes) if required_scopes is not None else CLASSROOM_SCOPES_MVP
    )
    client = ClassroomClient(required)
    client._ensure_token()
    try:
        yield client
    finally:
        client.close()
