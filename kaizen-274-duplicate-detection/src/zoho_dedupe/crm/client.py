"""Read-only client for ``GET /crm/v8/Leads``.

This client intentionally exposes no create, update, delete, or merge
operations, and issues only GET requests to the Leads module.
"""

from __future__ import annotations

import json
import math
import time
import urllib.parse
from typing import Any, Callable, Sequence

from .auth import TokenProvider
from .errors import (
    CrmApiError,
    CrmAuthError,
    CrmRateLimitError,
    CrmScopeError,
)
from .guard import LEADS_MODULE, restrict_transport
from .sanitize import sanitize_text
from .settings import ZohoSettings
from .transport import HttpRequest, HttpResponse, Transport

MODULE = LEADS_MODULE
MAX_PAGE_SIZE = 200
MAX_TOTAL_RECORDS = 2000
# Zoho allows `page` 1-10 at per_page=200 (2000 records) without a page_token.
MAX_PAGES = MAX_TOTAL_RECORDS // MAX_PAGE_SIZE
MAX_FIELDS = 50  # Zoho's documented limit for the `fields` parameter

_MAX_CODE_LENGTH = 64
_MAX_MESSAGE_LENGTH = 200
_MAX_RATE_LIMIT_RETRIES = 3
_RATE_LIMIT_BASE_WAIT = 2.0
_MAX_WAIT = 60.0
_SERVER_ERROR_WAIT = 10.0
_VALID_CONVERTED = {"false", "true", "both"}


def _error_details(
    response: HttpResponse, secrets: Sequence[str]
) -> tuple[str | None, str]:
    """Return sanitised, length-limited (code, message) from an error body."""
    try:
        payload = json.loads(response.body)
    except ValueError:
        return None, "non-JSON error response"
    if not isinstance(payload, dict):
        return None, "unexpected error response"
    code = sanitize_text(
        payload.get("code"), max_length=_MAX_CODE_LENGTH, secrets=secrets
    )
    message = sanitize_text(
        payload.get("message"), max_length=_MAX_MESSAGE_LENGTH, secrets=secrets
    )
    return code or None, message or "no message"


