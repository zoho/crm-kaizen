"""Read-only Zoho CRM retrieval layer, separate from the matching engine."""

from __future__ import annotations

import time
from dataclasses import replace
from typing import Callable

from ..config import DedupeConfig
from .client import ZohoLeadsClient
from .errors import (
    CrmApiError,
    CrmApiHostError,
    CrmAuthError,
    CrmConfigurationError,
    CrmError,
    CrmGrantedScopeError,
    CrmMappingError,
    CrmRateLimitError,
    CrmRequestNotAllowedError,
    CrmScopeError,
)
from .mapping import (
    FINGERPRINT_COLUMN,
    PROVENANCE_FIELDS,
    LeadsFetchResult,
    build_provenance,
    leads_to_dataset,
)
from .settings import EXPECTED_SCOPE, ZohoSettings
from .transport import Transport, urllib_transport

DEFAULT_LEAD_LIMIT = 20


def fetch_leads_dataset(
    config: DedupeConfig,
    settings: ZohoSettings | None = None,
    *,
    limit: int = DEFAULT_LEAD_LIMIT,
    converted: str = "false",
    provenance_fields: Sequence[str] = (),
    transport: Transport | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> LeadsFetchResult:
    """Fetch up to ``limit`` Leads and return them as an engine ``Dataset``.

    Requests exactly the fields the configuration compares, plus any
    ``provenance_fields``, which are returned separately in
    ``LeadsFetchResult.provenance`` and never enter the ``Dataset``.
    Credentials are read from the environment unless ``settings`` is supplied.
    """
    fields = config.source_fields()
    overlap = set(provenance_fields) & set(fields)
    if overlap:
        raise ValueError(
            f"provenance_fields must be separate from matching fields: {sorted(overlap)}"
        )
    resolved = settings or ZohoSettings.from_env()
    client = ZohoLeadsClient(
        resolved, transport or urllib_transport(), sleep=sleep
    )
    raw_records = client.fetch_leads(
        (*fields, *provenance_fields), limit, converted=converted
    )
    result = leads_to_dataset(raw_records, fields)
    provenance = (
        build_provenance(raw_records, fields, provenance_fields)
        if provenance_fields
        else {}
    )
    return replace(
        result,
        granted_scope=client.granted_scope,
        api_host=resolved.api_host,
        token_api_domain_host=client.api_host,
        provenance=provenance,
    )


__all__ = [
    "FINGERPRINT_COLUMN",
    "PROVENANCE_FIELDS",
    "DEFAULT_LEAD_LIMIT",
    "EXPECTED_SCOPE",
    "CrmApiError",
    "CrmApiHostError",
    "CrmAuthError",
    "CrmConfigurationError",
    "CrmError",
    "CrmGrantedScopeError",
    "CrmMappingError",
    "CrmRateLimitError",
    "CrmRequestNotAllowedError",
    "CrmScopeError",
    "LeadsFetchResult",
    "ZohoLeadsClient",
    "ZohoSettings",
    "fetch_leads_dataset",
    "leads_to_dataset",
]
