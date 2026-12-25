from __future__ import annotations

import json
import urllib.parse
from pathlib import Path

import pytest

from zoho_dedupe.config import load_config
from zoho_dedupe.crm import (
    EXPECTED_SCOPE,
    CrmApiError,
    CrmApiHostError,
    CrmAuthError,
    CrmConfigurationError,
    CrmGrantedScopeError,
    CrmMappingError,
    CrmRateLimitError,
    CrmRequestNotAllowedError,
    CrmScopeError,
    ZohoSettings,
    fetch_leads_dataset,
    leads_to_dataset,
)
from zoho_dedupe.crm.auth import TokenProvider
from zoho_dedupe.crm.client import ZohoLeadsClient
from zoho_dedupe.crm.guard import restrict_transport
from zoho_dedupe.crm.sanitize import sanitize_text
from zoho_dedupe.crm import private_environment
from zoho_dedupe.crm.private_environment import PrivateDataCenter
from zoho_dedupe.crm.settings import DATA_CENTERS
from zoho_dedupe.crm.transport import HttpRequest, HttpResponse

CONFIG = load_config(Path(__file__).parents[1] / "config.example.json")
PRIVATE_DC = PrivateDataCenter(
    "crm.internal.example", "accounts.internal.example", frozenset({"api.internal.example"})
)
SECRETS = ("the-client-id", "the-client-secret", "the-refresh-token", "access-1")
SETTINGS = ZohoSettings("the-client-id", "the-client-secret", "the-refresh-token")


def _json(status: int, payload: object, **headers: str) -> HttpResponse:
    return HttpResponse(status, headers, json.dumps(payload).encode())


_OMIT = object()
GOOD_API_DOMAIN = "https://www.zohoapis.com"


def _token(
    token: str = "access-1",
    api_domain: object = GOOD_API_DOMAIN,
    scope: object = EXPECTED_SCOPE,
    **extra: object,
) -> HttpResponse:
    payload: dict[str, object] = {"access_token": token, "expires_in": 3600, **extra}
    if api_domain is not _OMIT:
        payload["api_domain"] = api_domain
    if scope is not _OMIT:
        payload["scope"] = scope
    return _json(200, payload)


def _lead(record_id: str, **fields: object) -> dict[str, object]:
    return {"id": record_id, **fields}


class FakeTransport:
    def __init__(self, *responses: HttpResponse) -> None:
        self.responses = list(responses)
        self.requests: list[HttpRequest] = []

    def __call__(self, request: HttpRequest) -> HttpResponse:
        self.requests.append(request)
        return self.responses.pop(0)

    def api_requests(self) -> list[HttpRequest]:
        return [r for r in self.requests if "/crm/v8/" in r.url]


def _fetch(transport: FakeTransport, **kwargs):
    sleeps: list[float] = []
    result = fetch_leads_dataset(
        CONFIG, SETTINGS, transport=transport, sleep=sleeps.append, **kwargs
    )
    return result, sleeps


def test_preserves_string_ids_and_maps_missing_fields_to_none() -> None:
    big_id = "5725767000012345678"
    transport = FakeTransport(
        _token(),
        _json(
            200,
            {
                "data": [
                    _lead(big_id, Last_Name="Smith", Email=None),
                    _lead("5725767000012345679", Email="a@example.com"),
                    _lead("5725767000012345680", Company=None),
                ],
                "info": {"more_records": False},
            },
        ),
    )

    result, _ = _fetch(transport)

    ids = [r.record_id for r in result.dataset.records]
    assert ids == [big_id, "5725767000012345679"]
    assert all(isinstance(i, str) for i in ids)
    first = result.dataset.records[0].values
    assert first["Last_Name"] == "Smith" and first["Email"] is None
    assert first["Phone"] is None  # field absent from the CRM response
    assert set(first) == set(CONFIG.source_fields())
    assert result.fetched_count == 3
    assert result.skipped_record_ids == ("5725767000012345680",)


def test_request_is_get_only_with_configured_fields_and_limit() -> None:
    transport = FakeTransport(_token(), _json(200, {"data": [], "info": {}}))

    _fetch(transport)

    (request,) = transport.api_requests()
    assert request.method == "GET" and request.body is None
    parsed = urllib.parse.urlparse(request.url)
    assert parsed.path == "/crm/v8/Leads"
    query = urllib.parse.parse_qs(parsed.query)
    assert query["fields"] == [",".join(CONFIG.source_fields())]
    assert query["per_page"] == ["20"] and "page_token" not in query
    assert request.headers["Authorization"] == "Zoho-oauthtoken access-1"


def _page(ids, more=True, token=None):
    info = {"more_records": more, "next_page_token": token}
    return _json(200, {"data": [_lead(i, Email=f"{i}@x.example") for i in ids],
                       "info": info})


def _query(request: HttpRequest) -> dict[str, list[str]]:
    return urllib.parse.parse_qs(urllib.parse.urlparse(request.url).query)


def test_paginates_with_page_numbers_and_truncates_to_limit() -> None:
    transport = FakeTransport(_token(), _page(["1", "2"]), _page(["3", "4"]))

    result, _ = _fetch(transport, limit=3)

    assert [r.record_id for r in result.dataset.records] == ["1", "2", "3"]
    first, second = (_query(r) for r in transport.api_requests())
    assert first["page"] == ["1"] and second["page"] == ["2"]
    assert first["per_page"] == second["per_page"] == ["3"]
    assert "page_token" not in first and "page_token" not in second


def test_limit_above_200_uses_per_page_200_and_stops_at_limit() -> None:
    ids = [str(n) for n in range(1, 451)]
    transport = FakeTransport(
        _token(), _page(ids[:200]), _page(ids[200:400]), _page(ids[400:450])
    )

    result, _ = _fetch(transport, limit=450)

    assert len(result.dataset.records) == 450
    queries = [_query(r) for r in transport.api_requests()]
    assert [q["page"] for q in queries] == [["1"], ["2"], ["3"]]
    assert all(q["per_page"] == ["200"] for q in queries)


def test_maximum_limit_fetches_exactly_ten_pages_of_200() -> None:
    pages = [
        _page([str(n) for n in range(p * 200 + 1, p * 200 + 201)])
        for p in range(10)
    ]
    transport = FakeTransport(_token(), *pages)

    result, _ = _fetch(transport, limit=2000)

    assert len(result.dataset.records) == 2000
    assert len(transport.api_requests()) == 10


def test_no_request_is_made_after_limit_is_reached() -> None:
    transport = FakeTransport(_token(), _page(["1", "2", "3"]))

    result, _ = _fetch(transport, limit=3)

    assert len(result.dataset.records) == 3
    assert len(transport.api_requests()) == 1


def test_stops_on_empty_page_even_if_more_records_is_reported() -> None:
    transport = FakeTransport(
        _token(), _page(["1"], token="t1"), _page([], token="t2"))

    result, _ = _fetch(transport, limit=10)

    assert [r.record_id for r in result.dataset.records] == ["1"]
    assert len(transport.api_requests()) == 2


