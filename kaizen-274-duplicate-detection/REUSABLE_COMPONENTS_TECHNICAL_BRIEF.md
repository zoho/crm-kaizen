# Zoho CRM Duplicate Detection: Technical Brief on Architecture and Reusable Components

**Purpose.** Source material for an engineering article. It explains what the project does today, what each
component is responsible for, how the components fit together, what can be reused elsewhere, and what is
Leads-specific or only planned.

**How this was produced.** Every statement was checked against the current source tree (`src/zoho_dedupe/`), the
configuration files, the tests and the README. Line numbers are approximate (`≈`) and will drift as the code
changes. All data in this document is synthetic (invented names, `*.test` domains, `555` phone numbers). Program
output shown below was produced by running the real code on synthetic records in memory during the preparation of
this brief. The full test suite was also run once for this brief: **761 passed** (about 26 s). Nothing was
connected to a CRM.

**Status vocabulary used throughout**

| Word | Meaning |
|---|---|
| Implemented | Code exists on the main source tree and is covered by tests that currently pass |
| Validated only | A configuration is accepted by the parser but the engine cannot execute it yet |
| Planned | Discussed or approved as future work; no code exists |

**Phase labels.** The code comments and README refer to development phases. The ones that matter here:

| Label | What it introduced |
|---|---|
| Phase 28 | Hash-index candidate generation for exact matches (replaced an all-pairs scan) |
| Phase 31 | Fail-closed resource limits and a workload preflight |
| "Phase A" (of the reusability work) | Golden Leads baseline, configuration schema v2, a v1-to-v2 compiler, CSV column mapping, configurable thresholds |
| "Phase B" | The *planned* role-type engine, which is **not implemented** |

---

## Contents

