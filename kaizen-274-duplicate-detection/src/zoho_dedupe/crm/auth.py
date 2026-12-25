"""OAuth 2.0 refresh-token exchange for a Zoho Self Client."""

from __future__ import annotations

import json
import time
import urllib.parse
from typing import Callable

from .errors import CrmApiHostError, CrmAuthError, CrmGrantedScopeError
from .sanitize import sanitize_text
from .settings import EXPECTED_SCOPE, ZohoSettings
from .transport import HttpRequest, Transport
from .validation import validate_api_domain, validate_granted_scope

# Refresh slightly early to avoid using a token that expires mid-request.
_EXPIRY_MARGIN_SECONDS = 60


class TokenProvider:
    """Exchanges the refresh token for short-lived access tokens."""

    def __init__(
        self,
        settings: ZohoSettings,
        transport: Transport,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._settings = settings
        self._transport = transport
        self._clock = clock
        self._token: str | None = None
        self._api_host: str | None = None
        self._granted_scope: str | None = None
        self._expires_at = 0.0

    @property
    def api_host(self) -> str | None:
        """Validated api_domain host from the latest token response."""
        return self._api_host

    @property
    def granted_scope(self) -> str | None:
        """Validated scope from the latest token response."""
        return self._granted_scope

    def get_token(self) -> str:
        if self._token is None or self._clock() >= self._expires_at:
            self._refresh()
        assert self._token is not None
        return self._token

    def invalidate(self) -> None:
        self._token = None

    def secrets(self) -> tuple[str, ...]:
        """Values that must never appear in exception text."""
        values = (
            self._settings.client_id,
            self._settings.client_secret,
            self._settings.refresh_token,
        )
        return values + ((self._token,) if self._token else ())

    def _refresh(self) -> None:
        # Credentials go in the POST body, never in the URL.
        body = urllib.parse.urlencode(
            {
                "grant_type": "refresh_token",
                "refresh_token": self._settings.refresh_token,
                "client_id": self._settings.client_id,
                "client_secret": self._settings.client_secret,
            }
        ).encode("ascii")
        response = self._transport(
            HttpRequest(
                "POST",
                self._settings.token_url,
                {"Content-Type": "application/x-www-form-urlencoded"},
                body,
            )
        )
        try:
            payload = json.loads(response.body)
        except ValueError:
            payload = {}
        if not isinstance(payload, dict):
            payload = {}

        token = payload.get("access_token")
        if response.status != 200 or not isinstance(token, str) or not token:
            # Zoho reports token errors as e.g. {"error": "invalid_code"}.
            reason = sanitize_text(
                payload.get("error"), max_length=64, secrets=self.secrets()
            )
            raise CrmAuthError(
                f"Token refresh failed (HTTP {response.status}): "
                f"{reason or 'unknown_error'}"
            )
        expires_in = payload.get("expires_in")
        lifetime = float(expires_in) if isinstance(expires_in, (int, float)) else 3600.0

        # Fail closed before the token is stored or used. The returned
        # api_domain is only compared with the approved host, never used as a
        # URL; service_api_domains is never consulted.
        secrets = (*self.secrets(), token)
        try:
            api_host = validate_api_domain(
                payload.get("api_domain"),
                self._settings.accepted_api_domain_hosts,
                secrets,
            )
            granted_scope = validate_granted_scope(
                payload.get("scope"), EXPECTED_SCOPE, secrets
            )
        except (CrmApiHostError, CrmGrantedScopeError):
            self._token = None
            raise

        self._token = token
        self._api_host = api_host
        self._granted_scope = granted_scope
        self._expires_at = self._clock() + max(lifetime - _EXPIRY_MARGIN_SECONDS, 0.0)