def test_stops_when_more_records_is_false() -> None:
    transport = FakeTransport(_token(), _page(["1", "2"], more=False))

    result, _ = _fetch(transport, limit=10)

    assert len(result.dataset.records) == 2
    assert len(transport.api_requests()) == 1


def test_repeated_page_token_aborts() -> None:
    transport = FakeTransport(
        _token(), _page(["1"], token="same"), _page(["2"], token="same"))

    with pytest.raises(CrmApiError, match="Repeated next_page_token"):
        _fetch(transport, limit=10)
    assert len(transport.api_requests()) == 2


def test_record_repeated_across_pages_aborts() -> None:
    transport = FakeTransport(_token(), _page(["1", "2"]), _page(["2", "3"]))

    with pytest.raises(CrmApiError, match="already-received"):
        _fetch(transport, limit=10)
    assert len(transport.api_requests()) == 2


def test_page_limit_is_a_hard_stop_and_never_returns_a_partial_result() -> None:
    # The server keeps answering with small pages; never exceed 10 requests.
    pages = [_page([f"{p}-{n}" for n in range(5)]) for p in range(50)]
    transport = FakeTransport(_token(), *pages)

    with pytest.raises(CrmApiError, match="Page limit"):
        _fetch(transport, limit=2000)
    assert len(transport.api_requests()) == 10


def test_empty_204_returns_empty_dataset() -> None:
    result, _ = _fetch(FakeTransport(_token(), HttpResponse(204, {}, b"")))

    assert result.dataset.records == ()


def test_refreshes_token_once_after_401() -> None:
    transport = FakeTransport(
        _token("access-1"),
        _json(401, {"code": "INVALID_TOKEN", "message": "expired"}),
        _token("access-2"),
        _json(200, {"data": [_lead("1", Email="a@x.example")], "info": {}}),
    )

    result, _ = _fetch(transport)

    assert len(result.dataset.records) == 1
    assert transport.api_requests()[1].headers["Authorization"].endswith("access-2")


def test_retries_rate_limit_with_retry_after_then_gives_up() -> None:
    limited = _json(429, {"code": "TOO_MANY_REQUESTS", "message": "slow"},
                    **{"retry-after": "7"})
    ok = _json(200, {"data": [_lead("1", Email="a@x.example")], "info": {}})

    result, sleeps = _fetch(FakeTransport(_token(), limited, ok))
    assert len(result.dataset.records) == 1 and sleeps == [7.0]

    with pytest.raises(CrmRateLimitError):
        _fetch(FakeTransport(_token(), limited, limited, limited, limited))


def test_scope_and_permission_errors_are_not_retried() -> None:
    mismatch = _json(401, {"code": "OAUTH_SCOPE_MISMATCH", "message": "scope"})
    with pytest.raises(CrmScopeError) as scope_error:
        _fetch(FakeTransport(_token(), mismatch))
    assert scope_error.value.code == "OAUTH_SCOPE_MISMATCH"

    denied = _json(403, {"code": "NO_PERMISSION", "message": "no"})
    with pytest.raises(CrmScopeError):
        _fetch(FakeTransport(_token(), denied))


def test_server_error_retried_once_and_bad_request_raises() -> None:
    boom = _json(500, {"code": "INTERNAL_ERROR", "message": "oops"})
    ok = _json(200, {"data": [_lead("1", Email="a@x.example")], "info": {}})
    result, sleeps = _fetch(FakeTransport(_token(), boom, ok))
    assert len(result.dataset.records) == 1 and sleeps == [10.0]

    with pytest.raises(CrmApiError):
        _fetch(FakeTransport(_token(), boom, boom))
    with pytest.raises(CrmApiError) as bad:
        _fetch(FakeTransport(_token(), _json(400, {"code": "INVALID_DATA",
                                                    "message": "bad"})))
    assert bad.value.code == "INVALID_DATA"


def test_failed_token_refresh_and_errors_do_not_leak_secrets() -> None:
    transport = FakeTransport(_json(200, {"error": "invalid_code"}))
    with pytest.raises(CrmAuthError) as exc:
        _fetch(transport)
    assert not any(secret in str(exc.value) for secret in SECRETS)
    assert not any(secret in repr(SETTINGS) for secret in SECRETS)


def test_rejects_missing_id_and_duplicate_ids() -> None:
    page = {"data": [{"Email": "a@x.example"}], "info": {}}
    with pytest.raises(CrmMappingError):
        _fetch(FakeTransport(_token(), _json(200, page)))

    # Duplicates within one page are caught by the client, and the mapper
    # independently refuses them.
    with pytest.raises(CrmApiError, match="already-received"):
        _fetch(FakeTransport(_token(), _page(["1", "1"], more=False)))
    with pytest.raises(CrmMappingError):
        leads_to_dataset([_lead("1", Email="a"), _lead("1", Email="b")],
                         CONFIG.source_fields())


def test_settings_require_test_guard_and_credentials() -> None:
    env = {
        "ZOHO_CLIENT_ID": "i",
        "ZOHO_CLIENT_SECRET": "s",
        "ZOHO_REFRESH_TOKEN": "r",
    }
    with pytest.raises(CrmConfigurationError, match="ZOHO_ENV=test"):
        ZohoSettings.from_env(env)
    with pytest.raises(CrmConfigurationError, match="ZOHO_REFRESH_TOKEN"):
        ZohoSettings.from_env({"ZOHO_ENV": "test", "ZOHO_CLIENT_ID": "i",
                               "ZOHO_CLIENT_SECRET": "s"})
    settings = ZohoSettings.from_env({**env, "ZOHO_ENV": "test", "ZOHO_DC": "eu"})
    assert settings.api_base_url == "https://www.zohoapis.eu/crm/v8"


def test_http_response_repr_hides_body_and_headers() -> None:
    response = HttpResponse(
        200, {"set-cookie": "HEADER-SECRET"}, b'{"access_token": "BODY-SECRET"}'
    )

    text = repr(response)

    assert "BODY-SECRET" not in text and "HEADER-SECRET" not in text
    assert "200" in text


@pytest.mark.parametrize("limit", [True, False, 20.0, 20.5, "20", None])
def test_limit_must_be_a_strict_integer(limit) -> None:
    transport = FakeTransport()

    with pytest.raises(TypeError):
        _fetch(transport, limit=limit)
    assert transport.requests == []


@pytest.mark.parametrize("limit", [0, -1, 2001])
def test_limit_must_be_between_1_and_2000(limit: int) -> None:
    transport = FakeTransport()

    with pytest.raises(ValueError):
        _fetch(transport, limit=limit)
    assert transport.requests == []


@pytest.mark.parametrize("limit", [1, 2000])
def test_limit_boundaries_are_accepted(limit: int) -> None:
    transport = FakeTransport(_token(), HttpResponse(204, {}, b""))

    result, _ = _fetch(transport, limit=limit)

    assert result.dataset.records == ()


