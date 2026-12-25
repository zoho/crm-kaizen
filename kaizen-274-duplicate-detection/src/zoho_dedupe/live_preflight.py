"""Read-only live retrieval and comparison of one selected Lead pair (Phase 22).

INTERNAL USE ONLY: this tool refuses to run unless the CRM hosts resolve to private addresses, so it
works only inside a private network. ``--data-center`` has no default.

Uses only the existing guarded CRM client, which can send ``GET /Leads`` list
requests and the OAuth token refresh and nothing else. The two selected Leads
are located by ID in the first pages of the id-sorted list and everything else
is discarded in memory. No merge request is built or sent here.
"""

from __future__ import annotations

import argparse
import csv
import ipaddress
import json
import math
import os
import socket
import sys
from collections import Counter
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from .crm.client import MAX_PAGE_SIZE, MAX_TOTAL_RECORDS, ZohoLeadsClient
from .crm.errors import CrmError
from .crm.mapping import content_fingerprint
from .crm.settings import ZohoSettings, data_center_hosts
from .crm.transport import HttpRequest, HttpResponse, urllib_transport

LABELS_PATH = Path("output/phase20_consolidated_labels/consolidated_labels.csv")
PROVENANCE_PATH = Path("output/phase14_provenance/provenance.csv")
DEFAULT_OUTPUT = Path("output/phase22_live_preflight")
# API names in the order of config.example.json, the configuration the Phase 14
# content fingerprints were computed with. Street and Zip_Code are part of it.
FINGERPRINT_FIELDS = (
    "First_Name", "Last_Name", "Email", "Phone", "Mobile", "Company",
    "Website", "Street", "City", "State", "Zip_Code", "Country",
)
MATCHING_FIELDS = FINGERPRINT_FIELDS
EXTRA_FIELDS = ("Created_Time",)
_RECORD_ID = "[0-9]{1,50}"


class PreflightError(RuntimeError):
    pass


Resolver = Callable[[str], Sequence[str]]


def _resolve(host: str) -> Sequence[str]:
    return sorted({info[4][0] for info in socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)})


def check_private_network(
    data_center: str, resolver: Resolver = _resolve, env: Mapping[str, str] | None = None
) -> dict[str, list[str]]:
    """Require every address of the accounts and API hosts to be private.

    Run before credentials are loaded: a public answer means the VPN is down
    and a token request could leave the private environment.
    """
    api_host, accounts_host = data_center_hosts(data_center, env)
    results: dict[str, list[str]] = {}
    for host in (accounts_host, api_host):
        if host is None:
            raise PreflightError("API host for this data centre is not approved")
        try:
            addresses = list(resolver(host))
        except OSError as exc:
            raise PreflightError(f"{host} does not resolve ({type(exc).__name__}); is the VPN connected?") from exc
        if not addresses or not all(ipaddress.ip_address(a).is_private for a in addresses):
            raise PreflightError(f"{host} does not resolve to private addresses only; connect the VPN. Nothing was sent.")
        results[host] = addresses
    return results


def select_pair(labels_path: Path, pair_id: str) -> dict[str, str]:
    """Return the labelled row for ``pair_id`` if it is an eligible DUPLICATE."""
    with labels_path.open(newline="", encoding="utf-8") as handle:
        rows = [r for r in csv.DictReader(handle) if r["pair_id"] == pair_id]
    if len(rows) != 1:
        raise PreflightError(f"pair {pair_id!r} not found exactly once in the labels")
    row = rows[0]
    if row["human_decision"] != "DUPLICATE" or row["owner_override"].strip().lower() != "false":
        raise PreflightError("pair is not an eligible DUPLICATE label without owner override")
    left, right = row["left_record_id"], row["right_record_id"]
    if left == right or not all(i.isdigit() and len(i) <= 50 for i in (left, right)):
        raise PreflightError("pair record IDs are malformed or identical")
    return row


