"""Fail-closed validation of the token response's ``api_domain`` and ``scope``."""

from __future__ import annotations

import re
import urllib.parse

from .errors import CrmApiHostError, CrmGrantedScopeError
from .sanitize import sanitize_text

_SCOPE_SEPARATORS = re.compile(r"[\s,]+")


def validate_api_domain(
    value: object, accepted_hosts: frozenset[str], secrets: tuple[str, ...] = ()
) -> str:
    """Return the hostname in ``value`` only if it is in ``accepted_hosts``.

    ``api_domain`` must be a bare ``https://host`` origin: no credentials, port,
    path, query or fragment. The returned host is never used to build URLs; it
    is only compared against the configured, approved hosts.
    """
    if not isinstance(value, str) or not value:
        raise CrmApiHostError("Token response has no api_domain; refusing to continue")
    malformed = CrmApiHostError(
        "Token response api_domain is malformed; refusing to continue"
    )
    if any(ord(c) <= 32 or ord(c) == 127 for c in value):
        raise malformed
    try:
        parts = urllib.parse.urlsplit(value)
        host = parts.hostname
        port = parts.port
    except ValueError:
        raise malformed from None
    if (
        parts.scheme != "https"
        or not host
        or port is not None
        or parts.netloc.lower() != host
        or parts.path not in ("", "/")
        or parts.query
        or parts.fragment
    ):
        raise malformed
    if host not in accepted_hosts:
        shown = sanitize_text(host, max_length=100, secrets=secrets)
        raise CrmApiHostError(
            f"Token response api_domain host {shown!r} is not the approved API "
            f"host (accepted: {sorted(accepted_hosts)}); refusing to send any "
            "CRM request"
        )
    return host


def validate_granted_scope(
    value: object, expected: str, secrets: tuple[str, ...] = ()
) -> str:
    """Return the scope only if it is exactly ``expected`` (case-sensitive)."""
    if not isinstance(value, str) or not value.strip():
        raise CrmGrantedScopeError("Token response has no scope; refusing to continue")
    granted = [s for s in _SCOPE_SEPARATORS.split(value.strip()) if s]
    if granted != [expected]:
        shown = sanitize_text(" ".join(granted), max_length=200, secrets=secrets)
        raise CrmGrantedScopeError(
            f"Granted scope {shown!r} is not exactly the expected scope "
            f"{expected!r}; refusing to continue"
        )
    return expected
