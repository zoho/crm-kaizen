"""Support code for the golden Leads characterisation tests (Phase A).

``describe_run`` condenses a full engine run (candidates, scores, classifications, groups, JSON/CSV reports) into plain
data. The expected values in ``fixtures/golden_leads.json`` were captured from the implementation *before* the schema-v2
work, so they pin the reference behaviour. Never regenerate that file to make a failing test pass. Its two Leads
scenarios (``fixture_20_rows`` and ``accuracy_corpus_80_records``) have been revised deliberately: once for the
country-aware geography and CamelCase company normalisation, and once when their fixture domains and phone numbers
were replaced with reserved or placeholder values (hashes only); see the ``revisions`` entry in the file.
"""

from __future__ import annotations

import csv
import hashlib
import json
import tempfile
from collections import Counter
from dataclasses import replace
from pathlib import Path

from zoho_dedupe.candidate_matching import generate_candidates
from zoho_dedupe.classification import classify_candidate_pair
from zoho_dedupe.config import DedupeConfig, config_from_dict, load_config
from zoho_dedupe.grouping import group_classified_pairs
from zoho_dedupe.inputs import Dataset, Record, load_csv
from zoho_dedupe.reporting import CSV_REPORT_FILENAMES, build_report, export_csv_report, report_to_json
from zoho_dedupe.scoring import score_candidate_pair

ROOT = Path(__file__).parents[1]
FIXTURES = ROOT / "tests" / "fixtures"
GOLDEN_PATH = FIXTURES / "golden_leads.json"


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _selection(value):
    if isinstance(value, dict):
        return {key: _selection(child) for key, child in value.items()}
    return list(value)


def config_snapshot(config: DedupeConfig) -> dict:
    """Every pre-v2 configuration attribute, as plain data (insertion order is part of the snapshot)."""
    region = config.phone_region
    fuzzy = config.fuzzy_matching
    limits = config.resource_limits
    return {
        "dataset_label": config.dataset_label,
        "module_name": config.module_name,
        "record_id_field": config.record_id_field,
        "csv_row_id_prefix": config.csv_row_id_prefix,
        "field_roles": {role: _selection(selection) for role, selection in config.field_roles.items()},
        "source_fields": list(config.source_fields()),
        "role_weights": dict(config.role_weights),
        "phone_region": {"mode": region.mode, "region": region.region, "field_role": region.field_role,
                         "country_to_region": dict(region.country_to_region)},
        "fuzzy_matching": {"enabled": fuzzy.enabled, "threshold": fuzzy.threshold, "role_paths": list(fuzzy.role_paths)},
        "resource_limits": {
            "max_input_records": limits.max_input_records, "max_fuzzy_comparisons": limits.max_fuzzy_comparisons,
            "max_bucket_size": limits.max_bucket_size, "max_candidate_pairs": limits.max_candidate_pairs,
            "max_fuzzy_name_length": limits.max_fuzzy_name_length,
        },
    }


