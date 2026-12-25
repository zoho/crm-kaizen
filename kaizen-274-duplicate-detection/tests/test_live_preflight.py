from __future__ import annotations

import csv
import json
import socket
import stat
import urllib.parse
from pathlib import Path

import pytest

from zoho_dedupe import live_preflight as lp
from zoho_dedupe.config import load_config
from zoho_dedupe.crm import EXPECTED_SCOPE, CrmRequestNotAllowedError, ZohoSettings
from zoho_dedupe.crm.guard import restrict_transport
from zoho_dedupe.crm.mapping import content_fingerprint
from zoho_dedupe.crm.transport import HttpRequest, HttpResponse

ROOT = Path(__file__).parents[1]
ENV = {"ZOHO_ENV": "test", "ZOHO_CLIENT_ID": "cid-test", "ZOHO_CLIENT_SECRET": "secret-test-1",
       "ZOHO_REFRESH_TOKEN": "refresh-test-1", "ZOHO_DC": "com"}
PRIVATE = lambda host: ["10.0.0.5"]  # noqa: E731
SECRET_VALUES = ("secret-test-1", "refresh-test-1", "access-test-1")
MASTERLESS_PAIR = "pair-synth-p22"
LEFT, RIGHT = "9100000000000000005", "9100000000000000350"


def _json(payload: object) -> HttpResponse:
    return HttpResponse(200, {}, json.dumps(payload).encode())


def _token() -> HttpResponse:
    return _json({"access_token": "access-test-1", "expires_in": 3600,
                  "api_domain": "https://www.zohoapis.com", "scope": EXPECTED_SCOPE})


def _id(rank: int) -> str:
    return str(9100000000000000000 + rank)


def _lead(rank: int) -> dict:
    values = {f: None for f in lp.MATCHING_FIELDS}
    values.update(First_Name=f"First{rank}", Last_Name=f"Last{rank}", Email=f"person{rank}@example.test")
    if _id(rank) == LEFT:
        values.update(First_Name="Alex", Last_Name="Example", Phone="+1 555 0100", Mobile="+1 555 0101",
                      Company="Example Works", Website=None)
    if _id(rank) == RIGHT:
        values.update(First_Name="Alex", Last_Name="Example", Phone="+1-555-0100", Mobile=None,
                      Company="EXAMPLE WORKS", Website="http://example.test")
    return {"id": _id(rank), "Created_Time": "2026-01-01T00:00:00+05:30", **values}


class FakeCrm:
    """Serves 400 synthetic Leads at 200 per page and records every request."""

    def __init__(self) -> None:
        self.requests: list[HttpRequest] = []

    def __call__(self, request: HttpRequest) -> HttpResponse:
        self.requests.append(request)
        if "/oauth/" in request.url:
            return _token()
        page = int(urllib.parse.parse_qs(urllib.parse.urlsplit(request.url).query)["page"][0])
        start = (page - 1) * 200 + 1
        data = [_lead(r) for r in range(start, min(start + 200, 401))]
        return _json({"data": data, "info": {"more_records": page < 2}})


def _write_labels(path: Path, rows: list[dict]) -> Path:
    cols = ["pair_id", "left_record_id", "right_record_id", "engine_classification", "engine_score",
            "human_decision", "label_source", "reviewer_comments", "owner_override"]
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=cols)
        writer.writeheader()
        for row in rows:
            writer.writerow({c: row.get(c, "x") for c in cols})
    return path


def _row(pair_id=MASTERLESS_PAIR, left=LEFT, right=RIGHT, decision="DUPLICATE", override="false") -> dict:
    return {"pair_id": pair_id, "left_record_id": left, "right_record_id": right,
            "human_decision": decision, "owner_override": override}


@pytest.fixture
def inputs(tmp_path):
    labels = _write_labels(tmp_path / "labels.csv", [
        _row(), _row("p-not", decision="NOT_DUPLICATE"), _row("p-over", override="true"),
        _row("p-same", right=LEFT), _row("p-bad", right="abc")])
    provenance = tmp_path / "provenance.csv"
    with provenance.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(["record_id", "Created_Time", "content_sha256"])
        for rank in range(1, 401):
            record = _lead(rank)
            digest = content_fingerprint(record, lp.FINGERPRINT_FIELDS)
            writer.writerow([record["id"], record["Created_Time"], digest])
    return labels, provenance, tmp_path / "out"


def run(inputs, *extra, crm=None, resolver=PRIVATE, env=ENV):
    labels, provenance, out = inputs
    argv = ["--pair-id", MASTERLESS_PAIR, "--labels", str(labels), "--provenance", str(provenance),
            "--output", str(out), "--data-center", "com", *extra]
    return lp.main(argv, transport=crm, resolver=resolver, env=env)