def test_fields_must_be_a_sequence_of_names_within_the_zoho_limit() -> None:
    client = ZohoLeadsClient(SETTINGS, FakeTransport())
    for bad in ("Email", [], [""], ["Email", 3]):
        with pytest.raises(ValueError):
            client.fetch_leads(bad, 20)
    with pytest.raises(ValueError):
        client.fetch_leads([f"F{n}" for n in range(51)], 20)


def _guarded():
    inner = FakeTransport(*[HttpResponse(204, {}, b"")] * 5)
    return inner, restrict_transport(inner, SETTINGS)


LEADS = "https://www.zohoapis.com/crm/v8/Leads"


@pytest.mark.parametrize(
    "request_",
    [
        HttpRequest("POST", LEADS, {}, b"{}"),
        HttpRequest("PUT", LEADS, {}, b"{}"),
        HttpRequest("PATCH", LEADS, {}, b"{}"),
        HttpRequest("DELETE", LEADS + "?ids=1"),
        HttpRequest("GET", LEADS, {}, b"body"),
        HttpRequest("GET", "https://www.zohoapis.com/crm/v8/Contacts?fields=Email"),
        HttpRequest("GET", "https://www.zohoapis.com/crm/v8/Leads/123"),
        HttpRequest("GET", "https://www.zohoapis.com/crm/v8/Leads/"),
        HttpRequest("GET", "https://www.zohoapis.com//crm/v8/Leads"),
        HttpRequest("GET", "https://www.zohoapis.com/crm/v8/%4Ceads"),
        HttpRequest("GET", "https://www.zohoapis.com/crm/v8/leads"),
        HttpRequest("GET", "https://user@www.zohoapis.com/crm/v8/Leads"),
        HttpRequest("GET", "https://www.zohoapis.com:8443/crm/v8/Leads"),
        HttpRequest("GET", "https://WWW.ZOHOAPIS.COM/crm/v8/Leads"),
        HttpRequest("GET", "https://www.zohoapis.com.evil.example/crm/v8/Leads"),
        HttpRequest("GET", "https://crm.internal.example/crm/v8/Leads"),
        HttpRequest("HEAD", LEADS),
        HttpRequest("OPTIONS", LEADS),
        HttpRequest("GET", "https://www.zohoapis.com/crm/v8/Leads/actions/mass_update"),
        HttpRequest("GET", "https://www.zohoapis.com/crm/v8/coql"),
        HttpRequest("GET", "http://www.zohoapis.com/crm/v8/Leads"),
        HttpRequest("GET", "https://www.zohoapis.in/crm/v8/Leads"),
        HttpRequest("GET", "https://evil.example/crm/v8/Leads"),
        HttpRequest("GET", "https://www.zohoapis.com/crm/v2/Leads"),
        HttpRequest("GET", LEADS + "?fields=Email&ids=1"),
        HttpRequest("GET", LEADS + "#frag"),
        HttpRequest("POST", "https://accounts.zoho.com/oauth/v2/token?x=1", {}, b""),
        HttpRequest("POST", "https://accounts.zoho.in/oauth/v2/token", {}, b""),
        HttpRequest("POST", "https://accounts.zoho.com/oauth/v2/revoke", {}, b""),
    ],
)
def test_guard_blocks_everything_but_leads_get_and_token_refresh(request_) -> None:
    inner, guarded = _guarded()

    with pytest.raises(CrmRequestNotAllowedError):
        guarded(request_)
    assert inner.requests == []


def test_guard_allows_leads_get_and_token_refresh() -> None:
    inner, guarded = _guarded()

    guarded(HttpRequest("GET", LEADS + "?fields=Email&per_page=20&page=1"))
    guarded(HttpRequest("POST", SETTINGS.token_url, {}, b"grant_type=refresh_token"))

    assert [r.method for r in inner.requests] == ["GET", "POST"]


def test_client_transport_is_guarded_for_token_refresh_too() -> None:
    inner = FakeTransport()
    client = ZohoLeadsClient(SETTINGS, inner)

    with pytest.raises(CrmRequestNotAllowedError):
        client._transport(HttpRequest("DELETE", LEADS + "?ids=1"))
    assert inner.requests == []


def test_data_center_is_validated_when_constructed_directly() -> None:
    for bad in ("us", "IN", "", None, "com/evil"):
        with pytest.raises(CrmConfigurationError):
            ZohoSettings("id", "secret", "refresh", bad)


def test_india_data_center_urls() -> None:
    settings = ZohoSettings("id", "secret", "refresh", "in")

    assert settings.api_base_url == "https://www.zohoapis.in/crm/v8"
    assert settings.token_url == "https://accounts.zoho.in/oauth/v2/token"
    transport = FakeTransport(
        _token(api_domain="https://www.zohoapis.in"), HttpResponse(204, {}, b"")
    )
    result = fetch_leads_dataset(
        CONFIG, settings, transport=transport, sleep=lambda s: None
    )
    assert transport.requests[0].url == settings.token_url
    assert transport.requests[1].url.startswith("https://www.zohoapis.in/crm/v8/Leads?")
    assert result.api_host == "www.zohoapis.in"


def _only_token_request(transport: FakeTransport) -> bool:
    """True if nothing but the single OAuth token POST was sent (no CRM GET)."""
    return [(r.method, r.url) for r in transport.requests] == [
        ("POST", SETTINGS.token_url)
    ]


def test_matching_api_host_and_expected_scope_are_accepted_and_reported() -> None:
    transport = FakeTransport(_token(), HttpResponse(204, {}, b""))

    result, _ = _fetch(transport)

    assert result.granted_scope == EXPECTED_SCOPE == "ZohoCRM.modules.leads.read"
    assert result.api_host == "www.zohoapis.com"
    assert [r.method for r in transport.requests] == ["POST", "GET"]


@pytest.mark.parametrize("api_domain", ["https://www.zohoapis.com",
                                        "https://www.zohoapis.com/"])
def test_bare_https_origin_is_accepted(api_domain: str) -> None:
    transport = FakeTransport(_token(api_domain=api_domain), HttpResponse(204, {}, b""))

    result, _ = _fetch(transport)

    assert result.api_host == "www.zohoapis.com"


@pytest.mark.parametrize(
    "api_domain",
    [
        "https://www.zohoapis.in",
        "https://www.zohoapis.eu",
        "https://crm.internal.example",
        "https://www.zohoapis.internal.example",
        "https://api.internal.example",
        "https://zohoapis.com",
        "https://www.zohoapis.com.evil.example",
        "https://evil.example",
        "https://www.zohoapis.com.",
    ],
)
def test_mismatching_api_host_aborts_before_any_crm_request(api_domain: str) -> None:
    transport = FakeTransport(_token(api_domain=api_domain))

    with pytest.raises(CrmApiHostError, match="not the approved API host"):
        _fetch(transport)
    assert _only_token_request(transport)


