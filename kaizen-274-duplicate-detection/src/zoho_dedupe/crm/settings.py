"""Credential and environment settings, read only from environment variables."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Mapping

from .errors import CrmConfigurationError
from .private_environment import (
    PRIVATE_DATA_CENTER,
    PrivateDataCenter,
    load_private_data_center,
)

# Public data centres: suffix -> (approved API host or None, accounts host).
# The API host is the only host a token may be sent to; the token response's
# api_domain must equal it. None means "not approved yet": fail closed.
DATA_CENTERS: dict[str, tuple[str | None, str]] = {
    "com": ("www.zohoapis.com", "accounts.zoho.com"),
    "eu": ("www.zohoapis.eu", "accounts.zoho.eu"),
    "in": ("www.zohoapis.in", "accounts.zoho.in"),
    "com.au": ("www.zohoapis.com.au", "accounts.zoho.com.au"),
    "com.cn": ("www.zohoapis.com.cn", "accounts.zoho.com.cn"),
}


def public_hosts() -> set[str]:
    return {host for pair in DATA_CENTERS.values() for host in pair if host}


def data_center_hosts(
    data_center: str, env: Mapping[str, str] | None = None
) -> tuple[str | None, str]:
    """(API host, accounts host) of a public data centre or the configured private one."""
    if data_center in DATA_CENTERS:
        return DATA_CENTERS[data_center]
    if data_center == PRIVATE_DATA_CENTER:
        private = load_private_data_center(os.environ if env is None else env, public_hosts())
        return private.api_host, private.accounts_host
    raise CrmConfigurationError(
        f"Unsupported data_center; expected one of {sorted(DATA_CENTERS)}"
    )

# The exact scope the Self Client grant must carry (GET /crm/v8/Leads).
# Validated against the token response; anything else is rejected.
EXPECTED_SCOPE = "ZohoCRM.modules.leads.read"

_REQUIRED = ("ZOHO_CLIENT_ID", "ZOHO_CLIENT_SECRET", "ZOHO_REFRESH_TOKEN")


@dataclass(frozen=True)
class ZohoSettings:
    client_id: str = field(repr=False)
    client_secret: str = field(repr=False)
    refresh_token: str = field(repr=False)
    data_center: str = "com"
    private: PrivateDataCenter | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        public = isinstance(self.data_center, str) and self.data_center in DATA_CENTERS
        private = self.data_center == PRIVATE_DATA_CENTER and self.private is not None
        if public and self.private is not None:
            raise CrmConfigurationError("A public data centre cannot be overridden")
        if not public and not private:
            raise CrmConfigurationError(
                f"Unsupported data_center; expected one of {sorted(DATA_CENTERS)}"
            )

    @property
    def api_host(self) -> str:
        host = self.private.api_host if self.private else DATA_CENTERS[self.data_center][0]
        if host is None:
            raise CrmConfigurationError(
                f"No approved API host is configured for data_center "
                f"{self.data_center!r}; it must be confirmed by the Zoho "
                "environment administrator before any CRM request is made"
            )
        return host

    @property
    def accepted_api_domain_hosts(self) -> frozenset[str]:
        """Hosts the token response's api_domain may name for this environment."""
        # Extra hosts are only compared with the token response, never requested.
        extra = self.private.extra_api_domain_hosts if self.private else frozenset()
        return frozenset({self.api_host}) | extra

    @property
    def api_base_url(self) -> str:
        return f"https://{self.api_host}/crm/v8"

    @property
    def token_url(self) -> str:
        accounts = self.private.accounts_host if self.private else DATA_CENTERS[self.data_center][1]
        return f"https://{accounts}/oauth/v2/token"

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "ZohoSettings":
        """Load settings from the environment.

        ``ZOHO_ENV=test`` must be set explicitly as a guard against pointing
        this tool at a production organisation by accident.
        """
        source = os.environ if env is None else env
        if source.get("ZOHO_ENV", "").strip().lower() != "test":
            raise CrmConfigurationError(
                "Refusing to connect: set ZOHO_ENV=test to confirm the "
                "credentials belong to a test organisation"
            )
        missing = [name for name in _REQUIRED if not source.get(name, "").strip()]
        if missing:
            raise CrmConfigurationError(
                f"Missing required environment variables: {', '.join(missing)}"
            )
        data_center = source.get("ZOHO_DC", "com").strip().lower()
        private = None
        if data_center not in DATA_CENTERS:
            if data_center != PRIVATE_DATA_CENTER:
                raise CrmConfigurationError(
                    f"Unsupported ZOHO_DC; expected one of {sorted(DATA_CENTERS)}"
                )
            private = load_private_data_center(source, public_hosts())
        return cls(
            client_id=source["ZOHO_CLIENT_ID"].strip(),
            client_secret=source["ZOHO_CLIENT_SECRET"].strip(),
            refresh_token=source["ZOHO_REFRESH_TOKEN"].strip(),
            data_center=data_center,
            private=private,
        )