# Valid schema-v1 configurations beyond the two shipped ones; each must keep compiling to the same snapshot.
V1_VARIANTS: dict[str, dict] = {
    "name_only_custom_fields": {
        "schema_version": 1,
        "dataset": {"label": "custom_contacts", "module_name": "Contacts", "record_id_field": None},
        "field_roles": {"name": {"given": ["Given__c"], "family": ["Family__c"]}},
        "role_weights": {"name": 100},
        "phone_region": {"mode": "none"},
        "fuzzy_matching": {"enabled": True, "threshold": 0.9, "role_paths": ["name.full"]},
    },
    "fixed_region_with_record_id_and_prefix": {
        "schema_version": 1,
        "dataset": {"label": "fixed_region", "module_name": "Leads", "record_id_field": "Lead_ID", "csv_row_id_prefix": "x"},
        "field_roles": {"email": ["Email", "Email2"], "phone": ["Phone", "Mobile", "Home"], "company": ["Company"]},
        "role_weights": {"email": 50, "phone": 40, "company": 10},
        "phone_region": {"mode": "fixed", "region": "us"},
    },
    "fuzzy_on_given_component_and_extra_roles": {
        "schema_version": 1,
        "dataset": {"label": "fuzzy_component"},
        "field_roles": {
            "name": {"given": ["First"], "family": ["Last"]}, "email": ["Mail"], "website": ["Web"],
            "address": {"city": ["City"], "country": ["Country"]},
        },
        "role_weights": {"name": 40, "email": 30, "website": 10, "address": 20},
        "phone_region": {"mode": "none"},
        "fuzzy_matching": {"enabled": True, "threshold": 0.85, "role_paths": ["name.full", "name.given"]},
    },
    "country_field_region_fuzzy_off": {
        "schema_version": 1,
        "dataset": {"label": "country_region", "module_name": None},
        "field_roles": {
            "name": {"given": ["F"], "family": ["L"]}, "phone": ["P"],
            "address": {"country": ["Ctry"], "city": ["Town"]},
        },
        "role_weights": {"name": 50, "phone": 30, "address": 20},
        "phone_region": {"mode": "country_field", "field_role": "address.country",
                         "country_to_region": {"US": "US", "United States": "US", "India": "IN"}},
        "fuzzy_matching": {"enabled": False, "threshold": 0.9, "role_paths": []},
    },
}


_GIVEN = ["Ana", "ANA", "Anna", "Jon", "Jonathan", "Zoë", "Zoe", "Li", "Wei", ""]
_FAMILY = ["Lopez", "López", "LOPEZ", "Smith", "Smyth", "Chen", ""]
_COMPANY = ["Acme Inc", "ACME", "Acme Incorporated", "Globex Ltd", "", "Initech Pvt. Ltd."]
_COUNTRY = ["United States", "India", "USA", "", "Nowhereland"]