def fetch_limit(provenance_path: Path, ids: Sequence[str]) -> tuple[int, dict[str, int]]:
    """Smallest record limit (a whole number of pages) that should cover ``ids``.

    Ranks come from the locally saved id-sorted ID list, so no unrelated CRM
    data is needed to decide how far to read.
    """
    with provenance_path.open(newline="", encoding="utf-8") as handle:
        known = sorted((r["record_id"] for r in csv.DictReader(handle)), key=int)
    ranks = {}
    for record_id in ids:
        if record_id not in known:
            raise PreflightError("a selected record is not in the saved ID list; refusing a broad fetch")
        ranks[record_id] = known.index(record_id) + 1
    limit = math.ceil(max(ranks.values()) / MAX_PAGE_SIZE) * MAX_PAGE_SIZE
    return min(limit, MAX_TOTAL_RECORDS), ranks


def _norm(value: Any) -> str:
    return "" if value is None else " ".join(str(value).split())


def _loose(value: str) -> str:
    return "".join(ch for ch in value.casefold() if ch.isalnum())


def compare(left: Mapping[str, Any], right: Mapping[str, Any], fields: Sequence[str]) -> list[dict[str, str]]:
    """Field-by-field status; a difference never implies a field should be replaced.

    SAME is equal apart from whitespace. FORMAT_ONLY is equal once letter case
    and punctuation are ignored (e.g. phone separators); it still needs a
    human choice. Anything else that both sides hold is DIFFERENT.
    """
    out = []
    for name in fields:
        a, b = _norm(left.get(name)), _norm(right.get(name))
        if not a and not b:
            status = "BOTH_EMPTY"
        elif a == b:
            status = "SAME"
        elif not b:
            status = "LEFT_ONLY"
        elif not a:
            status = "RIGHT_ONLY"
        elif _loose(a) == _loose(b):
            status = "FORMAT_ONLY"
        else:
            status = "DIFFERENT"
        out.append({"field": name, "status": status})
    return out


def fingerprint_status(values: Mapping[str, Any], saved_hash: str, retrieved: Sequence[str]) -> str:
    """Compare a live record with its Phase 14 content fingerprint.

    The Phase 14 hash covers every FINGERPRINT_FIELDS entry. Fields that were
    not retrieved are hashed as empty, so a match is only a full verification
    when nothing was left out.
    """
    if content_fingerprint(values, FINGERPRINT_FIELDS) != saved_hash:
        return "MISMATCH"
    if all(f in retrieved for f in FINGERPRINT_FIELDS):
        return "MATCH"
    return "MATCH_UNRETRIEVED_FIELDS_ASSUMED_EMPTY"


def _private_write(path: Path, text: str) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(text)


def retrieve(settings: ZohoSettings, ids: Sequence[str], limit: int, transport=None) -> tuple[dict[str, dict], Counter, str | None]:
    """Fetch the id-sorted Leads list up to ``limit`` and keep only ``ids``."""
    sent: Counter = Counter()
    base = transport or urllib_transport()

    def counting(request: HttpRequest) -> HttpResponse:
        path = request.url.split("?", 1)[0].split("/crm/", 1)[-1]
        sent[f"{request.method.upper()} {'token' if 'oauth' in request.url else path}"] += 1
        return base(request)

    client = ZohoLeadsClient(settings, counting)
    wanted = set(ids)
    kept: dict[str, dict] = {}
    records = client.fetch_leads((*MATCHING_FIELDS, *EXTRA_FIELDS), limit)
    for record in records:
        if record.get("id") in wanted:
            kept[record["id"]] = {k: v for k, v in record.items() if k != "id"}
    return kept, sent, client.granted_scope


