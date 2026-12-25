"""Transport guard that makes the CRM client structurally read-only."""

from __future__ import annotations

import urllib.parse

from .errors import CrmRequestNotAllowedError
from .private_environment import require_private_addresses
from .settings import ZohoSettings
from .transport import HttpRequest, HttpResponse, Transport

LEADS_MODULE = "Leads"

ALLOWED_QUERY_PARAMS = frozenset(
    {"fields", "per_page", "page", "sort_by", "sort_order", "converted"}
)


def restrict_transport(transport: Transport, settings: ZohoSettings) -> Transport:
    """Wrap ``transport`` so only two request shapes can ever be sent.

    * ``GET`` of ``{api_base}/Leads`` with an allow-listed query and no body.
    * ``POST`` of the OAuth refresh to the exact token URL for the data centre.
    """
    api = urllib.parse.urlsplit(settings.api_base_url)
    leads_path = f"{api.path}/{LEADS_MODULE}"
    token_url = settings.token_url

    def guarded(request: HttpRequest) -> HttpResponse:
        method = request.method.upper()
        if method == "GET":
            parts = urllib.parse.urlsplit(request.url)
            query_names = {
                name
                for name, _ in urllib.parse.parse_qsl(
                    parts.query, keep_blank_values=True
                )
            }
            allowed = (
                parts.scheme == "https"
                and parts.netloc == api.netloc
                and parts.path == leads_path
                and not parts.fragment
                and request.body is None
                and query_names <= ALLOWED_QUERY_PARAMS
            )
        elif method == "POST":
            allowed = request.url == token_url
        else:
            allowed = False
        if not allowed:
            raise CrmRequestNotAllowedError(
                f"Blocked request: only GET {LEADS_MODULE} retrieval and the "
                "OAuth token refresh are permitted"
            )
        if settings.private is not None:
            require_private_addresses(urllib.parse.urlsplit(request.url).hostname or "")
        return transport(request)

    return guarded