@pytest.mark.parametrize("api_domain", [_OMIT, None, "", 123, ["https://www.zohoapis.com"]])
def test_missing_api_domain_aborts_before_any_crm_request(api_domain) -> None:
    transport = FakeTransport(_token(api_domain=api_domain))

    with pytest.raises(CrmApiHostError, match="no api_domain"):
        _fetch(transport)
    assert _only_token_request(transport)


@pytest.mark.parametrize(
    "api_domain",
    [
        "www.zohoapis.com",
        "//www.zohoapis.com",
        "http://www.zohoapis.com",
        "ftp://www.zohoapis.com",
        "https://",
        "https://www.zohoapis.com:443",
        "https://www.zohoapis.com:",
        "https://user@www.zohoapis.com",
        "https://user:pw@www.zohoapis.com",
        "https://www.zohoapis.com/crm",
        "https://www.zohoapis.com?x=1",
        "https://www.zohoapis.com#frag",
        "https://[::1",
        " https://www.zohoapis.com",
        "https://www.zohoapis.com\n",
        "https://www.zohoapis.com evil.example",
    ],
)
def test_malformed_api_domain_aborts_before_any_crm_request(api_domain: str) -> None:
    transport = FakeTransport(_token(api_domain=api_domain))

    with pytest.raises(CrmApiHostError):
        _fetch(transport)
    assert _only_token_request(transport)


def test_service_api_domains_is_never_used_as_a_fallback() -> None:
    approved_elsewhere = {"service_api_domains": {"zohocrm": "https://www.zohoapis.com/crm"}}
    no_domain = FakeTransport(_token(api_domain=_OMIT, **approved_elsewhere))
    with pytest.raises(CrmApiHostError, match="no api_domain"):
        _fetch(no_domain)
    assert _only_token_request(no_domain)

    wrong_domain = FakeTransport(
        _token(api_domain="https://www.zohoapis.eu", **approved_elsewhere)
    )
    with pytest.raises(CrmApiHostError):
        _fetch(wrong_domain)
    assert _only_token_request(wrong_domain)


@pytest.mark.parametrize(
    "scope",
    [
        "ZohoCRM.modules.contacts.read",
        "ZohoCRM.modules.READ",
        "ZohoCRM.modules.leads.READ",
        "ZohoCRM.users.read",
        "ZohoCRM.modules.leads.read.extra",
        "ZohoCRM.modules.leads.read ZohoCRM.modules.contacts.read",
        "ZohoCRM.modules.leads.read,ZohoCRM.modules.contacts.read",
        "ZohoCRM.modules.leads.read ZohoCRM.modules.leads.read",
    ],
)
def test_unexpected_scope_aborts_before_any_crm_request(scope: str) -> None:
    transport = FakeTransport(_token(scope=scope))

    with pytest.raises(CrmGrantedScopeError, match="not exactly the expected scope"):
        _fetch(transport)
    assert _only_token_request(transport)


@pytest.mark.parametrize(
    "scope",
    [
        "ZohoCRM.modules.leads.write",
        "ZohoCRM.modules.leads.update",
        "ZohoCRM.modules.leads.delete",
        "ZohoCRM.modules.leads.create",
        "ZohoCRM.modules.leads.ALL",
        "ZohoCRM.modules.leads.all",
        "ZohoCRM.modules.ALL",
        "ZohoCRM.modules.WRITE",
        "ZohoCRM.modules.leads.read ZohoCRM.modules.leads.write",
        "ZohoCRM.modules.leads.read,ZohoCRM.modules.leads.ALL",
        "ZohoCRM.modules.leads.read ZohoCRM.modules.ALL",
    ],
)
def test_write_or_broader_scope_aborts_before_any_crm_request(scope: str) -> None:
    transport = FakeTransport(_token(scope=scope))

    with pytest.raises(CrmGrantedScopeError):
        _fetch(transport)
    assert _only_token_request(transport)


@pytest.mark.parametrize("scope", [_OMIT, None, "", "   ", 5, ["ZohoCRM.modules.leads.read"]])
def test_missing_scope_aborts_before_any_crm_request(scope) -> None:
    transport = FakeTransport(_token(scope=scope))

    with pytest.raises(CrmGrantedScopeError, match="no scope"):
        _fetch(transport)
    assert _only_token_request(transport)


def test_failed_validation_is_not_cached_and_hides_the_token() -> None:
    hostile = _token("access-1", api_domain="https://access-1.evil.example")
    provider = TokenProvider(SETTINGS, FakeTransport(hostile, hostile))

    for _ in range(2):  # a rejected token must be re-validated, never reused
        with pytest.raises(CrmApiHostError) as exc:
            provider.get_token()
        assert "access-1" not in str(exc.value)
        assert provider.api_host is None and provider.granted_scope is None


def test_scope_error_text_is_sanitised_and_secrets_redacted() -> None:
    noisy = "the-refresh-token\n" + "w" * 1000
    transport = FakeTransport(_token(scope=noisy))

    with pytest.raises(CrmGrantedScopeError) as exc:
        _fetch(transport)

    text = str(exc.value)
    assert "the-refresh-token" not in text and "\n" not in text and len(text) < 400


@pytest.mark.parametrize(
    "data_center, api_host, accounts_host",
    [
        ("com", "www.zohoapis.com", "accounts.zoho.com"),
        ("eu", "www.zohoapis.eu", "accounts.zoho.eu"),
        ("in", "www.zohoapis.in", "accounts.zoho.in"),
        ("com.au", "www.zohoapis.com.au", "accounts.zoho.com.au"),
        ("com.cn", "www.zohoapis.com.cn", "accounts.zoho.com.cn"),
    ],
)
def test_production_hosts_are_unchanged(
    data_center: str, api_host: str, accounts_host: str
) -> None:
    settings = ZohoSettings("id", "secret", "refresh", data_center)

    assert DATA_CENTERS[data_center] == (api_host, accounts_host)
    assert settings.api_base_url == f"https://{api_host}/crm/v8"
    assert settings.token_url == f"https://{accounts_host}/oauth/v2/token"


@pytest.fixture
def private_dns(monkeypatch):
    monkeypatch.setattr(private_environment, "resolve_host", lambda host: ["10.0.0.5"])


def _local() -> ZohoSettings:
    return ZohoSettings("id", "secret", "refresh", "local", PRIVATE_DC)


def test_only_known_public_data_centers_are_built_in() -> None:
    assert set(DATA_CENTERS) == {"com", "eu", "in", "com.au", "com.cn"}
    local = _local()
    # The extra domain is only ever compared with the token response, never requested.
    assert "api.internal.example" in local.accepted_api_domain_hosts
    assert local.api_host != "api.internal.example"
    assert "api.internal.example" not in local.token_url
    with pytest.raises(CrmConfigurationError):
        ZohoSettings("id", "secret", "refresh", "local")
    with pytest.raises(CrmConfigurationError, match="cannot be overridden"):
        ZohoSettings("id", "secret", "refresh", "com", PRIVATE_DC)


