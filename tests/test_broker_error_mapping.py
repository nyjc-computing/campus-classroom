"""Broker release error mapping (UPSTREAM_GRANT_REVOKED contract).

`_broker_error` translates campus.auth broker failures into the app's
ClassroomAuthError hierarchy. The campus-common v0.5.2 detail policy
delivers declared-safe details (missing_scopes, provider uids) through
production envelopes, and campus.auth translates a refused upstream
refresh into 403 UPSTREAM_GRANT_REVOKED — both must land on the
reconnectable errors, not the generic BrokerConfigError:

    UPSTREAM_GRANT_REVOKED -> UpstreamConnectionRevokedError (reconnect)
    missing_scopes         -> MissingClassroomScopesError (reconnect)
    invalid_grant (mint)   -> CampusSessionExpiredError (re-login)

The live case that motivated the contract (2026-12-01): a
Google-revoked grant surfaced as "Your Campus sign-in has expired" and
a pre-widening grant surfaced as "deployment configuration problem" —
neither pointed the student at the integrations reconnect.

Run:  python tests/test_broker_error_mapping.py   (exit 1 on violation)
"""

import os
import sys
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

# Same dummy environment as the other suites: campus_python reads
# CLIENT_ID/CLIENT_SECRET at import. No request leaves the process.
for key, value in {
    "SECRET_KEY": "test",
    "CLIENT_ID": "ci-dummy",
    "CLIENT_SECRET": "ci-dummy",
    "PUBLIC_URL": "http://localhost:5000",
    "BASE_URL": "https://campus.test",
}.items():
    os.environ.setdefault(key, value)

import campus_python.errors  # noqa: E402
import flask  # noqa: E402

from apps.classroom import classroom_auth as cauth  # noqa: E402

APP = flask.Flask(__name__)

FakeSDKError = campus_python.errors.APIError
FakeAuthenticationError = campus_python.errors.AuthenticationError
FakeNotFoundError = campus_python.errors.NotFoundError


def _sdk_error(status_code: int, code: str, **details) -> FakeSDKError:
    """A fake campus_python APIError carrying an envelope code + details,
    the shape the client library raises from an error envelope."""
    err = FakeSDKError(
        status_code=status_code,
        error_description="synthetic broker failure",
        details=dict(details) or None,
    )
    err.error = code
    return err


class TestBrokerErrorMapping(unittest.TestCase):
    """_broker_error's translation contract."""

    def _translate(self, err):
        with APP.app_context():
            return cauth._broker_error(err)

    def test_upstream_grant_revoked_maps_to_reconnect(self):
        """403 UPSTREAM_GRANT_REVOKED -> reconnectable revoked error."""
        err = self._translate(_sdk_error(
            403, "UPSTREAM_GRANT_REVOKED",
            provider="google.classroom", integration="classroom",
            user_id="student_2026@nyjc.edu.sg",
        ))
        self.assertIsInstance(err, cauth.UpstreamConnectionRevokedError)
        self.assertEqual(err.code, "classroom_connection_revoked")
        # the message points at the integrations reconnect, not re-login
        self.assertIn("Reconnect Google Classroom", err.message)
        self.assertNotIn("Sign in to Campus again", err.message)

    def test_missing_scopes_maps_to_reconnect(self):
        """403 + details.missing_scopes -> MissingClassroomScopesError.

        This is the mapping the campus-common production detail policy
        restored: the details now survive the production envelope."""
        err = self._translate(_sdk_error(
            403, "FORBIDDEN",
            missing_scopes=[
                "https://www.googleapis.com/auth/classroom.coursework.me",
            ],
            provider="google.classroom",
        ))
        self.assertIsInstance(err, cauth.MissingClassroomScopesError)
        self.assertEqual(
            err.missing,
            ["https://www.googleapis.com/auth/classroom.coursework.me"],
        )

    def test_not_found_maps_to_not_connected(self):
        err = self._translate(FakeNotFoundError(404, "no credential"))
        self.assertIsInstance(err, cauth.NotConnectedError)

    def test_authentication_error_maps_to_re_login(self):
        err = self._translate(FakeAuthenticationError(401, "bad bearer"))
        self.assertIsInstance(err, cauth.CampusSessionExpiredError)

    def test_bearer_mint_invalid_grant_maps_to_re_login(self):
        """A bare invalid_grant (campus bearer mint, #98) is still a
        re-login — distinct from UPSTREAM_GRANT_REVOKED's reconnect."""
        err = self._translate(_sdk_error(
            400, "AUTH_INVALID_GRANT", oauth_error="invalid_grant",
        ))
        self.assertIsInstance(err, cauth.CampusSessionExpiredError)
        self.assertIn("Sign in to Campus again", err.message)

    def test_other_403_maps_to_broker_config(self):
        """Bridge-guard/vault-cap 403s stay loud configuration errors."""
        err = self._translate(_sdk_error(403, "FORBIDDEN"))
        self.assertIsInstance(err, cauth.BrokerConfigError)
        self.assertIn("deployment configuration problem", err.message)


if __name__ == "__main__":
    unittest.main(verbosity=2)
