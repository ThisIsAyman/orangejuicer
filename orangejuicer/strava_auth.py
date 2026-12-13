"""Strava OAuth helpers using only the Python standard library."""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Callable
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

_TOKEN_URL = "https://www.strava.com/oauth/token"
_AUTHORIZE_URL = "https://www.strava.com/oauth/authorize"


class StravaAPIError(RuntimeError):
    """Credential-safe Strava error shared by OAuth and API operations."""

    def __init__(
        self,
        message: str,
        *,
        status: int | None = None,
        response_data: dict[str, object] | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.response_data = response_data or {}


class StravaAuthError(StravaAPIError):
    """Raised when Strava OAuth cannot complete successfully."""


class RateLimitError(StravaAPIError):
    """Shared signal for Strava 429 responses from OAuth or API endpoints."""

    def __init__(self, retry_after: float | None = None) -> None:
        self.retry_after = retry_after
        suffix = f" Retry after {retry_after:g} seconds." if retry_after is not None else ""
        super().__init__(f"Strava rate limit exceeded.{suffix}", status=429)


def retry_after_seconds(value: str | None) -> float | None:
    """Parse the standard numeric or HTTP-date Retry-After header."""
    if not value:
        return None
    try:
        return max(0.0, float(value))
    except ValueError:
        try:
            retry_at = parsedate_to_datetime(value)
            if retry_at.tzinfo is None:
                retry_at = retry_at.replace(tzinfo=timezone.utc)
            return max(0.0, (retry_at - datetime.now(timezone.utc)).total_seconds())
        except (TypeError, ValueError, OverflowError):
            return None


@dataclass(frozen=True, repr=False)
class StravaTokenUpdate:
    """Updated OAuth credentials returned by Strava.

    Strava can rotate the refresh token on every refresh. Persist the full
    result of :meth:`as_env` in the user's credential store after an exchange
    or refresh; keeping only the access token can make future refreshes fail.
    Never print or log this object.
    """

    access_token: str
    refresh_token: str
    expires_at: int

    def __repr__(self) -> str:
        return (
            "StravaTokenUpdate(access_token=<redacted>, "
            "refresh_token=<redacted>, expires_at=...)"
        )

    def as_env(self) -> dict[str, str]:
        """Return the credential fields to persist, including rotated tokens."""
        return {
            "STRAVA_ACCESS_TOKEN": self.access_token,
            "STRAVA_REFRESH_TOKEN": self.refresh_token,
            "STRAVA_EXPIRES_AT": str(self.expires_at),
        }


class StravaAuth:
    """Manage Strava OAuth credentials loaded from environment variables.

    Reads ``STRAVA_CLIENT_ID``, ``STRAVA_CLIENT_SECRET``,
    ``STRAVA_REDIRECT_URI`` (defaults to ``http://localhost``),
    ``STRAVA_ACCESS_TOKEN``,
    ``STRAVA_REFRESH_TOKEN`` and ``STRAVA_EXPIRES_AT``. An exchange or
    refresh updates this instance and exposes the latest rotated credentials
    as :attr:`token_update`; callers should persist ``token_update.as_env()``
    securely. The optional ``on_token_update`` callback receives the full
    update when the refresh token is new or rotated. It is not called when a
    refresh keeps the existing refresh token. The library never prints
    credentials; a CLI callback can display the new refresh token to the user.
    """

    def __init__(
        self, on_token_update: Callable[[StravaTokenUpdate], None] | None = None
    ) -> None:
        self.client_id = os.environ.get("STRAVA_CLIENT_ID")
        self.client_secret = os.environ.get("STRAVA_CLIENT_SECRET")
        self.redirect_uri = os.environ.get("STRAVA_REDIRECT_URI") or "http://localhost"
        self.access_token = os.environ.get("STRAVA_ACCESS_TOKEN")
        self.refresh_token = os.environ.get("STRAVA_REFRESH_TOKEN")
        try:
            self.expires_at = int(os.environ["STRAVA_EXPIRES_AT"])
        except (KeyError, ValueError):
            self.expires_at = None
        self.token_update: StravaTokenUpdate | None = None
        self._on_token_update = on_token_update

    @staticmethod
    def _required(value: str | None, name: str) -> str:
        if not value:
            raise StravaAuthError(f"Missing required Strava setting: {name}.")
        return value

    def authorization_url(self) -> str:
        """Return Strava's authorization URL for activity read/write access."""
        params = {
            "client_id": self._required(self.client_id, "STRAVA_CLIENT_ID"),
            "response_type": "code",
            "redirect_uri": self.redirect_uri,
            "approval_prompt": "auto",
            "scope": "activity:read_all,activity:write",
        }
        return f"{_AUTHORIZE_URL}?{urlencode(params)}"

    def exchange_code(self, code: str) -> str:
        """Exchange an authorization code and return the refresh-token string.

        All returned credentials, including the access token and expiry, are
        also stored in ``token_update`` for secure persistence.
        """
        if not code:
            raise ValueError("An authorization code is required.")
        return self._request_token(
            {
                "client_id": self._required(self.client_id, "STRAVA_CLIENT_ID"),
                "client_secret": self._required(self.client_secret, "STRAVA_CLIENT_SECRET"),
                "code": code,
                "grant_type": "authorization_code",
            }
        ).refresh_token

    def get_access_token(self, force_refresh: bool = False) -> str:
        """Return a usable access token, refreshing it when expired or requested.

        A refresh may rotate ``refresh_token``. The replacement is available
        immediately on this object and in ``token_update.as_env()`` so it can
        be persisted before the process exits.
        """
        expired = self.expires_at is not None and self.expires_at <= int(time.time()) + 60
        if force_refresh or expired or not self.access_token:
            if not self.refresh_token:
                raise StravaAuthError(
                    "No usable Strava access token or refresh token is configured."
                )
            self._request_token(
                {
                    "client_id": self._required(self.client_id, "STRAVA_CLIENT_ID"),
                    "client_secret": self._required(
                        self.client_secret, "STRAVA_CLIENT_SECRET"
                    ),
                    "grant_type": "refresh_token",
                    "refresh_token": self.refresh_token,
                }
            )
        return self.access_token  # type: ignore[return-value]

    def _request_token(self, fields: dict[str, str]) -> StravaTokenUpdate:
        body = urlencode(fields).encode("utf-8")
        request = Request(
            _TOKEN_URL,
            data=body,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            method="POST",
        )
        try:
            with urlopen(request, timeout=30) as response:
                payload = json.loads(response.read().decode("utf-8"))
        except HTTPError as exc:
            if exc.code == 429:
                raise RateLimitError(
                    retry_after_seconds(
                        exc.headers.get("Retry-After") if exc.headers else None
                    )
                ) from None
            raise StravaAuthError(
                f"Strava OAuth request failed (HTTP {exc.code}).", status=exc.code
            ) from None
        except (URLError, TimeoutError, OSError):
            raise StravaAuthError("Strava OAuth request failed due to a network error.") from None
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise StravaAuthError("Strava OAuth returned an invalid response.") from None

        try:
            token_update = StravaTokenUpdate(
                access_token=str(payload["access_token"]),
                refresh_token=str(payload["refresh_token"]),
                expires_at=int(payload["expires_at"]),
            )
        except (KeyError, TypeError, ValueError):
            raise StravaAuthError("Strava OAuth response omitted required token fields.") from None

        previous_refresh_token = self.refresh_token
        self.access_token = token_update.access_token
        self.refresh_token = token_update.refresh_token
        self.expires_at = token_update.expires_at
        self.token_update = token_update
        if (
            self._on_token_update is not None
            and token_update.refresh_token != previous_refresh_token
        ):
            self._on_token_update(token_update)
        return token_update