def test_local_environment_sends_requests_only_to_the_approved_host(private_dns) -> None:
    local = _local()
    transport = FakeTransport(
        _token(api_domain="https://api.internal.example"), HttpResponse(204, {}, b"")
    )

    result = fetch_leads_dataset(
        CONFIG, local, transport=transport, sleep=lambda s: None
    )

    assert [(r.method, urllib.parse.urlsplit(r.url).netloc) for r in transport.requests] == [
        ("POST", "accounts.internal.example"),
        ("GET", "crm.internal.example"),
    ]
    assert transport.requests[1].url.startswith("https://crm.internal.example/crm/v8/Leads?")
    assert result.api_host == "crm.internal.example"
    assert result.token_api_domain_host == "api.internal.example"
    assert result.granted_scope == EXPECTED_SCOPE


@pytest.mark.parametrize("api_domain", ["https://api.internal.example",
                                        "https://crm.internal.example"])
def test_local_accepts_only_its_two_known_api_domain_hosts(private_dns, api_domain: str) -> None:
    local = _local()
    transport = FakeTransport(_token(api_domain=api_domain), HttpResponse(204, {}, b""))

    fetch_leads_dataset(CONFIG, local, transport=transport, sleep=lambda s: None)

    assert [r.method for r in transport.requests] == ["POST", "GET"]


@pytest.mark.parametrize(
    "api_domain",
    [
        "https://www.zohoapis.internal.example",
        "https://zohoapis.internal.example",
        "https://internal.example",
        "https://accounts.internal.example",
        "https://evil.internal.example",
        "https://api.internal.example.evil.example",
        "https://api.internal.example:8443",
        "https://api.internal.example/crm",
        "http://api.internal.example",
        "https://www.zohoapis.com",
        "https://www.zohoapis.in",
    ],
)
def test_local_rejects_every_other_api_domain_before_any_crm_request(
    private_dns, api_domain: str,
) -> None:
    local = _local()
    transport = FakeTransport(_token(api_domain=api_domain))

    with pytest.raises(CrmApiHostError):
        fetch_leads_dataset(CONFIG, local, transport=transport, sleep=lambda s: None)
    assert [r.method for r in transport.requests] == ["POST"]


@pytest.mark.parametrize("data_center", ["com", "eu", "in", "com.au", "com.cn"])
def test_local_exception_does_not_leak_into_production(data_center: str) -> None:
    settings = ZohoSettings("id", "secret", "refresh", data_center)
    for api_domain in ("https://api.internal.example", "https://crm.internal.example"):
        transport = FakeTransport(_token(api_domain=api_domain))
        with pytest.raises(CrmApiHostError):
            fetch_leads_dataset(CONFIG, settings, transport=transport,
                                sleep=lambda s: None)
        assert [r.method for r in transport.requests] == ["POST"]


def test_local_guard_allows_only_the_approved_host_and_leads_get(private_dns) -> None:
    local = _local()
    inner = FakeTransport(*[HttpResponse(204, {}, b"")] * 3)
    guarded = restrict_transport(inner, local)

    guarded(HttpRequest("GET", "https://crm.internal.example/crm/v8/Leads?fields=Email"))
    for blocked in (
        HttpRequest("GET", "https://api.internal.example/crm/v8/Leads"),
        HttpRequest("GET", "https://www.zohoapis.internal.example/crm/v8/Leads"),
        HttpRequest("GET", "https://www.zohoapis.com/crm/v8/Leads"),
        HttpRequest("GET", "https://crm.internal.example/crm/v8/Contacts"),
        HttpRequest("GET", "http://crm.internal.example/crm/v8/Leads"),
        HttpRequest("DELETE", "https://crm.internal.example/crm/v8/Leads?ids=1"),
        HttpRequest("POST", "https://crm.internal.example/crm/v8/Leads", {}, b"{}"),
        HttpRequest("POST", "https://accounts.zoho.com/oauth/v2/token", {}, b""),
    ):
        with pytest.raises(CrmRequestNotAllowedError):
            guarded(blocked)
    assert len(inner.requests) == 1


def test_environment_without_an_approved_api_host_still_fails_closed(
    monkeypatch,
) -> None:
    monkeypatch.setitem(DATA_CENTERS, "unapproved", (None, "accounts.internal.example"))
    settings = ZohoSettings("id", "secret", "refresh", "unapproved")
    transport = FakeTransport(_token())

    with pytest.raises(CrmConfigurationError, match="No approved API host"):
        settings.api_base_url
    with pytest.raises(CrmConfigurationError):
        ZohoLeadsClient(settings, transport)
    with pytest.raises(CrmConfigurationError):
        fetch_leads_dataset(CONFIG, settings, transport=transport, sleep=lambda s: None)
    assert transport.requests == []


def test_sanitize_text_limits_length_and_strips_control_characters() -> None:
    text = sanitize_text("line1\n\x1b[31mred\r\n" + "x" * 1000, max_length=50)

    assert len(text) == 50 and text.endswith("…")
    assert "\n" not in text and "\x1b" not in text
    assert sanitize_text(None) == "" and sanitize_text(123) == ""


def test_sanitize_text_redacts_secrets_before_truncating() -> None:
    secret = "S3CRET-VALUE-123"
    text = sanitize_text("a" * 190 + secret, max_length=200, secrets=[secret])

    assert "S3CRET" not in text and "123" not in text.replace("a", "")


def test_server_error_text_is_sanitised_and_secrets_redacted() -> None:
    hostile = {
        "code": "C" * 500,
        "message": "bad\nrequest the-refresh-token access-1 " + "y" * 1000,
    }
    transport = FakeTransport(_token(), _json(400, hostile))

    with pytest.raises(CrmApiError) as exc:
        _fetch(transport)

    text = str(exc.value)
    assert len(text) < 400 and "\n" not in text
    assert not any(secret in text for secret in SECRETS)
    assert len(exc.value.code) <= 64


def test_token_error_reason_is_sanitised() -> None:
    transport = FakeTransport(
        _json(400, {"error": "the-client-secret\n" + "z" * 500})
    )

    with pytest.raises(CrmAuthError) as exc:
        _fetch(transport)

    assert "the-client-secret" not in str(exc.value)
    assert len(str(exc.value)) < 150


def test_non_finite_retry_after_falls_back_to_backoff() -> None:
    limited = _json(429, {"code": "TOO_MANY_REQUESTS", "message": "slow"},
                    **{"retry-after": "nan"})
    ok = _json(200, {"data": [_lead("1", Email="a@x.example")], "info": {}})

    _, sleeps = _fetch(FakeTransport(_token(), limited, ok))

    assert sleeps == [2.0]


CLI_ENV = {
    "ZOHO_ENV": "test",
    "ZOHO_DC": "com",
    "ZOHO_CLIENT_ID": "the-client-id",
    "ZOHO_CLIENT_SECRET": "the-client-secret",
    "ZOHO_REFRESH_TOKEN": "the-refresh-token",
}
CONFIG_FILE = str(Path(__file__).parents[1] / "config.example.json")