# ---- comparison ---------------------------------------------------------

def test_compare_identifies_every_status() -> None:
    left = {"A": "x", "B": "only-left", "C": None, "D": None, "E": "Example Works", "F": "+1 555 0100",
            "G": "one  two", "H": "alpha"}
    right = {"A": "x", "B": None, "C": "only-right", "D": None, "E": "EXAMPLE WORKS", "F": "+1-555-0100",
             "G": "one two", "H": "beta"}

    statuses = {r["field"]: r["status"] for r in lp.compare(left, right, list("ABCDEFGH"))}

    assert statuses == {"A": "SAME", "B": "LEFT_ONLY", "C": "RIGHT_ONLY", "D": "BOTH_EMPTY",
                        "E": "FORMAT_ONLY", "F": "FORMAT_ONLY", "G": "SAME", "H": "DIFFERENT"}


def test_format_only_is_not_treated_as_identical_text() -> None:
    result = lp.compare({"Email": "a@example.test"}, {"Email": "A@EXAMPLE.TEST"}, ["Email"])

    assert result[0]["status"] == "FORMAT_ONLY"


# ---- Phase 14 fingerprint integrity -------------------------------------

def test_fingerprint_fields_are_the_phase14_configuration() -> None:
    config = load_config(ROOT / "config.example.json")

    assert lp.FINGERPRINT_FIELDS == tuple(config.source_fields())
    assert {"Street", "Zip_Code"} <= set(lp.FINGERPRINT_FIELDS)


def test_fingerprint_status_reports_match_mismatch_and_unverified_fields() -> None:
    record = {f: None for f in lp.FINGERPRINT_FIELDS} | {"First_Name": "Alex", "Email": "alex@example.test"}
    saved = content_fingerprint(record, lp.FINGERPRINT_FIELDS)

    assert lp.fingerprint_status(record, saved, lp.FINGERPRINT_FIELDS) == "MATCH"
    assert lp.fingerprint_status(record, saved, [f for f in lp.FINGERPRINT_FIELDS if f != "Street"]) \
        == "MATCH_UNRETRIEVED_FIELDS_ASSUMED_EMPTY"
    assert lp.fingerprint_status({**record, "City": "Elsewhere"}, saved, lp.FINGERPRINT_FIELDS) == "MISMATCH"


def test_ten_field_list_cannot_reproduce_a_twelve_field_hash() -> None:
    record = {f: None for f in lp.FINGERPRINT_FIELDS} | {"First_Name": "Alex", "Street": "1 Example Rd"}
    saved = content_fingerprint(record, lp.FINGERPRINT_FIELDS)
    ten = [f for f in lp.FINGERPRINT_FIELDS if f not in ("Street", "Zip_Code")]

    assert content_fingerprint(record, ten) != saved


# ---- pair selection and fetch planning ----------------------------------

def test_only_an_eligible_duplicate_pair_can_be_selected(inputs) -> None:
    labels = inputs[0]

    assert lp.select_pair(labels, MASTERLESS_PAIR)["left_record_id"] == LEFT
    for pair_id in ("p-not", "p-over", "p-same", "p-bad", "p-missing"):
        with pytest.raises(lp.PreflightError):
            lp.select_pair(labels, pair_id)


def test_fetch_limit_is_whole_pages_and_refuses_unknown_ids(inputs) -> None:
    limit, ranks = lp.fetch_limit(inputs[1], (LEFT, RIGHT))

    assert (limit, ranks) == (400, {LEFT: 5, RIGHT: 350})
    with pytest.raises(lp.PreflightError):
        lp.fetch_limit(inputs[1], (LEFT, "9199999999999999999"))


def test_network_preflight_requires_private_addresses() -> None:
    assert lp.check_private_network("com", PRIVATE)
    with pytest.raises(lp.PreflightError):
        lp.check_private_network("com", lambda host: ["8.8.8.8"])
    with pytest.raises(lp.PreflightError):
        lp.check_private_network("com", lambda host: [])

    def unresolvable(host):
        raise socket.gaierror("no")

    with pytest.raises(lp.PreflightError):
        lp.check_private_network("com", unresolvable)


# ---- retrieval, retention and metadata ----------------------------------

