"""Exceptions raised by the read-only Zoho CRM retrieval layer.

Messages never include credentials, tokens, or request headers.
"""

from __future__ import annotations


class CrmError(RuntimeError):
    """Base class for CRM retrieval failures."""


class CrmConfigurationError(CrmError):
    """Raised when local settings are missing or unsafe."""


class CrmRequestNotAllowedError(CrmError):
    """Raised when code tries to send anything other than a Leads GET."""


class CrmAuthError(CrmError):
    """Raised when an access token cannot be obtained or is rejected."""


class CrmApiHostError(CrmError):
    """Raised when the token response's api_domain is not the approved host."""


class CrmGrantedScopeError(CrmError):
    """Raised when the granted OAuth scope is not exactly the expected scope."""


class CrmApiError(CrmError):
    """Raised when the CRM API returns an error response."""

    def __init__(
        self,
        message: str,
        *,
        status: int | None = None,
        code: str | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.code = code


class CrmScopeError(CrmApiError):
    """Raised when the token lacks the required OAuth scope or permission."""


class CrmRateLimitError(CrmApiError):
    """Raised when rate-limit retries are exhausted."""


class CrmMappingError(CrmError):
    """Raised when a CRM record cannot be mapped to the engine input."""