def _cli_leads_response() -> HttpResponse:
    leads = [
        _lead("5000000000001", First_Name="Ann", Last_Name="Lee", Email="ann@x.example",
              Phone="+1 415-555-0101"),
        _lead("5000000000002", First_Name="Ann", Last_Name="Lee", Email="ANN@x.example",
              Phone="415-555-0101", Country="USA"),
        _lead("5000000000003", First_Name="Bo", Last_Name="Ray", Email="bo@y.example"),
    ]
    return _json(200, {"data": leads, "info": {"more_records": False}})


def test_cli_writes_private_review_reports_and_prints_only_safe_output(
    tmp_path, capsys
) -> None:
    from zoho_dedupe.crm.__main__ import main as crm_main

    out = tmp_path / "review"
    transport = FakeTransport(_token(), _cli_leads_response())

    code = crm_main(["--output", str(out), "--config", CONFIG_FILE],
                    transport=transport, env=CLI_ENV)

    stdout = capsys.readouterr().out
    summary = json.loads(stdout)
    assert code == 0
    assert summary["records_retrieved"] == 3 and summary["candidate_pairs"] == 1
    assert sum(summary["classification_counts"].values()) == 1
    assert summary["record_ids_all_strings"] and summary["granted_scope"] == EXPECTED_SCOPE
    assert [(r["method"], r["path"]) for r in summary["crm_requests"]] == [
        ("POST", "/oauth/v2/token"), ("GET", "/crm/v8/Leads")]
    assert summary["crm_write_requests"] == 0
    # No lead values and no credentials on the terminal.
    for forbidden in ("ann@x.example", "Ann", "Lee", "415", *SECRETS):
        assert forbidden.lower() not in stdout.lower()
    # Reports keep the original CRM IDs and the values reviewers need.
    report_text = (out / "report.json").read_text(encoding="utf-8")
    assert "5000000000001" in report_text and "ann@x.example" in report_text
    assert not any(secret in report_text for secret in SECRETS)
    assert (out.stat().st_mode & 0o777) == 0o700
    assert all((p.stat().st_mode & 0o777) == 0o600 for p in out.iterdir())


def test_cli_refuses_to_overwrite_before_any_request(tmp_path, capsys) -> None:
    from zoho_dedupe.crm.__main__ import main as crm_main

    args = ["--output", str(tmp_path / "review"), "--config", CONFIG_FILE]
    assert crm_main(args, transport=FakeTransport(_token(), _cli_leads_response()),
                    env=CLI_ENV) == 0
    capsys.readouterr()
    second = FakeTransport()

    assert crm_main(args, transport=second, env=CLI_ENV) == 1
    assert second.requests == [] and "Refusing to overwrite" in capsys.readouterr().err


def test_cli_failure_writes_no_reports_and_leaks_nothing(tmp_path, capsys) -> None:
    from zoho_dedupe.crm.__main__ import main as crm_main

    out = tmp_path / "review"
    bad = FakeTransport(_json(400, {"error": "invalid_client the-client-secret"}))

    assert crm_main(["--output", str(out), "--config", CONFIG_FILE],
                    transport=bad, env=CLI_ENV) == 1

    captured = capsys.readouterr()
    assert not out.exists()
    assert not any(s in captured.out + captured.err for s in SECRETS)


@pytest.mark.parametrize("limit", ["0", "-5", "2001", "100000"])
def test_cli_limit_must_be_between_1_and_the_client_maximum(
    tmp_path, limit: str
) -> None:
    from zoho_dedupe.crm.__main__ import main as crm_main

    transport = FakeTransport()
    with pytest.raises(SystemExit):
        crm_main(["--output", str(tmp_path / "r"), "--config", CONFIG_FILE,
                  "--limit", limit], transport=transport, env=CLI_ENV)
    assert transport.requests == []


def test_cli_maximum_comes_from_the_client_and_default_is_still_twenty() -> None:
    from zoho_dedupe.crm import __main__ as cli
    from zoho_dedupe.crm.client import MAX_TOTAL_RECORDS

    assert cli.MAX_TOTAL_RECORDS is MAX_TOTAL_RECORDS == 2000
    assert cli.DEFAULT_LIMIT == 20
    assert not hasattr(cli, "MAX_LIMIT")


def test_cli_help_describes_the_real_limits(capsys) -> None:
    from zoho_dedupe.crm.__main__ import main as crm_main

    with pytest.raises(SystemExit) as exit_info:
        crm_main(["--help"])

    help_text = " ".join(capsys.readouterr().out.split())
    assert exit_info.value.code == 0
    assert "up to 20" not in help_text.lower()
    assert "at most 2000" in help_text and "default 20" in help_text


def test_cli_without_limit_still_requests_twenty(tmp_path) -> None:
    from zoho_dedupe.crm.__main__ import main as crm_main

    transport = FakeTransport(_token(), _cli_leads_response())

    assert crm_main(["--output", str(tmp_path / "r"), "--config", CONFIG_FILE],
                    transport=transport, env=CLI_ENV) == 0
    assert _query(transport.api_requests()[0])["per_page"] == ["20"]


@pytest.mark.parametrize("limit, per_page", [("1", "1"), ("1000", "200"),
                                              ("2000", "200")])
def test_cli_accepts_the_full_limit_range(tmp_path, limit: str, per_page: str) -> None:
    from zoho_dedupe.crm.__main__ import main as crm_main

    server = PagedServer(total=3)  # tiny org keeps the engine run instant

    code = crm_main(["--output", str(tmp_path / "r"), "--config", CONFIG_FILE,
                     "--limit", limit], transport=server, env=CLI_ENV)

    assert code == 0
    assert _query(server.api_requests()[0])["per_page"] == [per_page]
    assert len(server.api_requests()) == 1


class PagedServer:
    """Fake CRM serving ``total`` Leads, at most ``page_size`` per page."""

    def __init__(self, total: int, page_size: int = 200, token=None) -> None:
        self.total, self.page_size, self.token = total, page_size, token
        self.requests: list[HttpRequest] = []

    def __call__(self, request: HttpRequest) -> HttpResponse:
        self.requests.append(request)
        if request.method == "POST":
            return _token()
        query = _query(request)
        page, per_page = int(query["page"][0]), int(query["per_page"][0])
        size = min(per_page, self.page_size)
        start = (page - 1) * size
        ids = [str(8800000000000000000 + n)
               for n in range(start, min(start + size, self.total))]
        if not ids:
            return HttpResponse(204, {}, b"")
        info = {"more_records": start + len(ids) < self.total,
                "next_page_token": self.token(page) if self.token else None}
        data = [_lead(i, First_Name=f"F{i[-4:]}", Last_Name=f"L{i[-4:]}",
                      Email=f"u{i[-6:]}@e.example") for i in ids]
        return _json(200, {"data": data, "info": info})

    def api_requests(self) -> list[HttpRequest]:
        return [r for r in self.requests if r.method == "GET"]


