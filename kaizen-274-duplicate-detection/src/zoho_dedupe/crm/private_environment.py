"""Optional private (internal, non-production) data centre, kept outside the distributable code.

No internal hostname is built into this package. A developer who needs such an environment sets
``ZOHO_DC=local`` and points ``ZOHO_DC_FILE`` at their own owner-only JSON file::

    {"name": "local",
     "api_host": "crm.internal.example",
     "accounts_host": "accounts.internal.example",
     "extra_api_domain_hosts": ["api.internal.example"]}

The file decides where the refresh token is sent, so it is trusted only if every check here passes,
and every request host must resolve to private addresses only. There is no default path and no
fallback.
"""

from __future__ import annotations

import ipaddress
import json
import os
import re
import socket
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Collection, Mapping

from .errors import CrmConfigurationError

PRIVATE_DATA_CENTER = "local"
PRIVATE_FILE_VARIABLE = "ZOHO_DC_FILE"

_REQUIRED_KEYS = {"name", "api_host", "accounts_host"}
_OPTIONAL_KEYS = {"extra_api_domain_hosts"}
# A lower-case DNS name of at least three labels: no scheme, port, path, user or IP address.
_HOSTNAME = re.compile(
    r"(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.){2,}[a-z](?:[a-z0-9-]*[a-z0-9])?"
)


@dataclass(frozen=True)
class PrivateDataCenter:
    api_host: str
    accounts_host: str
    extra_api_domain_hosts: frozenset[str] = frozenset()


def resolve_host(host: str) -> list[str]:
    return sorted({info[4][0] for info in socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)})


def require_private_addresses(host: str) -> None:
    """Fail closed unless every address of ``host`` is private."""
    try:
        addresses = resolve_host(host)
    except OSError as exc:
        raise CrmConfigurationError(
            f"A private data centre host does not resolve ({type(exc).__name__}); "
            "is the VPN connected? Nothing was sent."
        ) from None
    if not addresses or not all(ipaddress.ip_address(a).is_private for a in addresses):
        raise CrmConfigurationError(
            "A private data centre host does not resolve to private addresses only. "
            "Nothing was sent."
        )


def _parent_domain(host: str) -> str:
    return ".".join(host.split(".")[-2:])


def _read_owner_only(path: Path) -> str:
    if not path.is_absolute():
        raise CrmConfigurationError(f"{PRIVATE_FILE_VARIABLE} must be an absolute path")
    try:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode):
            raise CrmConfigurationError(
                f"{PRIVATE_FILE_VARIABLE} must name a regular file, not a link or directory"
            )
        # POSIX ownership and permission bits are not meaningful on Windows.
        if hasattr(os, "getuid") and (
            info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) & 0o077
        ):
            raise CrmConfigurationError(
                f"{PRIVATE_FILE_VARIABLE} must be owned by you and private (chmod 600)"
            )
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise CrmConfigurationError(
            f"{PRIVATE_FILE_VARIABLE} cannot be read ({type(exc).__name__})"
        ) from None


def load_private_data_center(
    env: Mapping[str, str], public_hosts: Collection[str]
) -> PrivateDataCenter:
    """Load and validate the private data centre named by ``ZOHO_DC_FILE``.

    ``public_hosts`` are the built-in hosts; nothing under their domains may be redefined here.
    Error messages never echo file contents.
    """
    location = env.get(PRIVATE_FILE_VARIABLE, "").strip()
    if not location:
        raise CrmConfigurationError(
            f"data centre {PRIVATE_DATA_CENTER!r} is private: set {PRIVATE_FILE_VARIABLE} "
            "to your configuration file. There is no default."
        )
    try:
        raw = json.loads(_read_owner_only(Path(location)))
    except ValueError:
        raise CrmConfigurationError("The private data centre file is not valid JSON") from None
    if not isinstance(raw, dict) or not _REQUIRED_KEYS <= set(raw) <= _REQUIRED_KEYS | _OPTIONAL_KEYS:
        raise CrmConfigurationError(
            f"The private data centre file must contain exactly {sorted(_REQUIRED_KEYS)} "
            f"and optionally {sorted(_OPTIONAL_KEYS)}"
        )
    if raw["name"] != PRIVATE_DATA_CENTER:
        raise CrmConfigurationError(
            f"The private data centre name must be {PRIVATE_DATA_CENTER!r}; "
            "public data centres cannot be redefined"
        )
    extra = raw.get("extra_api_domain_hosts", [])
    if not isinstance(extra, list):
        raise CrmConfigurationError("extra_api_domain_hosts must be a list")
    hosts = [raw["api_host"], raw["accounts_host"], *extra]
    if not all(isinstance(h, str) and _HOSTNAME.fullmatch(h) for h in hosts):
        raise CrmConfigurationError("Private data centre hosts must be bare lower-case host names")
    public_domains = {h.split(".", 1)[1] for h in public_hosts}
    if any(h == d or h.endswith("." + d) for h in hosts for d in public_domains):
        raise CrmConfigurationError("Public Zoho domains cannot be used by a private data centre")
    if len({_parent_domain(h) for h in hosts}) != 1:
        raise CrmConfigurationError("Private data centre hosts must share one parent domain")
    return PrivateDataCenter(raw["api_host"], raw["accounts_host"], frozenset(extra))