class ZohoLeadsClient:
    def __init__(
        self,
        settings: ZohoSettings,
        transport: Transport,
        *,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._settings = settings
        # Every request, including token refresh, passes through the guard.
        self._transport = restrict_transport(transport, settings)
        self._sleep = sleep
        self._tokens = TokenProvider(settings, self._transport)

    @property
    def granted_scope(self) -> str | None:
        """The validated scope from the token response, once a token was issued."""
        return self._tokens.granted_scope

    @property
    def api_host(self) -> str | None:
        """The validated api_domain host from the token response."""
        return self._tokens.api_host

    def fetch_leads(
        self,
        fields: Sequence[str],
        limit: int,
        *,
        converted: str = "false",
    ) -> list[dict[str, Any]]:
        """Return at most ``limit`` raw Lead records, following pagination."""
        if (
            isinstance(fields, str)
            or not fields
            or not all(isinstance(f, str) and f.strip() for f in fields)
        ):
            raise ValueError("fields must be a non-empty sequence of field API names")
        if len(set(fields)) > MAX_FIELDS:
            raise ValueError(f"At most {MAX_FIELDS} fields can be requested")
        if isinstance(limit, bool) or not isinstance(limit, int):
            raise TypeError("limit must be an integer")
        if not 1 <= limit <= MAX_TOTAL_RECORDS:
            raise ValueError(f"limit must be between 1 and {MAX_TOTAL_RECORDS}")
        if converted not in _VALID_CONVERTED:
            raise ValueError(f"converted must be one of {sorted(_VALID_CONVERTED)}")

        base_params = {
            "fields": ",".join(dict.fromkeys(fields)),
            "per_page": str(min(limit, MAX_PAGE_SIZE)),
            "sort_by": "id",
            "sort_order": "asc",
            "converted": converted,
        }
        records: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        seen_tokens: set[str] = set()
        for page in range(1, MAX_PAGES + 1):
            payload = self._get_page({**base_params, "page": str(page)})
            data = payload.get("data", []) if payload else []
            if not isinstance(data, list) or not all(
                isinstance(item, dict) for item in data
            ):
                raise CrmApiError("Unexpected 'data' shape in Leads response")
            if not data:
                return records

            for item in data:
                record_id = item.get("id")
                if isinstance(record_id, str):
                    if record_id in seen_ids:
                        raise CrmApiError(
                            "Pagination returned an already-received record; "
                            "aborting to avoid a pagination loop"
                        )
                    seen_ids.add(record_id)
            records.extend(data)
            if len(records) >= limit:
                return records[:limit]

            info = payload.get("info") if payload else None
            if not isinstance(info, dict) or not info.get("more_records"):
                return records
            token = info.get("next_page_token")
            if isinstance(token, str) and token:
                if token in seen_tokens:
                    raise CrmApiError(
                        "Repeated next_page_token; aborting to avoid a "
                        "pagination loop"
                    )
                seen_tokens.add(token)

        raise CrmApiError(
            f"Page limit ({MAX_PAGES}) reached before {limit} records were "
            "retrieved; refusing to return a partial result"
        )

    def _get_page(self, params: dict[str, str]) -> dict[str, Any] | None:
        url = f"{self._settings.api_base_url}/{MODULE}?" + urllib.parse.urlencode(
            params
        )
        response = self._send_with_retries(url)
        if response.status == 204:
            return None
        try:
            payload = json.loads(response.body)
        except ValueError as exc:
            raise CrmApiError(
                "Leads response was not valid JSON", status=response.status
            ) from exc
        if not isinstance(payload, dict):
            raise CrmApiError("Unexpected Leads response", status=response.status)
        return payload

    def _send_with_retries(self, url: str) -> HttpResponse:
        rate_limit_attempts = 0
        refreshed = False
        server_retried = False
        while True:
            try:
                response = self._transport(
                    HttpRequest(
                        "GET",
                        url,
                        {
                            "Authorization": (
                                f"Zoho-oauthtoken {self._tokens.get_token()}"
                            ),
                            "Accept": "application/json",
                        },
                    )
                )
            except OSError as exc:
                if server_retried:
                    raise CrmApiError(
                        f"Network error calling CRM: {type(exc).__name__}"
                    ) from exc
                server_retried = True
                self._sleep(_SERVER_ERROR_WAIT)
                continue

            status = response.status
            if status in (200, 204):
                return response

            code, message = _error_details(response, self._tokens.secrets())
            detail = f"{status} {code or 'ERROR'}: {message}"

            if status == 401:
                if code == "OAUTH_SCOPE_MISMATCH":
                    raise CrmScopeError(
                        f"Token is missing a required scope ({detail})",
                        status=status,
                        code=code,
                    )
                if refreshed:
                    raise CrmAuthError(f"Access token rejected ({detail})")
                refreshed = True
                self._tokens.invalidate()
                continue
            if status == 403:
                raise CrmScopeError(
                    f"Permission denied ({detail})", status=status, code=code
                )
            if status == 429:
                if rate_limit_attempts >= _MAX_RATE_LIMIT_RETRIES:
                    raise CrmRateLimitError(
                        f"Rate limit still exceeded after retries ({detail})",
                        status=status,
                        code=code,
                    )
                rate_limit_attempts += 1
                self._sleep(self._rate_limit_wait(response, rate_limit_attempts))
                continue
            if status >= 500:
                if server_retried:
                    raise CrmApiError(
                        f"CRM server error ({detail})", status=status, code=code
                    )
                server_retried = True
                self._sleep(_SERVER_ERROR_WAIT)
                continue
            raise CrmApiError(f"CRM request failed ({detail})", status=status, code=code)

    @staticmethod
    def _rate_limit_wait(response: HttpResponse, attempt: int) -> float:
        header = response.headers.get("retry-after", "")
        try:
            wait = float(header)
        except ValueError:
            wait = float("nan")
        if not math.isfinite(wait):
            wait = _RATE_LIMIT_BASE_WAIT * 2 ** (attempt - 1)
        return min(max(wait, 0.0), _MAX_WAIT)