def _fetch_from(server: PagedServer, limit: int):
    return fetch_leads_dataset(CONFIG, SETTINGS, limit=limit, transport=server,
                               sleep=lambda s: None)


def test_retrieves_1000_leads_across_five_pages_of_200() -> None:
    server = PagedServer(total=1000, page_size=200)

    result = _fetch_from(server, 1000)

    ids = [r.record_id for r in result.dataset.records]
    assert len(ids) == 1000 and len(set(ids)) == 1000
    assert all(isinstance(i, str) for i in ids) and ids[0] == "8800000000000000000"
    queries = [_query(r) for r in server.api_requests()]
    assert [q["page"] for q in queries] == [["1"], ["2"], ["3"], ["4"], ["5"]]
    assert all(q["per_page"] == ["200"] and "page_token" not in q for q in queries)


def test_retrieves_1000_leads_when_the_server_returns_100_per_page() -> None:
    server = PagedServer(total=1000, page_size=100)

    result = _fetch_from(server, 1000)

    assert len(result.dataset.records) == 1000
    assert [_query(r)["page"] for r in server.api_requests()] == [[str(p)] for p in range(1, 11)]


def test_distinct_page_tokens_do_not_interfere_with_page_based_paging() -> None:
    server = PagedServer(total=1000, token=lambda page: f"token-{page}")

    result = _fetch_from(server, 1000)

    assert len(result.dataset.records) == 1000
    assert len(server.api_requests()) == 5
    assert all("page_token" not in _query(r) for r in server.api_requests())


def test_repeated_next_page_token_is_rejected_for_a_1000_lead_fetch() -> None:
    server = PagedServer(total=1000, token=lambda page: "same-token")

    with pytest.raises(CrmApiError, match="Repeated next_page_token"):
        _fetch_from(server, 1000)
    assert len(server.api_requests()) == 2


@pytest.mark.parametrize(
    "total, page_size, limit, expect_error",
    [
        (5000, 200, 2000, False),   # 10 pages of 200
        (5000, 200, 1000, False),   # stops at the limit after 5 pages
        (5000, 100, 1000, False),   # 10 pages of 100
        (5000, 100, 2000, True),    # would need 20 pages: must stop at 10
        (5000, 50, 1000, True),     # would need 20 pages: must stop at 10
    ],
)
def test_never_more_than_ten_crm_requests(
    total: int, page_size: int, limit: int, expect_error: bool
) -> None:
    server = PagedServer(total=total, page_size=page_size)

    if expect_error:
        with pytest.raises(CrmApiError, match="Page limit"):
            _fetch_from(server, limit)
    else:
        assert len(_fetch_from(server, limit).dataset.records) == limit
    assert len(server.api_requests()) <= 10
    assert all(r.method in {"GET", "POST"} for r in server.requests)


def test_cli_requires_the_test_environment_guard(tmp_path) -> None:
    from zoho_dedupe.crm.__main__ import main as crm_main

    env = {k: v for k, v in CLI_ENV.items() if k != "ZOHO_ENV"}
    transport = FakeTransport()

    with pytest.raises(CrmConfigurationError, match="ZOHO_ENV=test"):
        crm_main(["--output", str(tmp_path / "r"), "--config", CONFIG_FILE],
                 transport=transport, env=env)
    assert transport.requests == []


# --------------------------------------------------------------------------- #
# Provenance (--provenance / --provenance-only): separate from matching
# --------------------------------------------------------------------------- #

from zoho_dedupe.crm import FINGERPRINT_COLUMN, PROVENANCE_FIELDS  # noqa: E402
from zoho_dedupe.crm.mapping import content_fingerprint  # noqa: E402


def _provenance_leads_response() -> HttpResponse:
    leads = [
        _lead("5000000000001", First_Name="Ann", Last_Name="Lee", Email="ann@x.example",
              Phone="+1 415-555-0101", Created_Time="2026-12-17T14:57:00+05:30"),
        _lead("5000000000002", First_Name="Ann", Last_Name="Lee", Email="ANN@x.example",
              Phone="415-555-0101", Country="USA",
              Created_Time="2026-12-17T14:57:01+05:30"),
        _lead("5000000000003", Created_Time="2026-11-02T09:00:00+05:30"),
    ]
    return _json(200, {"data": leads, "info": {"more_records": False}})


def test_provenance_is_requested_but_never_enters_the_dataset() -> None:
    plain = FakeTransport(_token(), _provenance_leads_response())
    with_prov = FakeTransport(_token(), _provenance_leads_response())

    a = fetch_leads_dataset(CONFIG, SETTINGS, transport=plain, sleep=lambda s: None)
    b = fetch_leads_dataset(CONFIG, SETTINGS, transport=with_prov, sleep=lambda s: None,
                            provenance_fields=PROVENANCE_FIELDS)

    requested = _query(with_prov.api_requests()[0])["fields"][0].split(",")
    assert requested == [*CONFIG.source_fields(), "Created_Time"]
    assert _query(plain.api_requests()[0])["fields"][0].split(",") == list(
        CONFIG.source_fields())
    assert a.dataset == b.dataset and a.provenance == {}
    assert all("Created_Time" not in r.values for r in b.dataset.records)
    assert PROVENANCE_FIELDS == ("Created_Time",)


def test_provenance_covers_every_fetched_lead_including_skipped_ones() -> None:
    transport = FakeTransport(_token(), _provenance_leads_response())

    result = fetch_leads_dataset(CONFIG, SETTINGS, transport=transport,
                                 sleep=lambda s: None,
                                 provenance_fields=PROVENANCE_FIELDS)

    assert result.skipped_record_ids == ("5000000000003",)
    assert set(result.provenance) == {"5000000000001", "5000000000002", "5000000000003"}
    assert result.provenance["5000000000001"]["Created_Time"] == "2026-12-17T14:57:00+05:30"
    assert all(isinstance(k, str) for k in result.provenance)


def test_provenance_fields_cannot_overlap_matching_fields() -> None:
    transport = FakeTransport()

    with pytest.raises(ValueError, match="separate from matching fields"):
        fetch_leads_dataset(CONFIG, SETTINGS, transport=transport,
                            provenance_fields=("Email",))
    assert transport.requests == []


def test_content_fingerprint_ignores_case_and_whitespace_but_not_content() -> None:
    fields = ("First_Name", "Company", "Email")
    base = {"First_Name": "Ann", "Company": "Acme  Corp", "Email": "A@X.example"}

    same = content_fingerprint({"First_Name": " ann", "Company": "ACME Corp ",
                                "Email": "a@x.example"}, fields)
    assert content_fingerprint(base, fields) == same
    assert content_fingerprint({**base, "Email": "b@x.example"}, fields) != same
    assert content_fingerprint({**base, "Email": None}, fields) \
        == content_fingerprint({**base, "Email": ""}, fields)
    assert len(same) == 64