def main(argv: Sequence[str] | None = None, *, transport=None, resolver: Resolver = _resolve,
         env: Mapping[str, str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="INTERNAL (private network only): read-only live comparison of one selected Lead pair.")
    parser.add_argument("--pair-id", required=True)
    parser.add_argument("--labels", type=Path, default=LABELS_PATH)
    parser.add_argument("--provenance", type=Path, default=PROVENANCE_PATH)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--data-center", help="required except with --verify-existing; there is no default")
    parser.add_argument("--preflight-only", action="store_true", help="Only check VPN and private DNS and print the fetch plan.")
    parser.add_argument("--verify-existing", action="store_true",
                        help="Offline: re-check the saved snapshot against the Phase 14 fingerprints. No network, no credentials.")
    args = parser.parse_args(argv)
    if args.verify_existing:
        try:
            snap = json.loads((args.output / "snapshot.json").read_text(encoding="utf-8"))["records"]
            with args.provenance.open(newline="", encoding="utf-8") as handle:
                saved = {r["record_id"]: r for r in csv.DictReader(handle)}
            print({i: fingerprint_status(v, saved[i]["content_sha256"], list(v)) for i, v in snap.items()})
            ids = list(snap)
            if len(ids) == 2:
                print("Status counts:", dict(Counter(r["status"] for r in compare(snap[ids[0]], snap[ids[1]], list(snap[ids[0]])))))
            return 0
        except (OSError, KeyError, ValueError) as exc:
            print(f"Verification stopped: {exc}", file=sys.stderr)
            return 1
    try:
        if not args.data_center:
            raise PreflightError("--data-center is required; there is no default")
        row = select_pair(args.labels, args.pair_id)
        ids = (row["left_record_id"], row["right_record_id"])
        limit, ranks = fetch_limit(args.provenance, ids)
        check_private_network(args.data_center, resolver, env)
        pages = limit // MAX_PAGE_SIZE
        print(f"Network preflight OK (private addresses only). Plan: at most {pages} GET Leads page(s), "
              f"{limit} records in memory, 1 token POST. Ranks: {sorted(ranks.values())}")
        if args.preflight_only:
            return 0
        targets = [args.output / n for n in ("snapshot.json", "retrieval_meta.json")]
        if any(t.exists() for t in targets):
            raise PreflightError("refusing to overwrite existing Phase 22 outputs")
        settings = ZohoSettings.from_env(env)
        if settings.data_center != args.data_center:
            raise PreflightError("ZOHO_DC does not match --data-center; the network preflight covered a different data centre")
        kept, sent, granted_scope = retrieve(settings, ids, limit, transport)
    except (PreflightError, CrmError, ValueError, OSError) as exc:
        print(f"Preflight stopped: {exc}", file=sys.stderr)
        return 1
    missing = [i for i in ids if i not in kept]
    if missing:
        print(f"Preflight stopped: {len(missing)} selected record(s) not found in the first {limit} Leads; "
              "no further fetch was made.", file=sys.stderr)
        return 1

    left, right = kept[ids[0]], kept[ids[1]]
    fields = (*MATCHING_FIELDS, *EXTRA_FIELDS)
    rows = compare(left, right, fields)
    with args.provenance.open(newline="", encoding="utf-8") as handle:
        saved = {r["record_id"]: r for r in csv.DictReader(handle)}
    created_ok = {i: kept[i].get("Created_Time") == saved[i]["Created_Time"] for i in ids}
    fingerprints = {i: fingerprint_status(kept[i], saved[i]["content_sha256"], list(MATCHING_FIELDS)) for i in ids}

    width = max(len(r["field"]) for r in rows)
    print(f"\nPair {args.pair_id}   module: Leads (both returned by GET /Leads)   scope granted: {granted_scope}")
    print(f"{'field':<{width}}  {'status':<10}  LEFT {ids[0]}  |  RIGHT {ids[1]}")
    for item in rows:
        print(f"{item['field']:<{width}}  {item['status']:<10}  {left.get(item['field'])!s}  |  {right.get(item['field'])!s}")
    print("\nStatus counts:", dict(Counter(r["status"] for r in rows)))
    print("Created_Time matches Phase 14 provenance:", created_ok)
    print("Content fingerprint vs Phase 14:", fingerprints)

    snapshot = {"records": {i: {f: kept[i].get(f) for f in MATCHING_FIELDS} for i in ids}}
    meta = {
        "phase": 22, "pair_id": args.pair_id, "record_ids": list(ids), "module": "Leads",
        "requests_sent": dict(sent), "records_in_memory_limit": limit,
        "status": {r["field"]: r["status"] for r in rows},
        "created_time_matches_phase14": created_ok, "content_fingerprint_vs_phase14": fingerprints,
        "merge_request_built": False,
    }
    _private_write(args.output / "snapshot.json", json.dumps(snapshot, indent=2) + "\n")
    _private_write(args.output / "retrieval_meta.json", json.dumps(meta, indent=2) + "\n")
    print("Requests actually sent:", dict(sent))
    print(f"Saved (0600): {args.output}/snapshot.json (the two selected Leads only), retrieval_meta.json (no values)")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
