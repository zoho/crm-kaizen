"""The private data centre file: opt-in, strictly validated, never a way to redirect public ones."""

from __future__ import annotations

import json
import os

import pytest

from zoho_dedupe import live_preflight as lp
from zoho_dedupe.crm import CrmConfigurationError, ZohoSettings, private_environment
from zoho_dedupe.crm.guard import restrict_transport
from zoho_dedupe.crm.transport import HttpRequest, HttpResponse
from zoho_dedupe.merge.errors import MergeInputError
from zoho_dedupe.merge.request import PreparedRequest

GOOD = {
    "name": "local",
    "api_host": "crm.internal.example",
    "accounts_host": "accounts.internal.example",
    "extra_api_domain_hosts": ["api.internal.example"],
}
ENV = {"ZOHO_ENV": "test", "ZOHO_DC": "local", "ZOHO_CLIENT_ID": "cid",
       "ZOHO_CLIENT_SECRET": "secret", "ZOHO_REFRESH_TOKEN": "refresh"}


def _write(tmp_path, payload, mode: int = 0o600):
    path = tmp_path / "dc.json"
    path.write_text(payload if isinstance(payload, str) else json.dumps(payload), encoding="utf-8")
    path.chmod(mode)
    return path


def _load(path) -> ZohoSettings:
    return ZohoSettings.from_env({**ENV, "ZOHO_DC_FILE": str(path)})


def test_valid_private_file_is_used(tmp_path) -> None:
    settings = _load(_write(tmp_path, GOOD))

    assert settings.token_url == "https://accounts.internal.example/oauth/v2/token"
    assert settings.api_base_url == "https://crm.internal.example/crm/v8"


@pytest.mark.parametrize("location", [None, "", "dc.json", "/nonexistent/dc.json"])
def test_local_never_falls_back_to_a_default(location) -> None:
    env = dict(ENV) if location is None else {**ENV, "ZOHO_DC_FILE": location}

    with pytest.raises(CrmConfigurationError):
        ZohoSettings.from_env(env)


@pytest.mark.skipif(not hasattr(os, "getuid"), reason="POSIX permissions")
def test_shared_or_linked_file_is_refused(tmp_path) -> None:
    with pytest.raises(CrmConfigurationError, match="chmod 600"):
        _load(_write(tmp_path, GOOD, mode=0o644))
    target = _write(tmp_path, GOOD)
    link = tmp_path / "link.json"
    link.symlink_to(target)
    with pytest.raises(CrmConfigurationError, match="regular file"):
        _load(link)


@pytest.mark.parametrize(
    "change",
    [
        {"name": "com"},
        {"unexpected": True},
        {"api_host": "www.zohoapis.com"},
        {"accounts_host": "accounts.zoho.in"},
        {"extra_api_domain_hosts": ["evil.zohoapis.eu"]},
        {"api_host": "10.0.0.5"},
        {"api_host": "crm.internal.example:8443"},
        {"api_host": "https://crm.internal.example"},
        {"api_host": "user@crm.internal.example"},
        {"api_host": "crm.internal.example/crm"},
        {"accounts_host": "accounts.attacker.test"},
        {"extra_api_domain_hosts": "api.internal.example"},
        {"extra_api_domain_hosts": [None]},
    ],
)
def test_untrusted_or_invalid_content_is_refused(tmp_path, change) -> None:
    with pytest.raises(CrmConfigurationError):
        _load(_write(tmp_path, {**GOOD, **change}))


@pytest.mark.parametrize("payload", ["not json", "[]", '{"name": "local"}'])
def test_malformed_file_is_refused(tmp_path, payload) -> None:
    with pytest.raises(CrmConfigurationError):
        _load(_write(tmp_path, payload))


def test_public_data_centre_ignores_the_private_file(tmp_path) -> None:
    path = _write(tmp_path, {**GOOD, "name": "com"})

    settings = ZohoSettings.from_env({**ENV, "ZOHO_DC": "com", "ZOHO_DC_FILE": str(path)})

    assert settings.private is None
    assert settings.token_url == "https://accounts.zoho.com/oauth/v2/token"


@pytest.mark.parametrize("addresses", [["8.8.8.8"], ["10.0.0.5", "8.8.8.8"], []])
def test_no_token_is_sent_unless_the_host_is_private(tmp_path, monkeypatch, addresses) -> None:
    settings = _load(_write(tmp_path, GOOD))
    monkeypatch.setattr(private_environment, "resolve_host", lambda host: addresses)
    sent = []
    guarded = restrict_transport(lambda r: sent.append(r) or HttpResponse(200, {}, b""), settings)

    with pytest.raises(CrmConfigurationError, match="Nothing was sent"):
        guarded(HttpRequest("POST", settings.token_url, {}, b"secret"))
    assert sent == []


def test_merge_url_preview_uses_only_the_private_file(tmp_path, monkeypatch) -> None:
    request = PreparedRequest("POST", "/crm/v8/Leads/1/actions/merge")
    monkeypatch.delenv("ZOHO_DC_FILE", raising=False)
    with pytest.raises(MergeInputError):
        request.url("local")

    monkeypatch.setenv("ZOHO_DC_FILE", str(_write(tmp_path, GOOD)))

    assert request.url("local") == "https://crm.internal.example/crm/v8/Leads/1/actions/merge"


def test_live_preflight_requires_an_explicit_data_centre(tmp_path, capsys) -> None:
    def no_dns(host):
        raise AssertionError("resolved without a data centre")

    assert lp.main(["--pair-id", "p", "--output", str(tmp_path / "out")],
                   resolver=no_dns, env={}) == 1
    assert "--data-center is required" in capsys.readouterr().err
    assert not (tmp_path / "out").exists()