1. [What the project does](#1-what-the-project-does)
2. [End-to-end architecture](#2-end-to-end-architecture)
3. [Component reference table](#3-component-reference-table)
4. [Component sections A to J](#4-component-sections)
5. [Reusable-architecture work (Phase A)](#5-reusable-architecture-work-phase-a)
6. [Known limitations](#6-known-limitations)
7. [Article-support material](#7-article-support-material)
8. [Verification notes](#8-verification-notes)

---

## 1. What the project does

The project is a **read-only, deterministic duplicate-detection engine** for Zoho CRM data, written in Python
(3.11 or later; package `zoho_dedupe`, `src/` layout).

In one paragraph: it takes records from a CSV file or from a read-only Zoho CRM Leads retrieval, normalises the
fields that carry identity (email, phone, name, and so on), proposes *candidate pairs* of records that share
identity evidence, scores each pair with configurable role weights, classifies each pair as `EXACT_DUPLICATE`,
`PROBABLE_DUPLICATE`, `POSSIBLE_DUPLICATE` or `INSUFFICIENT_EVIDENCE`, conservatively proposes groups, and writes
JSON and CSV reports for **human review**.

What it deliberately does **not** do:

- It does not change CRM data. There is no create, update, delete or merge call anywhere in the CRM client.
- It does not execute merges. A separate *dry-run* package can build and validate (but never send) a merge request.
- It does not use machine learning, embeddings or an LLM. Matching is plain deterministic Python.
- It does not (yet) run anything other than the Leads field vocabulary at match time (see section 5 and section 6).

Runtime dependencies (from `pyproject.toml`): `phonenumbers` and `pycountry`. The only development dependency is
`pytest`. HTTP uses the standard library (`urllib`).

---

## 2. End-to-end architecture

### 2.1 High-level diagram

```mermaid
flowchart LR
    subgraph SRC["Data sources"]
        CSV["CSV file"]
        CRM["Zoho CRM v8<br/>GET Leads (read-only)"]
    end

    subgraph ADAPT["Source adapters (source-specific code)"]
        LC["inputs.load_csv<br/>(+ csv.column_map)"]
        ZC["crm package<br/>auth, guard, client, mapping"]
    end

    CFG["Configuration<br/>config.py (v1), module_config.py (v2)<br/>roles, weights, thresholds, limits"]

    REC["Common internal representation<br/>Dataset(records=(Record(record_id, values),...), source)"]

    subgraph ENGINE["Matching engine (deterministic)"]
        PF["workload.preflight<br/>(fail closed)"]
        CG["candidate_matching<br/>exact hash index + fuzzy name"]
        SC["scoring<br/>weights + coverage"]
        CL["classification<br/>EXACT / PROBABLE / POSSIBLE"]
        GR["grouping<br/>conservative, no transitivity"]
    end

    RP["reporting + secure_output<br/>JSON + 6 CSVs, 0700/0600, formula-safe"]
    HR["Human review<br/>(decisions stay with people)"]
    MG["merge package<br/>DRY RUN ONLY, never sends"]
    X["Merge Records API execution<br/>NOT IMPLEMENTED"]

    CSV --> LC --> REC
    CRM --> ZC --> REC
    CFG -.-> LC
    CFG -.-> ZC
    CFG -.-> ENGINE
    REC --> PF --> CG --> SC --> CL --> GR --> RP --> HR
    HR -.->|"explicit approval, one pair"| MG
    MG -.->|"never executed"| X
```

The two adapters are the **only** places that know where records come from. Everything downstream consumes a
`Dataset`. This is the project's main separation: *sources* on the left, *engine* in the middle, *review and
(never-executed) merge* on the right.

### 2.2 Execution sequence

CSV path (`python -m zoho_dedupe.pipeline INPUT.csv CONFIG.json OUTPUT_DIR [--group]`, `pipeline.run_pipeline`, ≈L103):

```mermaid
sequenceDiagram
    participant U as User
    participant P as pipeline.run_pipeline
    participant C as config.load_config
    participant I as inputs.load_csv
    participant E as candidate_matching.generate_candidates
    participant W as workload.preflight
    participant S as scoring / classification
    participant G as grouping
    participant R as reporting + secure_output

    U->>P: input CSV, config, output dir
    P->>P: refuse if any report file already exists
    P->>C: parse + validate (v1 or v2), compile for engine
    P->>I: read CSV into Dataset (column_map applied)
    P->>E: generate candidates
    E->>W: preflight limits (no pairs created)
    W-->>E: ok, or ResourceLimitError (abort, exit code 3)
    E->>E: strategies propose pairs, cap on distinct pairs
    E-->>P: CandidatePair tuple (evidence only)
    P->>S: score each pair, classify with config.thresholds
    opt --group
        P->>G: group_classified_pairs
    end
    P->>R: build_report, then write report.json + 6 CSVs (private, formula-safe)
    R-->>U: files for human review
```

CRM path (`python -m zoho_dedupe.crm --output DIR [--limit N] [--group] ...`, `crm/__main__.py::main`, ≈L98):

1. Parse the CLI, refuse if report files already exist (before any network request).
2. `load_config` and `ZohoSettings.from_env` (credentials from environment variables only; `ZOHO_ENV=test` required).
3. `fetch_leads_dataset` (`crm/__init__.py`, ≈L36): token refresh, then paged `GET /crm/v8/Leads`, then
   `leads_to_dataset` builds the same `Dataset` the CSV path produces.
4. From here the flow is the same as the CSV path: candidates, score, classify, optional grouping, report.
5. If a resource limit aborts the run, no reports are written and a directory the command created is removed.

### 2.3 Data flow summary

| Step | Consumes | Produces |
|---|---|---|
| Adapter | CSV file or CRM JSON | `Dataset` of `Record(record_id: str, values: dict[str, str\|None])` |
| Preflight | `Dataset`, config, strategies | counts only (or `ResourceLimitError`) |
| Candidate generation | `Dataset`, config | `CandidatePair` tuples: per-field comparison evidence, no score |
| Scoring | `CandidatePair`, config | `CandidateScore`: score, coverage, per-role detail, conflicts |
| Classification | `CandidatePair`, `CandidateScore`, thresholds | `ClassificationResult` with reasons and a review flag |
| Grouping | record IDs, `ClassificationResult` list | `GroupingResult`: groups, review links, unassigned IDs |
| Reporting | `Dataset`, results, optional grouping | JSON document, six CSV files |

### 2.4 Boundaries: detection, human review, merge

| Stage | Who or what decides | Implemented? |
|---|---|---|
| Detect and classify | The deterministic engine | Yes |
| Confirm a duplicate | **A human reviewer**, using the review CSVs | Process described in section 4G; no UI in the repo |
| Choose which record survives | A human (the master record must be named explicitly in an approval) | The engine never selects one |
| Prepare a merge request | `zoho_dedupe.merge` (dry run) | Yes, **dry run only** |
| Send the merge request / call the Merge Records API | Nobody: no code path exists | **No. Not implemented.** |

The merge package has no HTTP client, no credentials and no transport; its report always states
`"executed": false` and `"network_calls": 0` (`merge/dry_run.py`, `run_dry_run`), and a test asserts the package
contains no network or credential code (`tests/test_merge.py::test_merge_package_has_no_network_or_credential_code`).
The OAuth scope needed for a future live merge is **unresolved** in the project's own notes (the machine-readable
specification and the human documentation disagree); the dry-run report lists the candidate scopes and explicitly
says they are "not requested, not granted, not checked".

---

## 3. Component reference table

Status categories: **Reusable as implemented**, **Reusable with configuration**, **Partially reusable / requires
modification**, **Leads-specific**, **Planned, not implemented**. A component is not rated reusable merely because
a configuration example exists. Where a component is only as reusable as the engine behind it, the table says so.

| Component | Main responsibility | Input | Output | Reusability status | Relevant files |
|---|---|---|---|---|---|
| `Record` / `Dataset` | Source-independent record representation | n/a | `Record(record_id, values)`, `Dataset(records, source)` | Reusable as implemented | `inputs.py` |
| CSV loader | Read and validate CSV into a `Dataset` | CSV path, `DedupeConfig` | `Dataset` | Reusable with configuration (field names, record-ID column, `column_map`); useful for any module whose config the engine can run (today: Leads vocabulary) | `inputs.py` |
| Configuration v1 | Original Leads-shaped config parsing and validation | JSON object | `DedupeConfig` | Leads-specific (role names frozen to six standard names) | `config.py` |
| Configuration v2 and compiler | Module-level schema, strict validation, compile to engine config | JSON object | `ModuleConfig`, then `DedupeConfig` | Partially reusable / requires modification: validation is module-independent; execution is limited to the six Leads role ids | `module_config.py`, `config.py` |
| Resource-limit configuration | Configurable fail-closed limits | optional `resource_limits` section | `ResourceLimits` | Reusable with configuration | `config.py`, `resource_limits.py` |
| Normalisation functions | Canonical forms for text, email, company, website, address, phone | raw strings | normalised strings or `NormalizedPhone` | Reusable as implemented (as a function library) | `normalization.py`, `countries.py` |
| Role-to-normaliser dispatch | Choose a normaliser from the role name | role path | function | Leads-specific (hard-coded role names) | `candidate_matching.py::_normalizer` |
| Exact-match candidate generation (hash index) | Propose pairs that share a normalised identity key | records, config | set of record-ID pairs | Partially reusable / requires modification: the index mechanics are generic, the roles it indexes (`email`, `phone`, `name.full`) are fixed | `candidate_matching.py` |
| Fuzzy name matching | Propose pairs with similar person names | records, config | set of record-ID pairs | Partially reusable / requires modification (person-name role named `name` only) | `candidate_matching.py` |
| Evidence collection | Compare every configured field of a pair | two records | `FieldComparison` tuple | Partially reusable / requires modification | `candidate_matching.py::compare_records` |
| Workload preflight | Count work before generating pairs; abort over limits | `Dataset`, config, strategies | `WorkloadEstimate` or `ResourceLimitError` | Reusable with configuration (but counts the same fixed roles as the strategies) | `workload.py`, `resource_limits.py` |
| Scoring | Role-weighted score and evidence coverage | `CandidatePair`, config | `CandidateScore` | Partially reusable / requires modification (special-cases the `name` role) | `scoring.py` |
| Classification | Map score, coverage and identity evidence to a class | pair, score, thresholds | `ClassificationResult` | Partially reusable / requires modification (thresholds configurable; role names `name`, `phone` and a hard-coded "two roles" rule for PROBABLE) | `classification.py` |
| Grouping | Conservative group proposals and review links | record IDs, results | `GroupingResult` | Reusable as implemented (contains no role or module names) | `grouping.py` |
| Reporting | Build the JSON document and six CSV files | `Dataset`, results, grouping | dict, JSON text, CSV files | Reusable as implemented (contains no role or module names) | `reporting.py` |
| Secure output | Private files and directories, CSV formula neutralisation | paths, cell values | files with `0600`/`0700`, safe cells | Reusable as implemented | `secure_output.py` |
| Accuracy evaluation | Compare engine output with hand-labelled synthetic ground truth | labelled CSV, labels JSON | evaluation JSON and CSV | Partially reusable / requires modification (fixed ID column `Lead_ID`, loads the Leads example config) | `evaluation.py` |
| Review-queue and label scripts | Build human review queues, consolidate labels | engine reports | review CSVs, label CSVs | Leads-specific working scripts, kept under `output/` (not part of the installed package) | `output/phase15`, `17`, `18`, `19`, `20` scripts |
| CRM transport | Minimal HTTP abstraction with no redirects | `HttpRequest` | `HttpResponse` | Reusable as implemented | `crm/transport.py` |
| Error-text sanitiser | Strip control characters, redact secrets, cap length | any value | safe string | Reusable as implemented | `crm/sanitize.py` |
| Token-response validators | Check `api_domain` host and exact granted scope | token JSON fields | validated host or scope | Reusable as implemented | `crm/validation.py` |
| OAuth token provider and settings | Refresh-token exchange, data-centre URLs, env credentials | env vars | access token | Partially reusable / requires modification (`EXPECTED_SCOPE` is the Leads read scope) | `crm/auth.py`, `crm/settings.py` |
| CRM request guard | Allow only `GET /Leads` and the token POST | `HttpRequest` | passes or raises | Leads-specific | `crm/guard.py` |
| CRM client | Paged, rate-limit-aware `GET /crm/v8/Leads` | settings, fields, limit | raw record dicts | Leads-specific | `crm/client.py` |
| CRM mapping | Raw Lead JSON to `Dataset`, provenance fingerprints | raw dicts, field names | `LeadsFetchResult` | Partially reusable / requires modification (generic shape, Leads naming, rejects lookup-object fields) | `crm/mapping.py` |
| Merge dry-run package | Build and validate (never send) one merge request | label, approval, snapshot | dry-run report | Partially reusable / requires modification (dry run only; scope unresolved) | `merge/` |
| **Merge Records API execution** | Send a merge to Zoho | n/a | n/a | **Planned, not implemented** (no code exists; not approved) | none |
| **Role-type matching engine** | Drive matching strategies from declared role types | v2 config | n/a | **Planned, not implemented** | none (v2 *validates* these configs only) |
| **Generic, module-parameterised CRM connector** | Retrieve Accounts, Contacts, custom modules | n/a | n/a | **Planned, not implemented** | none |
| **CRM metadata discovery** | Discover modules and fields from the CRM | n/a | n/a | **Planned, not implemented** (deliberately deferred) | none |
| **Organisation-name fuzzy matching** | Fuzzy matching on company or account names | n/a | n/a | **Planned, not implemented** (deferred) | none |
| **Lossless fuzzy-matching optimisation** | Faster fuzzy strategy with identical pairs | n/a | n/a | **Planned, not implemented** | none |
| **Report-size reduction** | Smaller reports per pair | n/a | n/a | **Planned, not implemented** | none |
| **`skip_and_report` partial results** | Continue past an over-limit bucket | n/a | n/a | **Planned, not implemented** (deferred to a separate design) | none |

---

## 4. Component sections

### A. Data input and representation

**Responsibility.** Turn any source into one source-independent structure, and reject malformed input early.

**The common representation** (`src/zoho_dedupe/inputs.py`):

```python
@dataclass(frozen=True)
class Record:                      # ≈L14
    record_id: str
    values: dict[str, str | None]  # keyed by the configured field names

@dataclass(frozen=True)
class Dataset:                     # ≈L22
    records: tuple[Record, ...]
    source: str                    # a label or the input path, recorded in reports
```

`values` is keyed by the **configured field names** (CSV header or CRM API name), not by roles. Roles are applied
later by the engine through the configuration.

**CSV adapter** (`inputs.load_csv`, ≈L28). It opens the file as UTF-8 (a BOM is tolerated), parses strictly, and
enforces:

- headers must be non-empty and unique;
- every configured column (and the record-ID column, if configured) must be present, otherwise
  `InputValidationError: CSV is missing configured columns: [...]` (names sorted);
- rows may not have more cells than headers; short rows are padded with `None`;
- a row with no value in any selected column is rejected;
- record IDs are trimmed and must be non-empty and unique when a record-ID column is configured; otherwise a row ID
  such as `r01` is generated from the data-row position (prefix configurable). **These generated IDs are not CRM IDs.**

**CSV column mapping** (Phase A, `header_for` inside `load_csv`, ≈L51). A v2 config may contain
`"csv": {"column_map": {"Email": "E-mail address"}}`. Records still use the configured names (`Email`), but the file
is read from the mapped header. With no map the behaviour is byte-for-byte what it was before. The map applies to
CSV input only. `module_config._parse_column_map` rejects keys that are not configured fields, blank or non-string
headers, and any map that makes two fields read the same column (swapping two headers is allowed).

**Zoho CRM adapter** (`crm/mapping.py::leads_to_dataset`, ≈L78, driven by `crm/__init__.py::fetch_leads_dataset`).

- The record ID is the CRM `id`, **kept as a string**. The mapper raises `CrmMappingError` if an `id` is missing,
  not a string, blank or duplicated. No synthetic IDs are generated for CRM records.
- The fields requested from the CRM are exactly `config.source_fields()` (plus optional provenance fields).
- `null` or absent fields become `None`; numbers are converted to strings; any other type (for example a lookup
  object) raises `CrmMappingError`. A Lead with none of the configured fields populated is *skipped and listed*, not
  silently dropped (`LeadsFetchResult.skipped_record_ids`).
- The dataset source label is the constant `"zoho_crm:Leads"`.
- Optional provenance (`Created_Time` plus a SHA-256 content fingerprint) is returned **beside** the dataset
  (`build_provenance`, `content_fingerprint`) and never enters matching.

**How different sources become the same structure**

| | CSV | Zoho CRM Leads |
|---|---|---|
| Entry point | `load_csv(path, config)` | `fetch_leads_dataset(config, settings, limit=...)` |
| `record_id` | CSV column (trimmed) or `r01`-style row ID | CRM `id` string |
| `values` keys | configured field names, read through `column_map` | configured CRM field API names |
| Missing value | empty cell is `""`, short row is `None` | `null`/absent is `None` |
| Result | `Dataset` | `Dataset` (inside `LeadsFetchResult`) |

Downstream code cannot tell the two apart except through `Dataset.source`.

**Tests.** `tests/test_inputs.py` (7), `tests/test_module_config.py` (column-map tests), `tests/test_crm.py`
(`test_preserves_string_ids_and_maps_missing_fields_to_none`, `test_rejects_missing_id_and_duplicate_ids`).

---

### B. Configuration

**Purpose.** Everything that is data-specific lives in configuration: which fields exist, what role each plays,
how much each role weighs, the phone-region policy, fuzzy settings, thresholds and limits. The processing code
contains no field names of a particular organisation. (It does still contain *role names*; see section 6.)

**Parsing entry point.** `config.config_from_dict` (≈L358) / `load_config` (≈L477) dispatch on `schema_version`:

```python
version = raw.get("schema_version")
if not isinstance(version, bool) and version == 2:
    return compile_for_engine(parse_module_config(raw))        # v2
...
return compile_for_engine(module_from_v1(_config_from_v1(raw)))  # v1 also goes through the module model
```

Both versions end as the `DedupeConfig` dataclass (`config.py`, ≈L87) that the engine consumes. Its fields include
`field_roles`, `role_weights`, `phone_region`, `fuzzy_matching`, `resource_limits`, `thresholds` and `column_map`.

**Schema v1** (`config.example.json`; `config._config_from_v1`, ≈L374)

- Top-level keys: `schema_version`, `dataset`, `field_roles`, `role_weights`, `phone_region`, `fuzzy_matching`,
  optional `resource_limits`. The key set is **frozen**: v1 has no `thresholds` and no `csv` section.
- `field_roles` names must be one of `name`, `email`, `phone`, `company`, `website`, `address`
  (`LEGACY_ROLE_TYPES`, ≈L27). An unrecognised name such as a misspelt `emial` is **rejected** with
  `Unrecognised field role names: [...]` instead of being silently ignored (checked at ≈L417).
- Weights must match the configured roles exactly and sum to 100. A field may belong to only one role.
- Only role *names* are checked; component names inside a role (for example a mistyped address component) are not.

**Schema v2** (`module_config.py::parse_module_config`, ≈L261)

```json
{
  "schema_version": 2,
  "module":  {"api_name": "Leads", "label": "synthetic_leads", "record_id_field": null, "csv_row_id_prefix": "r"},
  "roles": {
    "email": {"type": "email", "weight": 60, "fields": ["Email"]},
    "name":  {"type": "person_name", "weight": 40, "given": ["First_Name"], "family": ["Last_Name"],
              "fuzzy": {"enabled": true, "threshold": 0.9, "parts": ["full"]}}
  },
  "csv": {"column_map": {"Email": "E-mail address"}},
  "thresholds": {"exact_score": 90, "probable_score": 70},
  "resource_limits": {"max_candidate_pairs": 2000}
}
```

Validation rules (all strict; nothing falls back to a default):

- Role identifiers are free-form (`^[A-Za-z][A-Za-z0-9_]*$`), but **every role must declare a supported `type`**:
  `person_name`, `email`, `phone`, `organisation_name`, `website`, `address`, `identifier`, `text`
  (`ROLE_TYPES`, ≈L36). A *custom role identifier* (`tax_id`) is not an *unsupported role type*; they are different
  errors. An unknown type fails with "is not a supported role type".
- Field shapes depend on the type: `person_name` takes `given`/`family`; `address` takes `components` limited to
  `street`, `city`, `state`, `postal_code`, `country`; the rest take `fields`.
- `weight` is required, finite, non-negative; weights sum to 100. Fields cannot be shared between roles.
- Optional `identity`, `exact_candidate` (booleans) and `conflict` (`blocking`/`informational`) must be valid for the
  type (for example `identity` on `address` or `text` is rejected). `fuzzy` is allowed on `person_name` only, at most
  one role.
- `phone_region` is required when a `phone` role exists and rejected when none does.
- Unknown keys are rejected at every level.

**Module configuration model** (`module_config.py`): `RoleSpec` (≈L70: id, type, weight, selection, identity,
exact_candidate, conflict) and `ModuleConfig` (≈L81). `module_from_v1` (≈L337) maps a validated v1 config into this
model, so **both front-ends share one internal model and one compile step**, `compile_for_engine` (≈L380).

**Thresholds** (`classification.ClassificationThresholds`, ≈L26; `module_config.parse_thresholds`, ≈L207)

| Field | Default |
|---|---|
| `exact_score` | 90 |
| `exact_coverage` | 80 |
| `exact_min_identity_roles` | 2 |
| `probable_score` | 70 |
| `probable_coverage` | 60 |
| `minimum_coverage` | 30 |

Omitted values keep the defaults. Unknown keys, booleans, non-numbers and out-of-order values
(`probable_score > exact_score`, `probable_coverage > exact_coverage`, `minimum_coverage > probable_coverage`) are
rejected. The pipeline and the CRM CLI pass `config.thresholds` to `classify_candidate_pair`. **Exception:** the
accuracy evaluation (`evaluation.run_engine`, ≈L180) deliberately uses the default thresholds so that its recorded
baseline stays comparable.

**Resource limits** (`config.ResourceLimits`, ≈L57; section 4H). An optional section; configurations without it use
defaults. Values must be integers of at least 1; unknown keys are rejected, including when `ResourceLimits` is
constructed directly.

**What is operational today versus validated only (schema v2)**

| v2 capability | Operational in the current engine? |
|---|---|
| Parsing and strict validation of any v2 file (any module, custom role ids, all eight types) | **Yes** |
| Running a v2 config whose roles are exactly the six standard ids (`name`, `email`, `phone`, `company`, `website`, `address`) with their standard types and standard strategy behaviour | **Yes** (a v2 Leads file gives engine output identical to v1; golden tests prove it) |
| `thresholds` section | **Yes** (pipeline and CRM CLI; not the evaluation harness) |
| `csv.column_map` | **Yes**, CSV input only |
| `resource_limits` section | **Yes** |
| `fuzzy` block on the `name` role | **Yes** (compiled to the existing fuzzy settings) |
| Custom role identifiers (`tax_id`, `customer_ref`, `employer`, ...) | **Validated only.** `compile_for_engine` raises `UnsupportedByEngineError` |
| Standard id with a non-standard type, or overridden `identity` / `exact_candidate` / `conflict` | **Validated only.** Same error |
| `identifier` and `text` roles, organisation-name exact candidates | **Validated only** |
| Contacts, Accounts and custom-module examples | **Validated only.** They load with `load_module_config` and fail at `load_config` with "needs the role-type engine" |
| Module-specific CRM retrieval for anything but Leads | **Not implemented** (see section 4I) |

The explicit failure is deliberate: a config the engine cannot honour is rejected loudly rather than loading and
being silently inert. (Before Phase A, a misspelt or custom role name loaded without error and did nothing.)

**Tests.** `tests/test_config.py` (12), `tests/test_module_config.py` (104), `tests/test_golden_leads.py` (30),
`tests/test_resource_limits.py` (configuration part).

---

### C. Normalization

**Responsibility.** Make equivalent values compare equal, and say so explicitly when a value cannot be compared.
Normalisation never alters the source record; the reports keep both the original and the normalised value.

All functions are in `src/zoho_dedupe/normalization.py` (and `countries.py`). Before/after values below were
produced by running the functions on synthetic input.

| Field | Function (≈line) | Problem addressed | Before | After |
|---|---|---|---|---|
| Email | `normalize_email` (≈L68) | Case and stray spaces make equal addresses differ | `"  Ana.Lopez@Example.TEST "` | `ana.lopez@example.test` |
| Phone | `normalize_phone` (≈L141) | Formats differ; local numbers need a region | `"+1 (415) 555-0134"`, `"415-555-0134"` (region US), `"0014155550134"` | all become `+14155550134` |
| Phone, not comparable | same | Never guess a region | `"415-555-0134"` with no region | not comparable, reason `region_unresolved` |
| Phone, invalid | same | Garbage should not match garbage | `"abc"`, `"12"` | not comparable: `invalid_phone_number`, `impossible_phone_number` |
| Name | `normalize_text` (≈L49) | Case, accents, punctuation | `"  José  O'Brien-Smith "`, `"Zoë"` | `jose obrien smith`, `zoe` |
| Company | `normalize_company` (≈L75) | Trailing legal suffixes | `"ACME, Inc."`, `"Globex Private Limited"`, `"Acme Pvt. Ltd."` | `acme`, `globex`, `acme` |
| Website | `normalize_website` (≈L92) | Scheme, `www.`, trailing slash | `"https://www.Acme.test/"`, `"acme.test/Contact?x=1"` | `acme.test`, `acme.test/Contact?x=1` |
| Address component | `normalize_address_component` (≈L115) | Street abbreviations | `"12 Main St."`, `"5 W Oak Blvd"` | `12 main street`, `5 west oak boulevard` |
| Country | `countries.canonical_country_code` (≈L32) | Many spellings of one country | `"USA"`, `"United States of America"`, `"u.s."`, `"India"`, `"IN"` | `US`, `US`, `US`, `IN`, `IN`; `"Nowhereland"` gives `None` |

**Phone handling in detail.** A leading `+` or `00` marks an international number, which needs no default region.
Local numbers need one. The region comes from `phone_region` in the configuration:

- `mode: "fixed"` with an explicit ISO region;
- `mode: "country_field"`: read a country field of the same record (for example `address.country`) and map it
  through an explicit `country_to_region` table (country aliases are canonicalised and contradictory aliases are
  rejected at load time);
- `mode: "none"`: local numbers are not comparable.

Extensions are preserved (`+14155550134;ext=...`). A phone that cannot be normalised is recorded as
**non-comparable with a reason**; it is excluded from scoring rather than being treated as a mismatch.

**Country and region resolution.** `canonical_country_code` maps names and ISO codes to alpha-2 (an alias table plus
`pycountry`). `region_for_country` resolves a record's country through the explicit mapping; an unknown country
yields `None`, so the phone is non-comparable rather than guessed (observed: `"USA"` gives `US`, `"Nowhereland"` gives `None`).

**Role-to-normaliser dispatch** (`candidate_matching._normalizer`, ≈L117) picks the function by role name: `email`,
`company`, `website`, `address.street`, `address.country`, otherwise `normalize_text`. This dispatch is one of the
places where the engine is tied to the Leads vocabulary.

**Tests.** `tests/test_normalization.py` (23).

---

### D. Candidate generation

**Responsibility.** Decide *which pairs are worth comparing in detail*, and collect per-field evidence for them.
It does **not** decide whether a pair is a duplicate. That is classification (section E).

| | Candidate generation | Classification |
|---|---|---|
| Question answered | "Do these two records share identity evidence at all?" | "How strong is the evidence, and can it be trusted?" |
| Output | `CandidatePair` with `FieldComparison` evidence (`match`, `fuzzy_match`, `different`, `missing`, `non_comparable`) | `ClassificationResult` with a class, reasons and a review flag |
| Has a score? | No | Yes (from the scoring stage) |
| Code | `candidate_matching.py` | `scoring.py`, `classification.py` |

**Strategies** (`CandidateStrategy` protocol, ≈L93; defaults at `DEFAULT_STRATEGIES`, ≈L511):

```python
DEFAULT_STRATEGIES = (
    ExactNormalizedIdentityStrategy("email"),
    ExactNormalizedIdentityStrategy("phone"),
    ExactNormalizedIdentityStrategy("name.full"),
    FuzzyNameStrategy(),
)
```

Only **personal identity** roles propose pairs: email, phone, and a complete configured given+family name.
Company, website and address are attached as *corroborating evidence* on proposed pairs but never propose a pair on
their own (`generate_candidates` docstring; tests `test_shared_company_website_and_address_do_not_create_identity_candidate`,
`test_matching_company_and_website_alone_do_not_generate_fuzzy_candidates`). Missing values never match.

**Exact normalised identity matching with hash indexes (Phase 28).** `ExactNormalizedIdentityStrategy.propose_pairs`
(≈L458) builds a dictionary from each normalised key to the record IDs that carry it, then emits pairs only inside
each bucket:

```python
for extract_keys in _identity_key_extractors(self.role_path, config):
    index: dict[str, list[str]] = {}
    for record in records:
        for key in extract_keys(record):
            index.setdefault(key, []).append(record.record_id)
    for record_ids in index.values():
        for left_id, right_id in combinations(record_ids, 2):
            proposed.add(tuple(sorted((left_id, right_id))))
```

The keys come from the same helpers that `compare_records` uses, so "shares a key" is equivalent to "the all-pairs
comparison would have reported an exact personal-identity match". The earlier all-pairs implementation is kept only
as a **test and benchmark reference** (`tests/legacy_exact_strategy_reference.py`, not part of the product path), and
tests assert that old and new strategies return identical pairs (`tests/test_candidate_matching.py`,
`test_index_strategy_matches_the_legacy_all_pairs_strategy` and the end-to-end comparison near it).

Measured results recorded by the project's benchmark (`benchmarks/exact_strategy_benchmark.py`, synthetic data, one
development machine; **not re-run for this brief**): at 1,000 records the legacy exact stage took about 172 s against
about 17 ms for the index (identical pairs). At 5,000 records the legacy time (about 72 minutes) is an *estimate* from the measured
per-comparison cost, not a measured run.

**Fuzzy name matching** (`FuzzyNameStrategy`, ≈L486; `_name_similarity`, ≈L148). When enabled, every pair of records is
compared with `compare_records`, and a pair is proposed if the configured name role (default `name.full`) reaches the
threshold (default 0.9 in the example configs). Similarity is token-wise: equal tokens score 1.0; an initial or a
prefix of at least three characters scores 0.9; otherwise `difflib.SequenceMatcher`. Observed on synthetic names:

| Left | Right | Similarity | Candidate at threshold 0.9? |
|---|---|---|---|
| `j smith` | `john smith` | 0.90 | yes |
| `ana lopez` | `anna lopez` | 0.857 | no |
| `katherine smith` | `catherine smith` | 0.889 | no |
| `liz smith` | `elizabeth smith` | 0.50 | no |

Nicknames and near-misses below the threshold are therefore not found (the repository's own accuracy evaluation
documents two such misses).

**Candidate-pair deduplication.** Pairs are normalised to sorted `(low_id, high_id)` tuples and held in a set, so a
pair proposed by several strategies (for example shared email *and* shared phone) is one candidate, and the pair
limit counts it once (`generate_candidates`, ≈L519; tests `test_duplicate_pair_proposals_are_deduplicated`,
`test_a_pair_found_by_several_strategies_counts_once`).

**Evidence collection.** For each distinct pair, `compare_records` (≈L394) walks every configured role leaf and
produces a `FieldComparison` carrying both records' original and normalised values, the matched values, a status,
and any similarity evidence. After this, `generate_candidates` keeps the pair only if at least one *personal
identity* comparison is a match or fuzzy match. Different phone values are reported as `different` but are **not**
treated as a hard identity conflict.

**Complexity and limitations (see also section 4H)**

| Stage | Cost | Notes |
|---|---|---|
| Exact index build | O(n · keys per record) | roughly linear in the input |
| Exact pair emission | O(Σ b²) over buckets of size b | a bucket of 1,000 records sharing one value would emit about 500,000 pairs, which is why bucket size is limited |
| Fuzzy matching | **O(n²)** record pairs, each running `compare_records` | the stage that dominates run time. A sample measurement in the Phase 28 benchmark was about 115 µs per comparison; the README states about 4 minutes at 2,000 records |
| Detailed comparison | one `compare_records` per *distinct candidate* | bounded by `max_candidate_pairs` |

"Phase 28 made exact matching hash-based" is true; "the whole pipeline is linear" is **not**: fuzzy matching is
still all-pairs.

**Tests.** `tests/test_candidate_matching.py` (68), `tests/test_resource_limits.py` (82), `tests/test_golden_leads.py`.

---

### E. Scoring and classification

**Scoring** (`scoring.score_candidate_pair`, ≈L259) turns evidence into a number without deciding anything.

- Each role has a configured **weight** (they sum to 100). Roles with nested components split their weight equally
  across component leaves. A complete name is scored once through `name.full`; components are used only when the
  full name is incomplete.
- Agreement per comparison: exact match 1.0; qualifying fuzzy match = its similarity; different comparable values 0;
  multi-value roles (`Phone` + `Mobile`) use symmetric overlap.
- **Missing and non-comparable evidence is excluded** from the denominator rather than counted as disagreement.
- `score = 100 × weighted agreement points / comparable weight`.
- `evidence_coverage = 100 × comparable weight / configured weight`: how much of the configured evidence was
  actually available for this pair.
- Value conflicts inside a role are retained as evidence.

**Identity evidence.** `classification._identity_roles` (≈L82) collects roles with a match on a personal identifier
(`email`, `phone`, name). *Exact* roles are those with an exact match; *positive* roles include fuzzy matches.
Phone and Mobile count as **one** phone role; given name, family name and full name count as **one** name role.

**Classification** (`classify_candidate_pair`, ≈L181), with the default thresholds:

| Class | Requirements (all must hold) |
|---|---|
| `EXACT_DUPLICATE` | score ≥ 90, coverage ≥ 80, at least 2 independent roles matching exactly, no unresolved personal-identity conflict |
| `PROBABLE_DUPLICATE` | score ≥ 70, coverage ≥ 60, at least one exact identity role, at least 2 positive identity roles, no unresolved conflict |
| `POSSIBLE_DUPLICATE` | positive identity evidence exists, but exact and probable are not met |
| `INSUFFICIENT_EVIDENCE` | no personal identity match, or no scorable evidence, or coverage < 30 |

Company, website and address can never establish identity. Anything other than a clean `EXACT_DUPLICATE` is flagged
`human_review_required`, and so is any pair with a phone difference. In this implementation the "at least 2 positive
roles" rule for PROBABLE is hard-coded; only the six numbers above are configurable.

**Why a high score does not always mean exact.** Observed on synthetic records (default thresholds):

| Pair | Evidence | Score | Coverage | Class | Why |
|---|---|---|---|---|---|
| L1 vs L2 | same name, email and phone (different formatting), same company, same country | 100.0 | 94.0 | `EXACT_DUPLICATE` | three independent exact roles, no conflicts |
| A1 vs A2 | same name only, everything else empty | **100.0** | **30.0** | `POSSIBLE_DUPLICATE` | only one identity role and low coverage: a perfect score over almost no evidence |
| B1 vs B2 | same shared mailbox `info@shared.test`, different people | 50.0 | 60.0 | `POSSIBLE_DUPLICATE` | one exact role; the name difference is an **unresolved personal conflict** |
| C1 vs C2 | same email, `Jon Smith` vs `Jonathan Smith` | 95.0 | 60.0 | `PROBABLE_DUPLICATE` | exact email plus a compatible fuzzy name, but not two *exact* roles |
| E1 vs E2 | fuzzy names only, same company | 90.91 | 33.0 | `POSSIBLE_DUPLICATE` | company cannot establish identity; coverage below 60 |

The score measures agreement over the evidence that exists. Coverage, the count of independent exact identity
roles and unresolved conflicts decide how much that agreement can be trusted. This is why classification is a
separate step from scoring.

**Configurable thresholds.** Section 4B. **Note** that the accuracy evaluation uses the defaults regardless of
configuration.

**Tests.** `tests/test_scoring.py` (10), `tests/test_classification.py` (16, including inclusive threshold
boundaries and "phone and mobile count as one role"), `tests/test_module_config.py` (thresholds tests).

---

### F. Grouping

**Responsibility.** Propose sets of records that can safely be treated together, without inventing relationships
that were never directly established. `grouping.group_classified_pairs` (≈L137) consumes only record IDs and
`ClassificationResult` values. It contains no field, role or module names.

**How classified pairs become groups.**

1. Only `EXACT_DUPLICATE` and `PROBABLE_DUPLICATE` pairs *with* direct identity evidence and *without* unresolved
   personal conflicts are eligible (`_eligible_for_grouping`, ≈L66). A pair that has several disagreeing results is
   not eligible.
2. Eligible pairs are processed strongest first (exact before probable) and merged into clusters.
3. **No transitivity.** Two clusters merge only if *every* cross-pair between their members is itself an eligible
   pair (`directly_supported`, ≈L221). `A~B` and `B~C` do not put `A` and `C` in a group unless `A~C` was also
   classified as eligible.
4. If an equally strong or stronger blocked link touches a cluster, the cluster is marked *contested* and is not
   emitted as a group.

**Review links** (`ReviewLink`, ≈L24) represent every relationship that was *not* accepted into a group: POSSIBLE and
INSUFFICIENT pairs, pairs with unresolved conflicts, disagreeing duplicate results, and pairs blocked by competition
or missing support. Each carries the original pair results and plain-language reasons, and always has
`human_review_required = True`. If a needed cross-pair was never classified, an explicit **unverified** link is
created ("No classified pair result was supplied ... this relationship is unverified").

**Groups** (`DuplicateGroup`, ≈L16) hold the sorted member IDs, the underlying pair results, a review flag (true if
any accepted pair needs review) and the reasons.

**Unassigned records.** `unassigned_record_ids` is simply "records not placed in any proposed group"
(`GroupingResult`, ≈L375). It **includes** records that have review links. It is **not** a statement that a record
is unique. The reports separately list `no_candidate_records` (records that appeared in no candidate relationship at
all). Even that means only "no candidate was *proposed* by the configured strategies", not "confirmed unique".

Synthetic illustration (same five records used in section E: L1/L2 exact, L3 shares only the name, L4 `Anna Lopez`
is not a candidate at threshold 0.9, L5 unrelated):

```
groups:      [('L1', 'L2')]
review links: L1-L3, L2-L3         (POSSIBLE, email conflict, human review required)
unassigned:  ('L3', 'L4', 'L5')    # L3 has review links; L4 and L5 have no candidate pairs
```

**Limitations.** Grouping is conservative by design, so it will leave true duplicates unassigned when evidence is
mixed. The O(k²) all-cross-pairs check applies to cluster merges; clusters are small because the pair and bucket
limits bound them. The grouping step does not select a surviving ("master") record.

**Tests.** `tests/test_grouping.py` (14), including `test_missing_cross_pair_support_blocks_transitive_grouping`,
`test_single_record_is_unassigned_without_a_uniqueness_claim`,
`test_equally_strong_competing_edges_are_not_assigned_arbitrarily`.

---

### G. Reporting and human review

**JSON report** (`reporting.build_report`, ≈L352; `report_to_json`, ≈L480). A deterministic, sorted-key JSON document.
The current pair-first schema is `REPORT_SCHEMA_VERSION = "1.1"` (≈L19) with `reporting_mode` set to `"pairs"` or
`"grouped"`. Top-level keys observed in a pipeline run: `source`, `summary`, `groups`, `review_links`,
`unassigned_records`, `schema_version`, `reporting_mode`, `pair_results`, `no_candidate_records`. Calling
`build_report` with only a grouping result keeps the legacy `"1.0"` layout for compatibility.

- `pair_results` holds **every** classification result with complete evidence: original and normalised values for
  both records, similarity used, conflicts, reasons, score, coverage and the review flag.
- `summary` counts classes, groups, review links, unassigned and no-candidate records.
- The report's `source` field records the input label or path exactly as supplied.

**CSV review queues** (`export_csv_report`, ≈L767). Six UTF-8 files, always all six, with fixed headers
(`_CSV_HEADERS`, ≈L27): `summary.csv`, `groups.csv`, `group_members.csv`, `pair_details.csv`, `review_links.csv`,
`unassigned_records.csv`. Nested evidence and source values are JSON-encoded inside cells. In pair-first mode each
canonical result appears exactly once in `pair_details.csv`; review links reference those rows by ID. Existing
unrelated files in the output directory are left alone, and a run refuses to overwrite existing report files.

**Evaluation reports** (`evaluation.py`; `python -m zoho_dedupe.evaluation`). An offline harness that runs the
unmodified engine on a hand-labelled **synthetic** dataset (80 records with entity-ID ground truth, authored before
any engine run and never derived from engine output; `tests/fixtures/accuracy_eval_*`) and writes
`accuracy_report.json` and `accuracy_pairs.csv`. It reports confusion counts at three operating points (exact only;
exact + probable, the primary point; and review-inclusive). The README records for the primary point 14 true
positives, 0 false positives and 11 false negatives (precision 1.00, recall 0.56), with candidate-generation recall
0.92, and a stored baseline (`accuracy_eval_baseline.json`) is compared by a test so any behaviour change is visible.
These figures describe **this synthetic corpus only**; they are not accuracy claims about real CRM data.

**Consolidated review labels.** Reviewed pairs are recorded in a labels table with the columns `pair_id`,
`left_record_id`, `right_record_id`, `engine_classification`, `engine_score`, `human_decision`, `label_source`,
`reviewer_comments` (`merge/inputs.py::LABEL_COLUMNS`). The decision vocabulary is `DUPLICATE`, `NOT_DUPLICATE`,
`INSUFFICIENT_INFORMATION`. Each label carries its **provenance** in `label_source`, and the two sources that exist
in the project's history are *not* independent verified ground truth (one is a bulk confirmation by the data owner,
the other a simulated review of synthetic test data with a few owner overrides). Labels are therefore never merged
or relabelled across sources, and no accuracy figure should be quoted from them.

**Human validation workflow** (as implemented by the review scripts, which are working scripts under `output/` and
not part of the installed package):

1. The engine writes reports (private, formula-safe).
2. A queue-building script selects pairs by classification and writes a review CSV. It leaves the human-decision and
   comment columns blank, never overwrites existing files, verifies its inputs reconstruct exactly before writing,
   and prints aggregate counts only.
3. A person fills in decisions (`DUPLICATE`, `NOT_DUPLICATE`, `INSUFFICIENT_INFORMATION`) and comments.
4. A consolidation script validates the completed files and writes one labels table plus a summary.
5. Only a separate, explicit, one-pair approval can feed the merge **dry run**.

**What a reviewer receives:** for each relationship, the class, score, coverage, the exact values on both sides,
which roles matched, which conflicted, and plain-language reasons including "Human review is required before
treating this result as confirmed."

**What remains the reviewer's decision:** whether two records are truly the same entity; which record is the
master; which fields to take from which record; and whether a merge should ever be attempted. The engine never
selects a master and never executes a merge.

**Tests.** `tests/test_reporting.py` (25), `tests/test_pipeline.py` (8), `tests/test_accuracy_evaluation.py` (25),
`tests/test_review_script_csv_safety.py` (32), `tests/test_merge.py` (45).

---

### H. Security and resource protection

CRM data is personal data (names, emails, phones, company, addresses), and the tool holds credentials for a system
of record. The protections below are therefore part of the design, not an afterthought.

| Protection | Implementation | Why it matters for CRM data | Tests |
|---|---|---|---|
| **Private output files** | `secure_output.ensure_private_directory` (≈L28) creates new directories `0700`; `open_private_text` (≈L42) creates files `0600` atomically with `O_NOFOLLOW` (a planted symlink is refused) and no "create, then chmod" window. An *existing* directory keeps its mode | Reports contain full source values; default umask would make them world-readable | `tests/test_secure_output.py` (49) |
| **CSV formula injection** | `csv_safe` (≈L70) prefixes `'` to a text cell whose first meaningful character (after whitespace, control and invisible format characters, including full-width compatibility forms) is `=`, `+`, `-` or `@`. Numbers, booleans and `None` are untouched. Applied **only at the export boundary** (`reporting._write_csv`, provenance CSV, evaluation CSV) | CRM text is user-controlled; a field starting with `=` could execute when a reviewer opens the CSV in a spreadsheet | `tests/test_secure_output.py`, `tests/test_review_script_csv_safety.py` |
| **Credential handling** | Credentials come only from environment variables (`ZohoSettings.from_env`, `crm/settings.py` ≈L80). `ZohoSettings` fields, `HttpRequest.headers/body` and `HttpResponse` fields are `repr=False`. Token POST sends credentials in the **body**, never the URL. Server error text is sanitised (control characters removed, known secrets redacted *before* truncation, length capped). The CRM CLI scans every file it wrote for the credential values and deletes the reports if one is found. `.gitignore` excludes `.env`, `.env.*`, `*.token`, `secrets/` and `output/` | Prevents tokens reaching logs, exceptions, reports or version control | `tests/test_crm.py` (e.g. `test_failed_token_refresh_and_errors_do_not_leak_secrets`, `test_http_response_repr_hides_body_and_headers`) |
| **Test-organisation guard** | `ZOHO_ENV=test` must be set or `from_env` refuses to connect | Guards against pointing the tool at production by accident | `test_settings_require_test_guard_and_credentials` |
| **Read-only CRM access** | `crm/guard.py::restrict_transport` (≈L18) wraps the transport so that only two request shapes can ever be sent: `GET` of `{api_base}/Leads` over HTTPS with an allow-listed query and no body, and the OAuth token `POST` to the exact token URL. Every other method or URL raises `CrmRequestNotAllowedError`. The client class exposes no write method. The transport never follows redirects. The CLI also reports `crm_write_requests` (always 0 in tests) | Structural guarantee: a bug elsewhere still cannot send a write | `test_guard_blocks_everything_but_leads_get_and_token_refresh`, `test_client_transport_is_guarded_for_token_refresh_too` |
| **Token-response validation** | `api_domain` must be a bare `https://host` equal to the approved API host for the data centre; granted scope must equal exactly `ZohoCRM.modules.leads.read`. Mismatch aborts before any CRM request | A token that is broader than intended, or points at another host, is rejected | `test_write_or_broader_scope_aborts_before_any_crm_request`, `test_malformed_api_domain_aborts_before_any_crm_request` |
| **Workload preflight** | `workload.preflight` (≈L131) counts records, fuzzy comparisons, fuzzy name lengths and exact-bucket sizes with the same key extractors the strategies use, *without creating pairs* | Detect an oversized or adversarial input before the expensive stage | `tests/test_resource_limits.py` |
| **Configurable resource limits** | `config.ResourceLimits` defaults below; enforced in the preflight **and** during generation (distinct pair count is checked as pairs are collected) | A few shared values (for example a shared mailbox) can create a combinatorial explosion in pairs and report size | same |
| **Fail-closed behaviour** | Any limit breach raises `ResourceLimitError` (`resource_limits.py` ≈L9): no reports or partial queues written, no record classified as unique, distinct exit code **3**. The message contains the limit name and counts only, never record values or IDs | A partial result that looks like a finished analysis is worse than no result | `test_pipeline_aborts_without_writing_anything`, `test_error_messages_never_contain_record_values`, `test_crm_command_aborts_without_reports_and_without_personal_data` |

**Default resource limits (configurable in `resource_limits`)**

| Limit | Default | What it bounds |
|---|---|---|
| `max_input_records` | 2000 | records per run |
| `max_fuzzy_comparisons` | 2,000,000 | n(n-1)/2 record pairs when fuzzy matching is enabled (exactly the 2,000-record case) |
| `max_bucket_size` | 50 | records sharing one normalised email, phone or full name |
| `max_candidate_pairs` | 2000 | *distinct* candidate pairs |
| `max_fuzzy_name_length` | 256 | characters in each normalised name value that fuzzy matching compares |

**Honest limits of these protections.** Reports still contain complete personal data; no masking or redaction mode
exists. Existing output directories created earlier keep their old permissions. The pair-collection step builds the
proposed pair set before the cap stops it, so memory before an abort is bounded by the other limits rather than by
the pair cap. Details in section 6.

---

### I. CRM integration

**Existing integration (implemented, Leads only)**

| Aspect | What exists | Where |
|---|---|---|
| Authentication | OAuth 2.0 refresh-token grant for a Zoho *Self Client*: `POST https://accounts.zoho.<dc>/oauth/v2/token` with `grant_type=refresh_token`, `client_id`, `client_secret`, `refresh_token` in the form body. The access token is cached and refreshed 60 s before expiry; one forced refresh after an HTTP 401; a rejected second attempt raises `CrmAuthError` | `crm/auth.py::TokenProvider` (≈L20, `_refresh` ≈L65) |
| Data centres | `com`, `eu`, `in`, `com.au`, `com.cn` map to an approved API host and accounts host; a non-production environment key also exists. Unknown keys are rejected, including when `ZohoSettings` is constructed directly | `crm/settings.py::DATA_CENTERS` (≈L14); `test_india_data_center_urls`, `test_data_center_is_validated_when_constructed_directly` |
| API transport | A minimal `HttpRequest`/`HttpResponse` abstraction and a standard-library transport with a 30 s timeout and **no redirect following**. Tests inject a fake transport, so the client is exercised without a network | `crm/transport.py` |
| Leads retrieval | `GET {api_base}/crm/v8/Leads` with `fields` (the configured field API names, at most 50), `per_page`, `page`, `sort_by=id`, `sort_order=asc`, `converted` (`false` by default) | `crm/client.py::ZohoLeadsClient.fetch_leads` (≈L86) |
| Pagination | `page` 1 to 10 at `per_page` up to 200 (at most 2,000 records, the limit before a page token is needed). Stops at the requested `limit`; stops on an **empty page**; aborts on a repeated record ID or repeated `next_page_token`; the page count is a hard cap and reaching it without enough records raises an error rather than returning a partial result. `limit` must be a real integer from 1 to 2,000 (booleans, floats and strings are rejected) | `client.py` ≈L86-157; `test_paginates_with_page_numbers_and_truncates_to_limit`, `test_page_limit_is_a_hard_stop_and_never_returns_a_partial_result`, `test_limit_must_be_a_strict_integer` |
| Rate limits and errors | HTTP 429: up to 3 retries using `Retry-After` (non-finite values fall back to exponential backoff, wait capped at 60 s). HTTP 5xx or a network error: one retry after 10 s. 401: one token refresh. 403 and `OAUTH_SCOPE_MISMATCH`: no retry (`CrmScopeError`). All error text is sanitised and length-capped | `client.py::_send_with_retries` (≈L176) |
| API guards | See section 4H: the transport guard, the token-response validators, the `ZOHO_ENV=test` guard | `crm/guard.py`, `crm/validation.py`, `crm/settings.py` |
| Field mapping | The field API names used for matching are exactly the names in the configuration (`config.example.json` lists, for example, `First_Name`, `Last_Name`, `Email`, `Phone`, `Mobile`, `Company`, `Website`, `Street`, `City`, `State`, `Zip_Code`, `Country`). They were confirmed against a test organisation in earlier phases; this brief did not re-check them | `crm/mapping.py`, `config.example.json` |
| API scopes | The client requires exactly **`ZohoCRM.modules.leads.read`** (`EXPECTED_SCOPE`, `crm/settings.py` ≈L35) and aborts if the token carries any other scope, wider or narrower. No metadata, settings or write scope is requested | `crm/settings.py`, `crm/validation.py::validate_granted_scope` |
| Command line | `python -m zoho_dedupe.crm --output DIR [--config FILE] [--limit N] [--group] [--provenance \| --provenance-only]`; default limit 20, maximum 2,000; refuses to overwrite before any request; prints counts, paths and a log of the HTTP requests sent, never record values | `crm/__main__.py::main` (≈L98) |

**Proposed generic module support (NOT implemented)**

- A connector parameterised by module API name (Accounts, Contacts, custom modules). Today the module name `Leads` is a
  constant in the guard (`LEADS_MODULE`), the client (`ZohoLeadsClient`, `fetch_leads`), the scope (`EXPECTED_SCOPE`),
  the mapping (`SOURCE_LABEL`, `leads_to_dataset`) and the CLI.
- Per-module read scopes (`ZohoCRM.modules.<module>.read`), validated the same exact way.
- Automatic discovery of modules and field metadata. This was explicitly **deferred**: it would need additional
  scopes and API calls whose behaviour has to be verified against official documentation first.
- Support for lookup-object fields (the current mapper rejects them).
- The `module.api_name` value in a v2 config is currently parsed and carried into `DedupeConfig.module_name`, but the CRM
  layer does not use it.

---

### J. AI-assisted development

This section is limited to what can be verified from the repository and the development record available to the
author of this brief.

**Runtime.** The matching engine is **deterministic Python**. There is no LLM, model call, embedding or learned
component anywhere in `src/`; the only third-party runtime libraries are `phonenumbers` and `pycountry`. Fuzzy name
similarity is `difflib.SequenceMatcher` plus explicit token rules. Nothing in the runtime depends on an AI service.

**Development.** The project was built in phases with an AI coding assistant working inside the repository, under a
human owner who approved the design at each phase boundary. What can be verified:

- The repository pins a Zoho CRM skill (`skills-lock.json`, source `zoho/crm-skills`, installed under
  `.agents/skills/zoho-crm`) that the assistant used for API-v8 operation and scope selection.
- Phases were gated: design and review findings were presented first, and implementation started only after explicit
  approval, with constraints such as "no CRM calls", "no new dependencies", "do not modify matching logic".
- The assistant wrote the code and tests, ran the test suite, and reported counts. For the most recent phases it also
  ran **mutation checks** (deliberately breaking the new validation and wiring code in throwaway copies of the repo)
  to confirm the tests detect the breakage. One such check exposed an untested wiring path (the CRM command ignoring
  configured thresholds), which was then covered by a test.
- A security review was run by a separate review agent in read-only mode; the owner chose which findings to fix.
- Live retrievals from a test organisation were performed under the read-only guard in earlier phases, by the human
  owner's explicit decision. Human review decisions were provided by people, not generated.

**Not verifiable from the repository:** time saved, defect rates compared with manual development, or how much of
the code was edited by hand. Do not state such figures.

---

## 5. Reusable-architecture work (Phase A)

**Goal.** Make it possible for another organisation or module to be described by configuration rather than by
editing Python, **without changing a single Leads result**. Phase A builds the *foundation* (configuration model,
validation, compiler, CSV mapping, thresholds, regression baseline). It does **not** make the engine multi-module.

> **Not implemented, stated plainly:** the role-type matching engine (the code that would pick strategies from a
> role's declared type) and a generic, module-parameterised CRM connector. Contacts, Accounts and custom-module
> configurations validate, but cannot be run.

### 5.1 The golden Leads baseline

Before any source change, the current behaviour was captured as data:

- `tests/fixtures/golden_leads.json`, produced by `tests/golden_leads_support.py` from the then-unmodified code, with a
  note that it must never be regenerated to make a failing test pass.
- It pins, for four scenarios (the 20-row fixture: 7 candidate pairs; the 80-record accuracy corpus: 39 pairs; two
  deterministic, RNG-free dense synthetic sets: 76 and 505 pairs): every pair's class, score, coverage, exact and
  positive identity roles, review flag and unresolved conflicts; the groups; the review links; the unassigned count;
  and SHA-256 hashes of the JSON report and of each exported CSV.
- It also pins snapshots of six v1 configurations (the two shipped files and four variants covering fixed region,
  country-field region, fuzzy on a component, and a non-Leads field naming).
- `tests/test_golden_leads.py` (30 tests) replays all of this against the current code, through both the v1 and the
  v2 front-end, including a mechanical v1-to-v2 translation of every v1 config and a v2 Leads fixture
  (`tests/fixtures/module_configs/leads_v2.json`).

Why this matters for reuse: any future engine change can be judged against a recorded, reviewable definition of "the
Leads behaviour did not change".

### 5.2 Schema v1, schema v2 and the compiler

```mermaid
flowchart LR
    V1["v1 JSON<br/>(frozen key set,<br/>six role names)"] --> P1["_config_from_v1<br/>+ role-name check"]
    V2["v2 JSON<br/>(module, roles with types,<br/>csv, thresholds, limits)"] --> P2["parse_module_config<br/>strict validation"]
    P1 --> M1["module_from_v1"]
    M1 --> MC["ModuleConfig / RoleSpec<br/>(one internal model)"]
    P2 --> MC
    MC --> CE["compile_for_engine<br/>_require_executable"]
    CE -->|"standard Leads roles"| DC["DedupeConfig<br/>(consumed by the unchanged engine)"]
    CE -->|"anything else"| UE["UnsupportedByEngineError<br/>'needs the role-type engine'"]
```

Key design choices: v1 keeps working unchanged (every shipped config and existing test config still loads); the new
v1 rule rejects unrecognised role names; v2 is validated completely even when it cannot be executed; and an
executable check at the compile step turns "valid but unsupported" into an explicit error rather than a silent no-op.

### 5.3 Custom role identifiers

In v2 a role's *identifier* is user-chosen (`tax_id`, `customer_ref`, `employer`, `vendor_ref`), while its *type* must
come from the supported list. The two are separate checks, so `"type": "customer_ref"` is rejected as an unsupported
type, but `"customer_ref": {"type": "identifier", ...}` is a valid custom role. Today the compile step accepts only
the six standard identifiers; custom ones raise `UnsupportedByEngineError`. This is the hook the planned engine
would use.

### 5.4 CSV column mapping and configurable thresholds

Described in section 4A and 4B. In short: `csv.column_map` renames CSV headers without changing the configured
field names or any downstream behaviour (default: no map, no change), and `thresholds` makes the six classification
numbers configurable with the historical defaults. Tests prove that explicit default thresholds reproduce the golden
runs, that a stricter threshold changes the classification, that the CRM command honours configured thresholds, and
that a renamed CSV with a column map yields a report identical to the original apart from the source label.

### 5.5 Accounts, Contacts and custom-module examples (validated only)

Synthetic examples live in `tests/fixtures/module_configs/` and are covered by validation tests.

| File | Illustrates | Runs today? |
|---|---|---|
| `leads_v2.json` | the Leads configuration expressed in v2 | **Yes**, identical to v1 results |
| `contacts_v2.json` | two email fields, `Account_Name` as an `employer` role, a custom `customer_ref` identifier, a fixed phone region, threshold overrides | No (custom role ids) |
| `accounts_v2.json` | `organisation` as an exact-candidate organisation-name role with `identity: false`, a custom `tax_id` identifier, website, phone, address | No |
| `custom_module_v2.json` | a made-up `Vendor_Registry` module with `vendor_ref`, `vendor_name`, `billing_mail` and a `csv.column_map` | No |

Excerpt (Accounts, synthetic names):

```json
"organisation": {"type": "organisation_name", "weight": 40, "fields": ["Account_Name"],
                 "exact_candidate": true, "identity": false},
"tax_id":       {"type": "identifier", "weight": 20, "fields": ["Tax_Registration__c"]}
```

Loading it through the engine entry point gives (observed):

```
UnsupportedByEngineError: Configuration is valid but needs the role-type engine, which is not available yet:
role 'organisation' is not a standard role identifier; role 'tax_id' is not a standard role identifier; ...
```

### 5.6 What changed and what did not (Phase A)

| Unchanged | Modified | Added |
|---|---|---|
| normalisation, candidate generation, scoring, classification logic, grouping, reporting, workload preflight, resource-limit behaviour, secure output, CRM client | `config.py` (dispatch, role-name check, new fields), `inputs.py` (column map), `pipeline.py` and `crm/__main__.py` (pass configured thresholds) | `module_config.py`, golden fixture and tests, v2 example configs, README section |

Observable behaviour changes: v1 configurations with unrecognised role names are now rejected; v2 requires
`module.api_name`; v1 cannot carry the new sections.

### 5.7 Why the foundation is useful, and what it is not

Useful: a partner can already *describe* a module in a reviewable file and have it checked strictly; the internal
model gives the future engine one typed structure to read; every later change is protected by the golden baseline;
and failures are explicit. **Not** established: that Accounts or Contacts can be matched correctly. That requires the
role-type engine and its own evaluation data, neither of which exists.

---

## 6. Known limitations

| # | Limitation | Evidence | Consequence |
|---|---|---|---|
| 1 | **CRM retrieval is Leads-only.** Module name, scope, guard, client, mapping and CLI are Leads constants | `crm/guard.py` (`LEADS_MODULE`), `crm/settings.py` (`EXPECTED_SCOPE`), `crm/client.py` | Other modules need a new, module-parameterised connector; CSV input works for any file whose config the engine can run |
| 2 | **Role-name assumptions in the engine.** Roles `email`, `phone`, `name`, `company`, `website`, `address` are hard-coded in `_normalizer` (`candidate_matching.py` ≈L117), `is_personal` (≈L284), `DEFAULT_STRATEGIES` (≈L511), `scoring.py` name handling (≈L85, L170-219) and `classification.py` (≈L144-152, hard-coded two-role rule at ≈L225-232) | code | Custom role ids and non-standard types are rejected at compile time |
| 3 | **No generic Accounts or Contacts matching yet.** For example, organisation name and website never propose a pair | `test_shared_company_website_and_address_do_not_create_identity_candidate` | Accounts with the same name and website produce no candidate today |
| 4 | **Single-identity modules cannot reach EXACT or PROBABLE.** EXACT needs at least two exact identity roles and PROBABLE needs at least two positive roles | `classification.py` ≈L219-232 | A module with one identity role would be capped at POSSIBLE until the classifier is generalised |
| 5 | **No Merge Records API execution.** The merge package builds and validates one request in dry-run mode only; its OAuth scope question is unresolved in the project notes | `merge/dry_run.py`, `merge/request.py` | Duplicates are found and reviewed, never merged by this tool |
| 6 | **Human review is necessary.** Only a clean `EXACT_DUPLICATE` avoids the review flag; labels in the project are not verified ground truth | `classification.py` ≈L303 | Do not describe output as confirmed duplicates |
| 7 | **Fuzzy matching is quadratic**, person names only, threshold-based (nicknames and near misses are missed) | `FuzzyNameStrategy` (≈L486) | About 4 minutes at 2,000 records (README). A lossless optimisation is approved in principle but **not implemented** |
| 8 | **Resource limits constrain size.** 2,000 records per run; no automatic batching; exceeding any limit aborts the whole run | `ResourceLimits`, `workload.py` | An analysis of a selected subset must not be presented as covering a whole organisation. The CRM command prints `limit_reached` to flag a possibly larger org |
| 9 | **Report size.** Reports carry complete evidence for every pair, so size grows with pairs, not records. A prior investigation measured about 59 KB of JSON per pair in an adversarial case; that investigation's scripts are not kept in the repository and the figure was not re-measured for this brief | README "Resource limits" section | Report-size reduction is planned, not implemented. The pair cap (2,000 default) bounds but does not eliminate this |
| 10 | **Reports contain full personal data and the input path.** No masking or redaction mode | `reporting.py` (`source_values`, `source`) | Treat outputs as personal data; share only synthetic data |
| 11 | **Peak memory before an abort.** The distinct-pair set is built while pairs are collected, so the pair cap stops it only after it grows | `generate_candidates` ≈L544-558 | Bounded by the bucket and fuzzy limits rather than by the pair cap |
| 12 | **Phone differences are not conflicts; missing values never match** | tests `test_different_phones_do_not_block_other_matching_identity_evidence` | Intended, but a reviewer should know it |
| 13 | **Configuration gaps.** v1 checks role names but not component names; `csv.column_map` is CSV-only; the evaluation harness ignores configured thresholds; lookup-object CRM fields are rejected | `config.py`, `crm/mapping.py`, `evaluation.py` | Known, documented, not yet addressed |
| 14 | **Human-review scripts are working scripts under `output/`** (git-ignored), not an installed, versioned feature | `.gitignore`, `output/phase*/` | A partner would need to package or rewrite them |
| 15 | **No cross-module duplicate detection**, and no metadata discovery | scope decision | A Lead and a Contact are never compared |

---

## 7. Article-support material

### 7.1 Suggested technical narrative

1. **The problem.** CRM duplicates are costly to merge wrongly, so a tool must explain itself and keep humans in the
   loop.
2. **Design stance.** Deterministic, explainable rules. No ML. Every decision traces to named evidence.
3. **Pipeline.** Source adapters feed one `Dataset`; then normalise, propose candidates, collect evidence, score,
   classify, group conservatively, report.
4. **Separation of concerns.** Candidate generation answers "worth comparing?"; classification answers "can this be
   trusted?"; grouping answers "can these be treated together without inventing links?".
5. **Safety by construction.** Read-only transport guard, exact-scope check, private outputs, formula-safe CSV.
6. **Scale honestly.** Hash-indexed exact matching, then fail-closed limits because fuzzy matching is still quadratic.
7. **Making it reusable without breaking it.** Golden baseline, schema v2, a compiler, and an explicit "valid but not
   yet supported" error.
8. **What is not done.** Generic modules, merge execution, fuzzy optimisation, metadata discovery.

### 7.2 Engineering decisions worth discussing

1. **Deterministic over learned matching.** Why explainability and reviewability beat a black box for CRM data.
2. **Candidate generation separated from classification.** Evidence is preserved so every class has reasons.
3. **Identity evidence versus corroboration.** Company, website and address can never establish identity (the "100
   score, 30% coverage" case in section 4E shows why).
4. **Conservative grouping without transitivity.** Unassigned is not unique; missing cross-pairs become explicit
   unverified review links.
5. **Fail-closed resource limits** with a distinct exit code, so a limit abort can never be mistaken for a clean run.
6. **Read-only by construction.** The guard sits at the transport layer, so even a future coding mistake cannot send a
   write; the token's scope and API host are validated before use.
7. **Proving an optimisation by keeping the old code as a test reference** (legacy all-pairs strategy versus the
   hash index, identical pairs asserted).
8. **Golden characterisation before refactoring** and strict validation that turns silent misconfiguration (a
   misspelt role) into an error.

### 7.3 Implementation challenges and how they were addressed

1. **Exact matching blew up quadratically.** The all-pairs scan took about 172 s at 1,000 records. A hash index gives
   the same pairs in about 17 ms (benchmark in the repo); equivalence tests keep it honest. *Caveat:* fuzzy matching
   remains quadratic.
2. **Phone numbers without a region.** Rather than guess, the engine marks them non-comparable with a reason and
   excludes them from scoring; the region comes only from an explicit fixed value or country mapping.
3. **Spreadsheet and file safety.** CSV cells starting with `=`, `+`, `-`, `@` (even after spaces or invisible
   characters) are prefixed at the export boundary only, while genuine `+`-prefixed phone numbers and numeric cells
   are handled deliberately; files are created `0600` atomically.
4. **Changing configuration without changing behaviour.** A golden baseline captured first, a single internal model
   for both schemas, and mutation checks that revealed one untested code path.
5. *(Optional)* **Pagination on a paged API.** Page 1 to 10 at 200 per page, stopping on empty pages, repeated IDs or
   tokens, never returning a silent partial result.

### 7.4 Code excerpts suitable for an article

All are short, from `src/zoho_dedupe/`.

**The hash-index exact strategy** (`candidate_matching.py`, ≈L458-483): see section 4D.

**The read-only guard** (`crm/guard.py`, ≈L26-52):

```python
if method == "GET":
    allowed = (parts.scheme == "https" and parts.netloc == api.netloc
               and parts.path == leads_path and not parts.fragment
               and request.body is None and query_names <= ALLOWED_QUERY_PARAMS)
elif method == "POST":
    allowed = request.url == token_url
else:
    allowed = False
if not allowed:
    raise CrmRequestNotAllowedError("Blocked request: only GET Leads retrieval and the OAuth token refresh are permitted")
```

**Classification rules** (`classification.py`, ≈L219-232):

```python
exact_qualifies = (score.score >= thresholds.exact_score
                   and coverage >= thresholds.exact_coverage
                   and len(exact_roles) >= thresholds.exact_min_identity_roles
                   and not unresolved_conflicts)
probable_qualifies = (score.score >= thresholds.probable_score
                      and coverage >= thresholds.probable_coverage
                      and bool(exact_roles) and len(positive_roles) >= 2
                      and not unresolved_conflicts)
```

**Formula-injection neutraliser** (`secure_output.py`, ≈L70-89): see the function; the first meaningful character
test is `character in _FORMULA_CHARACTERS or unicodedata.normalize("NFKC", character) in _FORMULA_CHARACTERS`.

**Fail-closed preflight** (`workload.py`, ≈L131-): checks cheapest first (records, fuzzy comparisons, name length,
bucket size, implied pair count) and raises `ResourceLimitError` before any pair exists.

**A v2 role** (`tests/fixtures/module_configs/`): `"email": {"type": "email", "weight": 30, "fields": ["Email"]}`.

### 7.5 Synthetic example data (real output of the real code)

Five synthetic Leads (configured fields shown; all other configured fields empty):

| ID | First | Last | Email | Phone | Company | Country |
|---|---|---|---|---|---|---|
| L1 | Ana | Lopez | ana.lopez@example.test | +1 415 555 0134 | Acme Inc | USA |
| L2 | ANA | López | ` Ana.Lopez@Example.test` | (415) 555-0134 | ACME | United States |
| L3 | Ana | Lopez | a.lopez@other.test | (none) | Globex | USA |
| L4 | Anna | Lopez | (none) | (none) | (none) | (none) |
| L5 | Wei | Chen | wei@solo.test | (none) | (none) | (none) |

| Stage | Result |
|---|---|
| Normalisation | L1/L2 email `ana.lopez@example.test`; phone `+14155550134` (L2's local number uses the country field `United States` to get region US); name `ana lopez`; company `acme` |
| Candidate generation | L1-L2 (email, phone, name); L1-L3 and L2-L3 (name only). **No** candidate for L4: `ana lopez` vs `anna lopez` is 0.857, below 0.9. None for L5 |
| Scoring and classification | L1-L2: score 100.0, coverage 94.0, `EXACT_DUPLICATE`. L1-L3 and L2-L3: score 48.44, coverage 64.0, `POSSIBLE_DUPLICATE`, unresolved email conflict, review required |
| Grouping | group `(L1, L2)`; review links L1-L3, L2-L3; unassigned `(L3, L4, L5)` |

The L4 row doubles as a teaching point: a possibly real duplicate that the configured threshold does not surface.

### 7.6 Factual claims that can safely be made

- The matching engine is deterministic Python; there is no LLM or ML model at runtime.
- The CRM client is structurally read-only: its transport guard permits only `GET` of the Leads endpoint and the
  OAuth token request, and the client class has no write methods.
- CRM record IDs are preserved as strings; none are generated for CRM records.
- The client requires exactly the `ZohoCRM.modules.leads.read` scope and the approved API host, and aborts otherwise.
- Retrieval is capped at 2,000 records per run (pages 1 to 10 at 200 per page) and never silently returns a partial
  result.
- Reports are created with owner-only permissions (`0700` directories, `0600` files) and CSV cells are neutralised
  against spreadsheet formula injection at the export boundary.
- Exact-match candidate generation uses hash indexes and was verified to produce identical pairs to the earlier
  all-pairs version; at 1,000 synthetic records it was measured at about 17 ms versus about 172 s.
- Fuzzy name matching is all-pairs and therefore quadratic; exceeding any configured resource limit aborts the whole
  analysis (exit code 3) and writes nothing.
- The classifier uses six configurable thresholds with documented defaults; a high score alone does not make a pair
  `EXACT_DUPLICATE`.
- Grouping never infers a link transitively; "unassigned" does not mean unique.
- The project has a merge **dry-run** package that never sends a request; Merge Records API execution is not
  implemented.
- Schema v2 and a compiler exist; Leads runs identically through v1 and v2 (proved by a golden baseline); Accounts,
  Contacts and custom-module configurations validate but do not run yet.
- The test suite contained 761 passing tests when this brief was prepared.

### 7.7 Claims to avoid (unsupported)

- "Works for any Zoho module" or "supports Accounts and Contacts". Configurations validate; nothing runs.
- "Duplicates are merged automatically" or that the tool performs merges.
- Any accuracy, precision or recall claim about real CRM data. The only figures are on a small authored synthetic
  corpus, and the human labels are not independent ground truth.
- "Linear scalability" or "handles millions of records". The limit is 2,000 per run and fuzzy matching is quadratic.
- "AI-powered matching" or "uses an LLM". AI tools helped *write and test* the code; they do not run in it.
- "Production-ready", "certified secure" or "GDPR compliant". A security review found issues that were partly
  addressed; reports still contain full personal data; nothing here is a compliance claim.
- "The Merge Records API is supported/tested" and any statement about its required OAuth scope (unresolved).
- "Unassigned or no-candidate records are unique."
- Time-saving or productivity figures from AI assistance.
- Statements about specific Zoho API behaviour beyond what the code and tests assume, unless re-checked against the
  official documentation.

### 7.8 Suggested diagrams and screenshots

1. The architecture diagram (section 2.1), redrawn with the source/engine/review/merge boundary highlighted and the
   unimplemented merge box dashed.
2. A "funnel" graphic: all possible pairs, then candidate pairs, then classified pairs, then groups and review links
   (shows why candidate generation matters).
3. A before/after normalisation table (section 4C).
4. A score-versus-coverage scatter for a handful of synthetic pairs, annotated with the classification each lands in
   (shows why 100 is not always exact).
5. A screenshot of `pair_details.csv` and `review_links.csv` from a **synthetic** run (never real data), with the
   reasons column visible.
6. A terminal screenshot of a resource-limit abort (exit code 3, message with counts only).
7. A side-by-side of the v1 and v2 Leads configurations, and the explicit `UnsupportedByEngineError` for an Accounts
   file.
8. A benchmark chart of exact-matching time versus records (legacy versus index), labelled as synthetic and noting
   that the 5,000-record legacy figure is an estimate.

---

## 8. Verification notes

**What was done for this brief**

- Read the source for every module cited, the configuration files, the README and the test file names.
- Ran the full test suite once: **761 passed**. Per-file counts came from the test collection listing.
- Ran read-only, in-memory probes of the real functions with synthetic data to produce the normalisation, similarity,
  scoring, classification, grouping and configuration-error examples shown above.
- Read the stored benchmark result files (aggregate numbers only) for the Phase 28 timings.
- Verified that `src/` imports only the standard library, `phonenumbers` and `pycountry`, and no AI or ML library.

**What could not be verified or was not re-checked**

- **Live Zoho behaviour.** No CRM calls were made for this brief. Endpoint behaviour, the field API names in
  `config.example.json`, the 2,000-record page limit and the `ZohoCRM.modules.leads.read` scope are taken from the
  code, its tests and earlier-phase records, not re-confirmed against the official documentation here.
- **Merge scope.** The statement that the specification and the human documentation disagree about the merge OAuth
  scope comes from the project's own earlier notes and was not re-checked.
- **Benchmark and investigation timings.** The 172 s, 17 ms and the 5,000-record estimate come from stored
  benchmark output; they were not re-run. The "about 4 minutes at 2,000 records", the "about 59 KB per pair" figure and the
  README's accuracy figures are documented values, not re-measured here (the accuracy baseline is compared by a test
  that passed in the full run).
- **Review and label scripts.** They live under `output/` (git-ignored). Their documented behaviour was read from
  their header comments and the label-input module; their CSV safety is covered by a test, but each script was not
  re-executed.
- **AI-assisted development.** The description reflects the verifiable development record; it makes no statement
  about effort, time or code authorship proportions.
- **Line numbers** are approximate and refer to the source tree at the time of writing.

No source file, test, configuration, existing document or generated output was modified to produce this brief; this
file is the only addition.