def golden_leads(config: DedupeConfig, count: int) -> Dataset:
    """Deterministic, RNG-free synthetic leads with plenty of exact, fuzzy and conflicting evidence."""
    records = []
    for i in range(count):
        values = {field: "" for field in config.source_fields()}
        values.update(
            First_Name=_GIVEN[(i * 7 + i // 5) % len(_GIVEN)],
            Last_Name=_FAMILY[(i * 3 + i // 4) % len(_FAMILY)],
            Email="" if i % 9 == 0 else f"{['a', 'B', 'c', 'D'][i % 4]}{(i * 5) % 23}@{['Example', 'example'][i % 2]}.test",
            Phone=["", f"+1 415 555 01{(i * 11) % 37:02d}", f"(415) 555-01{(i * 11) % 37:02d}", f"080 4567 89{(i * 13) % 41:02d}"][i % 4],
            Mobile="" if i % 3 else f"+1 415 555 01{(i * 17) % 37:02d}",
            Company=_COMPANY[i % len(_COMPANY)],
            Website=["", "https://www.acme.test/", "acme.test", "http://globex.test"][i % 4],
            City=["Springfield", "springfield", "Shelbyville", ""][i % 4],
            Country=_COUNTRY[(i + i // 3) % len(_COUNTRY)],
        )
        records.append(Record(f"g{i:04d}", values))
        # Deterministic duplicate structure, so EXACT / PROBABLE pairs and multi-record groups occur.
        if i % 12 == 1:  # copy of the previous record with formatting changes (name + email + phone)
            previous = records[-2].values
            values = dict(previous)
            values["First_Name"], values["Email"] = previous["First_Name"].upper(), previous["Email"].upper()
            values["Phone"] = previous["Phone"].replace(" ", "-") if previous["Phone"] else previous["Phone"]
            records[-1] = Record(f"g{i:04d}", values)
        elif i % 12 == 7:  # name + phone only (no e-mail): probable-style evidence
            previous = records[-2].values
            values = dict(previous)
            values["Email"], values["Company"] = "", "Different Co"
            records[-1] = Record(f"g{i:04d}", values)
        elif i % 18 == 13:  # third member of a cluster, with a conflicting e-mail
            previous = records[-3].values
            values = dict(previous)
            values["Email"] = "conflict" + previous["Email"]
            records[-1] = Record(f"g{i:04d}", values)
    return Dataset(tuple(records), "golden")


def accuracy_dataset(config_path: Path) -> tuple[Dataset, DedupeConfig]:
    from zoho_dedupe.evaluation import evaluation_config, load_evaluation_dataset, load_labels

    config = evaluation_config(config_path)
    labels = load_labels(FIXTURES / "accuracy_eval_labels.json")
    return load_evaluation_dataset(FIXTURES / "accuracy_eval_leads.csv", labels, config), config


def describe_run(dataset: Dataset, config: DedupeConfig, thresholds=None) -> dict:
    """Run every engine stage and condense the outcome (``thresholds=None`` uses the classifier's default)."""
    dataset = replace(dataset, source="golden")
    candidates = generate_candidates(dataset, config)
    scores = tuple(score_candidate_pair(c, config) for c in candidates)
    if thresholds is None:
        results = tuple(classify_candidate_pair(c, s) for c, s in zip(candidates, scores, strict=True))
    else:
        results = tuple(classify_candidate_pair(c, s, thresholds) for c, s in zip(candidates, scores, strict=True))
    grouping = group_classified_pairs([r.record_id for r in dataset.records], results)
    pair_report = build_report(dataset, results)
    grouped_report = build_report(dataset, results, grouping=grouping)
    with tempfile.TemporaryDirectory() as directory:
        paths = export_csv_report(pair_report, directory)
        csv_hashes = {path.name: hashlib.sha256(path.read_bytes()).hexdigest() for path in paths}
    return {
        "records": len(dataset.records),
        "candidate_pairs": len(candidates),
        "classification_counts": dict(sorted(Counter(r.classification.value for r in results).items())),
        "pairs": [
            [r.left_record_id, r.right_record_id, r.classification.value, r.score, r.evidence_coverage,
             list(r.exact_identity_roles), list(r.positive_identity_roles), r.human_review_required,
             sorted(c.role_path for c in r.unresolved_personal_conflicts)]
            for r in results
        ],
        "groups": [[list(g.record_ids), g.human_review_required] for g in grouping.groups],
        "review_links": [[l.left_record_id, l.right_record_id, l.unverified] for l in grouping.review_links],
        "unassigned_count": len(grouping.unassigned_record_ids),
        "unassigned_sha256": sha256_text(",".join(grouping.unassigned_record_ids)),
        "pair_report_sha256": sha256_text(report_to_json(pair_report)),
        "grouped_report_sha256": sha256_text(report_to_json(grouped_report)),
        "csv_sha256": csv_hashes,
    }


def scenarios(example: DedupeConfig, thresholds_for=None):
    """(name, dataset, config) triples covering the fixture, the accuracy corpus and dense synthetic data."""
    yield "fixture_20_rows", load_csv(FIXTURES / "leads_synthetic.csv", example), example
    accuracy, accuracy_config = accuracy_dataset(ROOT / "config.example.json")
    yield "accuracy_corpus_80_records", accuracy, accuracy_config
    for size in (60, 140):
        yield f"dense_synthetic_{size}", golden_leads(example, size), example


def capture_golden() -> dict:
    example = load_config(ROOT / "config.example.json")
    golden = {
        "note": "Captured from the pre-schema-v2 implementation. Do not regenerate to make a test pass.",
        "configs": {
            "shipped_example": config_snapshot(example),
            "shipped_leads_1000": config_snapshot(load_config(ROOT / "config.leads_1000.json")),
            **{name: config_snapshot(config_from_dict(raw)) for name, raw in V1_VARIANTS.items()},
        },
        "runs": {name: describe_run(dataset, config) for name, dataset, config in scenarios(example)},
    }
    return golden


if __name__ == "__main__":  # capture helper: PYTHONPATH=src:tests python tests/golden_leads_support.py <output.json>
    import sys

    target = Path(sys.argv[1])
    with target.open("x", encoding="utf-8") as handle:
        json.dump(capture_golden(), handle, indent=1, sort_keys=False, ensure_ascii=False)
        handle.write("\n")
    print("written", target)