def test_only_selected_pair_is_retained_and_requests_are_read_only(inputs, capsys) -> None:
    crm = FakeCrm()

    assert run(inputs, crm=crm) == 0

    out = inputs[2]
    snapshot = json.loads((out / "snapshot.json").read_text())
    assert set(snapshot["records"]) == {LEFT, RIGHT}
    assert set(snapshot["records"][LEFT]) == set(lp.MATCHING_FIELDS)
    meta_text = (out / "retrieval_meta.json").read_text()
    meta = json.loads(meta_text)
    assert meta["requests_sent"] == {"POST token": 1, "GET v8/Leads": 2}
    assert meta["merge_request_built"] is False and meta["module"] == "Leads"
    assert meta["status"]["Company"] == "FORMAT_ONLY" and meta["status"]["Mobile"] == "LEFT_ONLY"
    assert meta["status"]["Website"] == "RIGHT_ONLY" and meta["status"]["First_Name"] == "SAME"
    assert set(meta["content_fingerprint_vs_phase14"].values()) == {"MATCH"}
    # the metadata file holds no record values, and unrelated records never reach disk
    for value in ("Example Works", "example.test", "First1", "First350", "First7"):
        assert value not in meta_text
    assert "First7" not in (out / "snapshot.json").read_text() and "First7" not in capsys.readouterr().out


def test_outputs_are_private_and_never_overwritten(inputs) -> None:
    assert run(inputs, crm=FakeCrm()) == 0
    out = inputs[2]

    assert stat.S_IMODE(out.stat().st_mode) == 0o700
    for name in ("snapshot.json", "retrieval_meta.json"):
        assert stat.S_IMODE((out / name).stat().st_mode) == 0o600
    again = FakeCrm()
    assert run(inputs, crm=again) == 1 and again.requests == []


def test_secrets_never_reach_outputs_or_terminal(inputs, capsys) -> None:
    run(inputs, crm=FakeCrm())
    seen = capsys.readouterr()
    text = seen.out + seen.err + "".join(p.read_text() for p in inputs[2].iterdir())

    assert not any(secret in text for secret in SECRET_VALUES)


def test_missing_record_stops_without_further_fetch_or_output(inputs) -> None:
    class Short(FakeCrm):
        def __call__(self, request):
            response = super().__call__(request)
            if "/oauth/" in request.url:
                return response
            payload = json.loads(response.body)
            payload["data"] = [d for d in payload["data"] if d["id"] != RIGHT]
            return _json(payload)

    crm = Short()

    assert run(inputs, crm=crm) == 1
    assert not inputs[2].exists()
    assert len([r for r in crm.requests if "/oauth/" not in r.url]) == 2


def test_stops_before_any_request_when_network_or_datacentre_is_wrong(inputs) -> None:
    public = FakeCrm()
    assert run(inputs, crm=public, resolver=lambda h: ["8.8.8.8"]) == 1 and public.requests == []
    mismatch = FakeCrm()
    assert run(inputs, crm=mismatch, env={**ENV, "ZOHO_DC": "eu"}) == 1 and mismatch.requests == []


def test_credentials_are_not_loaded_in_preflight_only_mode(inputs) -> None:
    crm = FakeCrm()

    assert run(inputs, "--preflight-only", crm=crm, env={}) == 0
    assert crm.requests == [] and not inputs[2].exists()


def test_verify_existing_is_offline(inputs, monkeypatch) -> None:
    assert run(inputs, crm=FakeCrm()) == 0

    def no_network(*args, **kwargs):
        raise AssertionError("network used")

    monkeypatch.setattr(socket, "getaddrinfo", no_network)
    monkeypatch.setattr(socket, "socket", no_network)
    labels, provenance, out = inputs

    assert lp.main(["--pair-id", MASTERLESS_PAIR, "--verify-existing", "--output", str(out),
                    "--provenance", str(provenance)], transport=no_network, env={}) == 0


# ---- no merge or write capability ---------------------------------------

def test_guard_still_blocks_merge_and_every_write_method() -> None:
    settings = ZohoSettings("cid-test", "secret-test-1", "refresh-test-1")
    guarded = restrict_transport(lambda request: HttpResponse(200, {}, b"{}"), settings)
    base = settings.api_base_url
    blocked = [
        ("POST", f"{base}/Leads/{LEFT}/actions/merge", b"{}"),
        ("GET", f"{base}/Leads/{LEFT}/actions/merge", None),
        ("GET", f"{base}/Leads/{LEFT}", None),
        ("PUT", f"{base}/Leads", None), ("PATCH", f"{base}/Leads", None), ("DELETE", f"{base}/Leads", None),
    ]
    for method, url, body in blocked:
        with pytest.raises(CrmRequestNotAllowedError):
            guarded(HttpRequest(method, url, {}, body))


def test_live_preflight_source_has_no_merge_or_write_path() -> None:
    source = (ROOT / "src" / "zoho_dedupe" / "live_preflight.py").read_text()

    for forbidden in ("actions/merge", "import urllib.request", "from .merge", "zoho_dedupe.merge",
                      '"PUT"', '"PATCH"', '"DELETE"', "prepare_merge", "merge_request("):
        assert forbidden not in source
    assert source.count("fetch_leads(") == 1