def test_fingerprint_follows_field_order_so_it_can_be_recomputed_from_a_csv() -> None:
    import hashlib

    fields = ("First_Name", "Last_Name")
    expected = hashlib.sha256("ann\x1flee".encode()).hexdigest()

    assert content_fingerprint({"First_Name": "Ann", "Last_Name": "Lee"}, fields) == expected


def test_default_cli_run_has_no_provenance_request_or_file(tmp_path, capsys) -> None:
    from zoho_dedupe.crm.__main__ import main as crm_main

    transport = FakeTransport(_token(), _cli_leads_response())
    out = tmp_path / "r"

    assert crm_main(["--output", str(out), "--config", CONFIG_FILE],
                    transport=transport, env=CLI_ENV) == 0

    summary = json.loads(capsys.readouterr().out)
    assert "Created_Time" not in _query(transport.api_requests()[0])["fields"][0]
    assert not (out / "provenance.csv").exists() and "provenance" not in summary


def test_cli_provenance_writes_a_private_sidecar_next_to_the_normal_reports(
    tmp_path, capsys
) -> None:
    import csv as csv_module
    from zoho_dedupe.crm.__main__ import main as crm_main

    out = tmp_path / "r"
    transport = FakeTransport(_token(), _provenance_leads_response())

    code = crm_main(["--output", str(out), "--config", CONFIG_FILE, "--provenance"],
                    transport=transport, env=CLI_ENV)

    stdout = capsys.readouterr().out
    summary = json.loads(stdout)
    assert code == 0 and (out / "report.json").exists()
    assert summary["candidate_pairs"] == 1
    prov = summary["provenance"]
    assert prov["rows"] == 3 and prov["created_per_day"] == {
        "2026-11-02": 1, "2026-12-17": 2}
    assert prov["created_time_min"].startswith("2026-11-02")
    with (out / "provenance.csv").open(encoding="utf-8", newline="") as file:
        rows = list(csv_module.DictReader(file))
    assert list(rows[0]) == ["record_id", "Created_Time", FINGERPRINT_COLUMN]
    assert [r["record_id"] for r in rows] == sorted(r["record_id"] for r in rows)
    assert (out / "provenance.csv").stat().st_mode & 0o777 == 0o600
    # Provenance never appears in the matching report.
    assert "Created_Time" not in (out / "report.json").read_text(encoding="utf-8")
    for forbidden in ("ann@x.example", "Ann", "Lee", *SECRETS):
        assert forbidden.lower() not in stdout.lower()
        assert forbidden not in (out / "provenance.csv").read_text(encoding="utf-8")


def test_cli_provenance_only_skips_matching_and_standard_reports(
    tmp_path, capsys
) -> None:
    from zoho_dedupe.crm.__main__ import main as crm_main

    out = tmp_path / "r"
    transport = FakeTransport(_token(), _provenance_leads_response())

    code = crm_main(["--output", str(out), "--config", CONFIG_FILE,
                     "--provenance-only", "--limit", "50"],
                    transport=transport, env=CLI_ENV)

    stdout = capsys.readouterr().out
    summary = json.loads(stdout)
    assert code == 0
    assert [p.name for p in out.iterdir()] == ["provenance.csv"]
    assert not {"candidate_pairs", "classification_counts",
                "human_review_pairs"} & set(summary)
    assert summary["contains_personal_data"] is False
    assert summary["records_retrieved"] == 3 and summary["limit_reached"] is False
    assert summary["crm_write_requests"] == 0
    assert [(r["method"], r["path"]) for r in summary["crm_requests"]] == [
        ("POST", "/oauth/v2/token"), ("GET", "/crm/v8/Leads")]
    for forbidden in ("ann@x.example", "Ann", "Lee", "415", *SECRETS):
        assert forbidden.lower() not in stdout.lower()
    assert (out / "provenance.csv").stat().st_mode & 0o777 == 0o600


def test_provenance_only_never_runs_the_matching_engine(tmp_path, monkeypatch) -> None:
    import zoho_dedupe.crm.__main__ as cli

    def boom(*args, **kwargs):
        raise AssertionError("matching must not run in --provenance-only mode")

    for name in ("generate_candidates", "classify_candidate_pair",
                 "score_candidate_pair", "build_report", "export_csv_report"):
        monkeypatch.setattr(cli, name, boom)
    transport = FakeTransport(_token(), _provenance_leads_response())

    assert cli.main(["--output", str(tmp_path / "r"), "--config", CONFIG_FILE,
                     "--provenance-only"], transport=transport, env=CLI_ENV) == 0


def test_limit_reached_flags_a_possibly_larger_org(tmp_path, capsys) -> None:
    from zoho_dedupe.crm.__main__ import main as crm_main

    page = _json(200, {"data": [_lead("1", Email="a@x.example", Created_Time="2026-12-17T10:00:00+05:30"),
                                _lead("2", Email="b@x.example", Created_Time="2026-12-17T10:00:01+05:30")],
                       "info": {"more_records": True}})

    crm_main(["--output", str(tmp_path / "r"), "--config", CONFIG_FILE,
              "--provenance-only", "--limit", "2"],
             transport=FakeTransport(_token(), page), env=CLI_ENV)

    assert json.loads(capsys.readouterr().out)["limit_reached"] is True


def test_provenance_flags_reject_group_and_refuse_overwrite_before_any_request(
    tmp_path, capsys
) -> None:
    from zoho_dedupe.crm.__main__ import main as crm_main

    transport = FakeTransport()
    with pytest.raises(SystemExit):
        crm_main(["--output", str(tmp_path / "a"), "--config", CONFIG_FILE,
                  "--provenance-only", "--group"], transport=transport, env=CLI_ENV)

    out = tmp_path / "b"
    out.mkdir()
    (out / "provenance.csv").write_text("x", encoding="utf-8")
    assert crm_main(["--output", str(out), "--config", CONFIG_FILE, "--provenance-only"],
                    transport=transport, env=CLI_ENV) == 1
    assert transport.requests == []
    assert "Refusing to overwrite" in capsys.readouterr().err
    assert (out / "provenance.csv").read_text(encoding="utf-8") == "x"


def test_provenance_requests_stay_within_the_read_only_guard(tmp_path) -> None:
    from zoho_dedupe.crm.__main__ import main as crm_main

    transport = FakeTransport(_token(), _provenance_leads_response())

    crm_main(["--output", str(tmp_path / "r"), "--config", CONFIG_FILE,
              "--provenance-only"], transport=transport, env=CLI_ENV)

    assert [r.method for r in transport.requests] == ["POST", "GET"]
    assert set(_query(transport.api_requests()[0])) <= {
        "fields", "per_page", "page", "sort_by", "sort_order", "converted"}


def test_cli_help_documents_both_flags(capsys) -> None:
    from zoho_dedupe.crm.__main__ import main as crm_main

    with pytest.raises(SystemExit):
        crm_main(["--help"])

    text = " ".join(capsys.readouterr().out.split()).lower()
    assert "--provenance-only" in text and "never used for matching" in text
