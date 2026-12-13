import io
import json
import os
import time
from unittest import TestCase
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlparse

from orangejuicer.strava_auth import RateLimitError, StravaAuth, StravaTokenUpdate


def _response(payload):
    response = MagicMock()
    response.__enter__.return_value = response
    response.read.return_value = json.dumps(payload).encode()
    return response


class StravaAuthTests(TestCase):
    def test_authorization_url_includes_read_write_scope(self):
        with patch.dict(
            os.environ,
            {
                "STRAVA_CLIENT_ID": "client-id",
                "STRAVA_REDIRECT_URI": "http://localhost/callback",
            },
            clear=True,
        ):
            url = StravaAuth().authorization_url()

        params = parse_qs(urlparse(url).query)
        self.assertEqual(params["client_id"], ["client-id"])
        self.assertEqual(params["redirect_uri"], ["http://localhost/callback"])
        self.assertEqual(params["scope"], ["activity:read_all,activity:write"])

    def test_authorization_url_uses_localhost_without_existing_refresh_token(self):
        with patch.dict(
            os.environ,
            {"STRAVA_CLIENT_ID": "client-id"},
            clear=True,
        ):
            url = StravaAuth().authorization_url()

        params = parse_qs(urlparse(url).query)
        self.assertEqual(params["redirect_uri"], ["http://localhost"])

    def test_exchange_code_returns_credentials_and_exposes_persistable_update(self):
        response = _response(
            {
                "access_token": "access-1",
                "refresh_token": "refresh-1",
                "expires_at": 9999999999,
            }
        )
        with patch.dict(
            os.environ,
            {
                "STRAVA_CLIENT_ID": "client-id",
                "STRAVA_CLIENT_SECRET": "client-secret",
            },
            clear=True,
        ):
            with patch(
                "orangejuicer.strava_auth.urlopen", return_value=response
            ) as urlopen_mock:
                auth = StravaAuth()
                refresh_token = auth.exchange_code("authorization-code")

        self.assertEqual(refresh_token, "refresh-1")
        self.assertEqual(
            auth.token_update, StravaTokenUpdate("access-1", "refresh-1", 9999999999)
        )
        self.assertEqual(auth.get_access_token(), "access-1")
        self.assertEqual(
            auth.token_update.as_env(),
            {
                "STRAVA_ACCESS_TOKEN": "access-1",
                "STRAVA_REFRESH_TOKEN": "refresh-1",
                "STRAVA_EXPIRES_AT": "9999999999",
            },
        )
        request = urlopen_mock.call_args.args[0]
        self.assertIn(b"authorization-code", request.data)
        self.assertNotIn("access-1", repr(auth.token_update))

    def test_refresh_rotates_refresh_token_and_updates_persistable_state(self):
        response = _response(
            {
                "access_token": "new-access",
                "refresh_token": "new-refresh",
                "expires_at": 99999,
            }
        )
        with patch.dict(
            os.environ,
            {
                "STRAVA_CLIENT_ID": "client-id",
                "STRAVA_CLIENT_SECRET": "client-secret",
                "STRAVA_ACCESS_TOKEN": "old-access",
                "STRAVA_REFRESH_TOKEN": "old-refresh",
                "STRAVA_EXPIRES_AT": str(int(time.time()) + 3600),
            },
            clear=True,
        ):
            with patch("orangejuicer.strava_auth.urlopen", return_value=response):
                auth = StravaAuth()
                self.assertEqual(auth.get_access_token(force_refresh=True), "new-access")

        self.assertEqual(auth.refresh_token, "new-refresh")
        self.assertEqual(auth.token_update.as_env()["STRAVA_REFRESH_TOKEN"], "new-refresh")

    def test_refresh_callback_receives_only_rotated_tokens_without_library_printing(self):
        response = _response(
            {
                "access_token": "new-access",
                "refresh_token": "new-refresh",
                "expires_at": 99999,
            }
        )
        callback = MagicMock()
        with patch.dict(
            os.environ,
            {
                "STRAVA_CLIENT_ID": "client-id",
                "STRAVA_CLIENT_SECRET": "client-secret",
                "STRAVA_ACCESS_TOKEN": "old-access",
                "STRAVA_REFRESH_TOKEN": "old-refresh",
                "STRAVA_EXPIRES_AT": str(int(time.time()) + 3600),
            },
            clear=True,
        ):
            with patch("orangejuicer.strava_auth.urlopen", return_value=response):
                with patch("builtins.print") as print_mock:
                    auth = StravaAuth(on_token_update=callback)
                    auth.get_access_token(force_refresh=True)

        callback.assert_called_once_with(auth.token_update)
        print_mock.assert_not_called()

    def test_refresh_callback_is_silent_when_refresh_token_is_unchanged(self):
        response = _response(
            {
                "access_token": "new-access",
                "refresh_token": "same-refresh",
                "expires_at": 99999,
            }
        )
        callback = MagicMock()
        with patch.dict(
            os.environ,
            {
                "STRAVA_CLIENT_ID": "client-id",
                "STRAVA_CLIENT_SECRET": "client-secret",
                "STRAVA_ACCESS_TOKEN": "old-access",
                "STRAVA_REFRESH_TOKEN": "same-refresh",
                "STRAVA_EXPIRES_AT": str(int(time.time()) + 3600),
            },
            clear=True,
        ):
            with patch("orangejuicer.strava_auth.urlopen", return_value=response):
                auth = StravaAuth(on_token_update=callback)
                auth.get_access_token(force_refresh=True)

        callback.assert_not_called()

    def test_oauth_rate_limit_uses_shared_exception(self):
        rate_limited = HTTPError(
            "https://www.strava.com/oauth/token",
            429,
            "rate limited",
            {"Retry-After": "23"},
            io.BytesIO(b'{"message":"client-secret"}'),
        )
        with patch.dict(
            os.environ,
            {
                "STRAVA_CLIENT_ID": "client-id",
                "STRAVA_CLIENT_SECRET": "client-secret",
                "STRAVA_REFRESH_TOKEN": "refresh-token",
            },
            clear=True,
        ):
            with patch("orangejuicer.strava_auth.urlopen", side_effect=rate_limited):
                auth = StravaAuth()
                with self.assertRaises(RateLimitError) as error:
                    auth.get_access_token(force_refresh=True)

        self.assertEqual(error.exception.status, 429)
        self.assertEqual(error.exception.retry_after, 23)
        self.assertNotIn("client-secret", str(error.exception))
