# Zoho CRM Duplicate Detection Prototype

This project is being built in phases. It currently provides configuration and
CSV input validation, normalization helpers, candidate pair generation,
role-weighted candidate scoring, candidate classification, and conservative
duplicate-group proposals, versioned JSON/CSV reporting, and a simple
end-to-end CSV pipeline runner, a local human-review screen, and offline
merge preparation and verification. Primary-record selection is never
automatic. The Python package does not call MCP tools itself; see
[Live Zoho CRM integration](#live-zoho-crm-integration).

## Installation (end users)

You use this application with your own Zoho CRM organisation and records. You
provide the CRM data; no sample dataset is needed to install or run it.

Requirements: Python 3.11 or newer, `pip`, and network access to a package
index for the install. Commands are for macOS/Linux and run from the folder
that contains this README (the unpacked package or a clone).

```bash
python3 --version                  # must be 3.11 or newer
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install ".[review]"  # application and review screen
```

On Windows PowerShell, activate with `.venv\Scripts\Activate.ps1`; Windows has
not been tested.

### Run it on your own CRM data

1. Export your Leads from your CRM as CSV, including the record ID column.
2. Copy the configuration template and edit the copy:

   ```bash
   cp config.template.json config.json
   ```

   - Set each column name to match your CSV header exactly, and remove any role
     for which you have no column.
   - `record_id_field` must name the CRM record ID column, so that results can
     be traced to your records.
   - `country_to_region` covers only the US and India. Add your countries, or
     their phone numbers cannot be compared.
3. Run detection and review the results:

   ```bash
   python -m zoho_dedupe.pipeline /path/to/your_leads.csv config.json output/run1 --group
   python -m zoho_dedupe.review --report output/run1
   # open http://127.0.0.1:8501 ; stop with Ctrl+C
   ```

The default limits include 2,000 input records and 2,000 candidate pairs; see
[Resource limits](#resource-limits-fail-closed). Results are proposals, not
confirmed duplicates. Reports are never overwritten.

Your export, `config.json` if it reveals private field names, and everything
under `output/` are your private data. Keep them out of packages and shared
repositories.

### Connect your own CRM (optional)

CSV detection and review need no CRM connection. Retrieving fresh records
through an agent, or a controlled merge, requires your **own authorised Zoho
CRM MCP connection**; see [Live Zoho CRM integration](#live-zoho-crm-integration).

The built-in REST client (`python -m zoho_dedupe.crm`) is for test
organisations only: it refuses to run unless `ZOHO_ENV=test`. Do not set that
for a production organisation; use a CSV export instead.

## Developer setup and testing

Development and testing require this project folder, including `tests/`. Run
these commands from the folder containing `pyproject.toml`; if this project is
inside a larger repository, enter this subfolder first:

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e ".[dev,review]"
python -m pytest
```

The tests are offline and use the synthetic fixtures in `tests/fixtures/`. In a
fresh checkout or copy, tests that inspect local `output/` scripts are skipped. Neither
the tests nor the application needs `sample_data/`.

## Optional demonstration assets

These commands use synthetic data from the source repository. They are optional
and not part of the end-user package.

```bash
# 20-record test fixture (seconds): 7 pairs (4 exact, 1 probable, 2 possible), 5 groups
python -m zoho_dedupe.pipeline tests/fixtures/leads_synthetic.csv \
    config.example.json output/demo_small --group
python -m zoho_dedupe.review --report output/demo_small   # stop with Ctrl+C
```

```bash
python -m zoho_dedupe.evaluation --output output/demo_eval

# CRM snapshot workflow on mocked (synthetic) CRM responses
M=sample_data/mock_crm
python -m zoho_dedupe.merge.crm_snapshot \
    --labels $M/source/review/consolidated_labels.csv \
    --pair-details $M/source/matching_run/pair_details.csv \
    --target-organisation-id 440000000000001 \
    --organisation-response $M/mock_evidence/organization.json \
    --record-reads $M/mock_evidence/record_reads.json \
    --field-metadata $M/mock_evidence/leads_fields.json \
    --related-responses $M/mock_evidence/related_records.json \
    --evidence-kind mocked --output-dir output/demo_mock_snapshot

# dry-run merge request from synthetic fixtures (nothing is sent)
python -m zoho_dedupe.merge \
    --approval tests/fixtures/merge/approval_valid.json \
    --snapshot tests/fixtures/merge/snapshot.json \
    --labels tests/fixtures/merge/consolidated_labels.csv \
    --report-dir output/demo_dry_run
```

A `RuntimeWarning` from `runpy` may appear for `zoho_dedupe.merge` commands;
it does not stop them.

The source distribution contains the application and configuration templates;
`MANIFEST.in` excludes tests and sample data. The full source repository also
includes tests and synthetic fixtures.

## Live Zoho CRM integration

Nothing in this repository gives access to a CRM. To run the live agent-driven
steps (Phase 34B retrieval and controlled merge execution), each user or
developer needs:

- their **own authorised Zoho CRM MCP connection**, configured in their own
  MCP client, outside this application;
- their own organisation and records. Live verification so far used only a test
  organisation, so try these steps there first;
- an MCP client with an agent that can call `ZohoCRM_getOrganization`,
  `ZohoCRM_getRecord`, `ZohoCRM_getFields` and `ZohoCRM_getRelatedRecords`,
  plus `ZohoCRM_mergeRecords` only for a deliberately approved merge.

Never commit MCP URLs, tokens or CRM responses. MCP connections that expose
write tools are not limited to read-only by this package; restrict the
connection's permissions yourself. The optional read-only REST client below is
a separate route that uses your own OAuth credentials.

The package does not collect MCP responses into the evidence files that
`zoho_dedupe.merge.crm_snapshot` reads; your agent must save them in the format
described by its `--help`.

## How matching works

Candidate pairs are proposed only from exact matches after normalization on
configured personal identity fields: email, phone, or a complete configured
given/family name. Company, website, and address comparisons are included as
corroborating evidence on proposed pairs, but never generate pairs by
themselves. Missing values do not match. Non-comparable phone values are
reported with their normalization reason. A different phone value is
descriptive evidence, not a hard conflict.

Candidate evidence is pair-level comparison data only. It has no score,
classification, confidence, or group semantics. Fuzzy candidate strategies
are configurable with `fuzzy_matching.enabled`, `threshold`, and `role_paths`.
They compare only configured personal name roles; the example enables the
complete `name.full` role at a 0.9 threshold. Name-token comparisons account
for matching initials and prefix abbreviations, and candidate evidence records
the normalized values and similarity used. Fuzzy matching is disabled when
the configuration omits this section. No scoring, classification, or grouping
is performed during candidate generation. `score_candidate_pair` separately
applies configured role weights to candidate evidence, reports evidence
coverage and value conflicts, and does not classify candidates.

The score is `100 × weighted agreement points / comparable weight`. Exact
matches contribute 1.0, qualifying fuzzy name matches contribute their
similarity, and different comparable values contribute 0. Missing and
non-comparable evidence is excluded from the denominator. Coverage is
`100 × comparable weight / configured weight`. Nested roles divide their
weight equally across configured leaf paths; a complete name uses `name.full`
once, with name components used only when the full name is incomplete.
Multiple normalized values in a direct role use symmetric overlap, and
unmatched values remain available as conflict evidence.

`classify_candidate_pair` applies centralized, provisional score and coverage
thresholds to scored candidate evidence. Exact classification requires at
least two independent exact personal identity roles; probable classification
requires an exact identity role plus an additional compatible role. Name
components count as one name role, and Phone and Mobile count as one phone
role. Company, website, and address never establish identity by themselves.
Conflicting personal values are retained and can require human review; a
different phone number alone does not block a match. The classification
result preserves the complete score, comparison evidence, conflicts, reasons,
and review indicator. It does not create groups or select records.

`group_classified_pairs` consumes record IDs and existing classification
results only. Exact and probable pairs can form group proposals only when
every cross-pair between the proposed memberships has direct qualifying
identity evidence and no unresolved personal conflict. It does not infer a
transitive match from a chain. Possible and insufficient-evidence pairs remain
separate review links, and records outside proposed groups are returned as
unassigned without being labeled unique. Groups and review links retain their
original pair-level classification results and review indicators. Accepted
groups require human review if any accepted pair requires it. Missing
cross-pair classifications are emitted as explicit unverified review links
and are also listed on the blocked candidate-pair link.

`build_report(dataset, pair_results)` creates a deterministic, versioned
JSON-compatible document directly from existing `ClassificationResult` values.
Grouping is not required. The canonical `pair_results` list retains every
supplied result, including repeated or disagreeing results for the same pair,
with complete scores, coverage, original/normalized values, fuzzy evidence,
conflicts, reasons, and human-review indicators. Review-required relationships
are also exposed as review links; disagreeing results are flagged without
changing the original classifications. Records can participate in multiple
relationships without being assigned to any group, and no transitive
relationships are inferred.

The pair-first schema is version `1.1` and includes `reporting_mode: "pairs"`.
`no_candidate_records` contains records with no supplied candidate relationships,
including their selected source values. In pair-only mode, `unassigned_records`
contains those same records; it does not mean unique. Counts describe only the
supplied candidate results, not every possible pair of dataset records.

To add the existing conservative group proposals, first call
`group_classified_pairs(record_ids, pair_results)`, then
`build_report(dataset, pair_results, grouping=grouping_result)`. This produces
`reporting_mode: "grouped"` while retaining the same canonical pair results.
The supplied grouping must preserve those results and evidence (grouping may
collapse identical repeated results; the canonical list does not).
Grouped mode retains unverified cross-pair links, membership safeguards, and
group-level review reasons. Its `unassigned_records` still means records outside
proposed groups, including records that have candidate relationships;
`no_candidate_records` retains the narrower meaning in both modes.
Pair-only mode does not search for missing cross-pairs or judge group membership.

For compatibility, `build_report(dataset, grouping_result)` and
`build_report(dataset, grouping=grouping_result)` retain their schema `1.0`
output without adding the new pair-first fields.
`report_to_json(report)` serializes that document as stable, human-readable
JSON. `export_csv_report(report, output_directory)` writes six UTF-8 CSV files:
the summary, groups, group members, pair details, review links, and unassigned
records. Nested evidence and source values are JSON-encoded in their CSV cells.
All six filenames and headers are retained for both schemas. Pair-first exports
write each canonical result exactly once in pair details; review links reference
those rows. Rows outside groups use `relationship_type: "pair"` rather than the
legacy `"review_link"` value. Group tables contain headers only when grouping
is off. Unassigned CSV rows follow the mode-specific meaning described above.
The exporter returns the generated paths and leaves unrelated output-directory
files untouched. The current report schema version is exposed as
`REPORT_SCHEMA_VERSION`.

The test fixture in `tests/fixtures/leads_synthetic.csv` is a copy of the
provided 20-row synthetic Leads CSV. Fixture row IDs (`r01` through `r20`) are
generated from data-row order and are not CRM record IDs.

## Configuration and data

Installation is in [Installation (end users)](#installation-end-users); test
commands are in [Developer setup and testing](#developer-setup-and-testing).

`config.example.json` demonstrates the CSV field-role mappings, role weights,
and explicit country-to-region configuration. A fixed phone region can be
selected instead when a dataset is known to contain records from one country.

No CRM credentials or MCP configuration are required for the CSV pipeline.

## Read-only Zoho CRM retrieval (test organisations only)

`zoho_dedupe.crm` is separate from the matching engine and only reads Leads
with `GET /crm/v8/Leads` (no create, update, delete, or merge calls). It
requests exactly the fields in the config's field roles, returns a standard
`Dataset`, and keeps the original CRM `id` strings as `record_id`. Leads with
none of the configured fields populated are skipped and listed in
`LeadsFetchResult.skipped_record_ids`. Pagination uses `page=1..10` with
`per_page=200` (the first 2,000 records, per the Zoho docs) and never sends a
`page_token`. It stops at the requested limit or on an empty page, aborts on a
repeated record or page token, and is hard-capped at 10 requests. `limit` must
be an integer from 1 to 2000. Only `GET /crm/v8/Leads` and the OAuth token
refresh can pass the transport guard. 429/5xx responses are retried with
bounded back-off, and server error text is length-limited and sanitised.

Authentication is a Self Client refresh token. The permission is fixed when the
grant is created in the Zoho API console. The grant must be **exactly**
`ZohoCRM.modules.leads.read` (read-only, Leads only). The code reads the `scope`
in every token response and aborts before any CRM request if it is missing or
is anything else, including `ZohoCRM.modules.READ`, any write, update, delete or
`ALL` scope, or additional scopes. The comparison is exact and case-sensitive;
a generic `.read` suffix is not accepted. The validated scope is returned as
`LeadsFetchResult.granted_scope`. Credentials come only from environment
variables and must never be committed:

```bash
export ZOHO_ENV=test            # required guard: confirms a test organisation
export ZOHO_DC=com              # your data centre: com, eu, in, com.au or com.cn
export ZOHO_CLIENT_ID=...
export ZOHO_CLIENT_SECRET=...
export ZOHO_REFRESH_TOKEN=...
```

Each data centre has one explicitly approved API host (for example
`www.zohoapis.in` for `in`). The `api_domain` in the token response is parsed
and must be a bare `https://` origin whose host exactly equals that approved
host. Otherwise (missing, malformed, or different) the run aborts after the
token request and before any CRM request. The returned host is only compared
with the approved host and is never used to build URLs, and
`service_api_domains` is never consulted. For the production data centres the
approved host equals Zoho's documented `api_domain`.

An environment whose approved API host is unset fails closed before any
request. `LeadsFetchResult.api_host` reports the host requests were sent to and
`token_api_domain_host` the host named by the token.

### Developer configuration

End users and external developers use one of the five public data centres above
and need no other endpoint configuration. Developers use the same OAuth
variables with their own test organisation. Tests are offline and need none.

### Zoho-internal connection configuration

This section applies only to Zoho staff who have access to an internal,
non-production environment. No internal endpoint ships with this project, and
there is no default or fallback. Get the real values from your internal
documentation.

1. Create a JSON file outside version control (`private/` is ignored), for
   example `private/zoho_dc_local.json`. The hosts below are placeholders:

   ```json
   {
     "name": "local",
     "api_host": "crm.internal.example",
     "accounts_host": "accounts.internal.example",
     "extra_api_domain_hosts": ["api.internal.example"]
   }
   ```

2. Make it readable only by you and select it explicitly:

   ```bash
   chmod 600 private/zoho_dc_local.json
   export ZOHO_DC_FILE="$PWD/private/zoho_dc_local.json"
   export ZOHO_DC=local
   ```

`extra_api_domain_hosts` is optional. It lists further hosts that the token
response may name; they are never sent requests. The file is refused unless:

- `ZOHO_DC_FILE` is an absolute path to a regular file, not a link, that you
  own with no group or other access (ownership and mode are checked on POSIX
  systems only);
- it has only the keys above and `name` is `local`, so it cannot override a
  public data centre;
- every host is a bare DNS name outside the public Zoho domains, and all share
  one parent domain.

Before every request, including the token request, the host must resolve only
to private addresses, so connect to the internal network (for example by VPN)
first. This check happens before the connection is made and does not pin the
address. Anyone who can change your environment variables and this file can
choose where credentials go, so protect both.

The same file is used by `--data-center local` in the dry-run URL preview and by
`python -m zoho_dedupe.live_preflight`. The latter is **internal only**, has no
default data centre (`--data-center` is required except with
`--verify-existing`) and also needs earlier-phase files under `output/`.

```python
from zoho_dedupe.config import load_config
from zoho_dedupe.crm import fetch_leads_dataset

result = fetch_leads_dataset(load_config("config.example.json"), limit=20)
dataset = result.dataset  # pass to the existing engine stages
```


Run the end-to-end pipeline with an input CSV, a compatible configuration,
and a new or existing output directory:

```bash
python -m zoho_dedupe.pipeline input.csv config.json output-directory
```

The runner now defaults to pair-first reporting without executing grouping.
For group proposals and cross-pair diagnostics, opt in explicitly:

```bash
python -m zoho_dedupe.pipeline input.csv config.json output-directory --group
```

The equivalent Python API is
`run_pipeline(input_csv, config_path, output_directory, include_grouping=True)`.
Both modes produce schema `1.1`; existing consumers expecting the runner's old
schema `1.0`, group-first structure, or grouped counts must account for this
change. The legacy report-builder API remains available as described above.

The runner prints per-stage timings and report locations; timings are not
included in the deterministic JSON/CSV report files. It refuses to overwrite
existing report filenames. Report files contain Lead data, so they are created
with owner-only permissions (`0600`; a newly created output directory is
`0700`; an existing directory keeps its mode) and symlinks at the target path
are refused. In the CSV exports, text cells whose first non-blank character is
`=`, `+`, `-` or `@` are prefixed with a single quote so spreadsheet programs
show them as text instead of running them as formulas; JSON reports and the
in-memory engine keep the original values. `config.example.json` and
`config.template.json` demonstrate different CSV header conventions; copy and
adapt the template for your own data.

## Local human-review screen (review only; no merge)

`zoho_dedupe.review` replaces spreadsheet review with a Streamlit screen served on `127.0.0.1`. It reads one
finished matching run and records human duplicate decisions. It never contacts the CRM, builds no merge request,
and has no master/child selection, merge approval or execution; a duplicate decision is not a merge approval. The
matching, classification, grouping, merge and CRM code are unchanged.

```bash
python -m pip install -e ".[review]"          # adds Streamlit (and its pandas/numpy dependencies)
python -m zoho_dedupe.review --report output/my_run     # [--output DIR] [--port 8501]
# then open http://127.0.0.1:8501
```

* **Input:** the pipeline's report directory. `pair_details.csv`, `groups.csv`, `group_members.csv` and
  `review_links.csv` are required (pair IDs such as `pair-result-000001` exist only in the CSVs); `report.json` is
  optional and, when present, must agree with the CSVs on the number of pairs. The directory is only read. A missing
  file, missing column, malformed JSON cell, unknown classification, duplicate pair ID or inconsistent group/link
  reference stops the start-up with a message that does not echo record values.
* **List:** pair ID, both record IDs, classification, score, coverage, whether the engine requires review, review
  state (Unreviewed / Reviewed / Deferred), the existing human decision (an unreviewed pair shows
  `— (not reviewed)`, never `NOT_DUPLICATE`), conflict indicator and group. Filters (classification, review state,
  has conflicts) narrow the list; the heading always states "showing X of N".
* **Detail:** report evidence per role with colour-and-text markers (exact, fuzzy with similarity, different,
  missing, not comparable), original and normalised values on both sides, conflicts (unresolved ones flagged),
  score breakdown, classification reasons, and the group and review-link context. Only fields present in the
  report are shown: pair-only reports carry just the compared fields, and full record values appear only for
  records listed as group members. `review_links.csv` holds record IDs and review metadata but **no URLs**, so the
  screen does not link to the CRM; open the records in your CRM by ID.
* **Decisions:** `DUPLICATE`, `NOT_DUPLICATE`, `DEFER`, saved only with the explicit *Save decision* button. A
  reviewer identifier is required (self-declared text, not authenticated); the comment is optional; the time is
  recorded automatically (UTC). A group is never approved by labelling one of its pairs.
* **Storage:** `review_events.jsonl` in a run-specific private directory (default `output/review_<run
  fingerprint>`, never inside the report directory). Append-only and hash-chained: changing a decision appends an
  event that supersedes the previous one, and the history is shown when the pair is reopened. The file is bound to
  the report set, so it cannot be applied to another run. It holds IDs, the engine's classification and score and
  the reviewer text, not record values.
* **Export:** *Export labels (new file)* writes `consolidated_labels_<UTC>.csv` with the existing columns
  (`pair_id,left_record_id,right_record_id,engine_classification,engine_score,human_decision,label_source,
  reviewer_comments`, plus `owner_override`, `reviewer_id`, `decided_at`, `review_event_seq`), using
  `label_source=local_review_ui`, and only the current `DUPLICATE`/`NOT_DUPLICATE` decisions. `DEFER` never creates a
  label and withdraws an earlier label for that pair from later exports. Each export is read back with the existing
  `load_labels` before it is accepted, is never overwritten, and exports are refused if two pair IDs compare the
  same two records with conflicting decisions. Note the label schema's column names are `engine_score` and
  `reviewer_comments`.

Limitations: one local user, no authentication or concurrent-reviewer coordination, and tail truncation of the
journal is not detectable (the hash chain detects edits and reordering). The screen refuses to run unless
Streamlit's `server.address` is a loopback address, so start it with `python -m zoho_dedupe.review`.

## Accuracy evaluation (synthetic, offline)

`python -m zoho_dedupe.evaluation [--output DIR]` evaluates the unmodified
engine, default thresholds and `config.example.json` against a hand-labelled
synthetic dataset (`tests/fixtures/accuracy_eval_leads.csv`, 80 records, 25
genuine duplicate pairs among 3,160 pairs). Ground truth is the entity ID per
record in `tests/fixtures/accuracy_eval_labels.json`; it was authored before any
engine run and is never derived from engine output. A pair is predicted to be a
duplicate at the primary operating point when it is classified EXACT or
PROBABLE; EXACT-only and review-inclusive (adding POSSIBLE) are also reported.
`tests/fixtures/accuracy_eval_baseline.json` records current behaviour so any
engine change shows up as an explicit, reviewable difference. It is a
characterisation, not a quality target.

Current results (14 TP, 0 FP, 11 FN at the primary point): precision 1.00,
recall 0.56, F1 0.72; candidate-generation recall 0.92 (23 of 25). Including
POSSIBLE raises recall to 0.92 but lowers precision to 0.59 (16 false
positives, all common-name, shared-phone or shared-mailbox collisions plus one
name-only pair). Fuzzy name matching added three true candidates, upgraded one
true duplicate to EXACT, and produced no false positives. The two duplicates
that were never proposed (Katherine/Catherine at similarity 0.889, and
Elizabeth/Liz) need nickname handling or a different name comparison.
INSUFFICIENT_EVIDENCE never occurs: with the configured weights every candidate
already meets the 30% minimum coverage.

## Resource limits (fail closed)

Candidate generation is protected by optional, configurable limits in a `resource_limits` section of the
configuration. Configurations without the section use these defaults:

| Limit | Default | Applies to |
|---|---|---|
| `max_input_records` | 2000 | number of input records |
| `max_fuzzy_comparisons` | 2000000 | record pairs compared by fuzzy name matching, n(n-1)/2 (0 when fuzzy matching is off) |
| `max_bucket_size` | 50 | records sharing one normalised e-mail, phone or full-name value |
| `max_candidate_pairs` | 2000 | distinct candidate pairs (a pair found by several strategies counts once) |
| `max_fuzzy_name_length` | 256 | characters in each normalised name value fuzzy matching compares (other fields are not measured) |

All values must be positive integers; unknown keys are rejected. Before any pair is generated, a preflight
(`zoho_dedupe.workload`) counts records, fuzzy comparisons, name lengths and exact-match bucket sizes using the
same normalised identity extractors as candidate generation, without creating pairs. The pair limit is also
enforced on the distinct pairs while they are collected, before candidate objects are built.

When any limit is exceeded the analysis **aborts** with `ResourceLimitError`: nothing is skipped, truncated or
classified as unique, no reports or review queues are written (the output directory is not created), the pipeline,
CRM and evaluation commands exit with code **3**, and the message names the limit and the observed count only (never
record values or IDs). A limit abort is therefore always distinguishable from a completed analysis. There is no
partial-result mode. Raise a limit only after reviewing why the data exceeds it.

Limitations: fuzzy matching is still all-pairs, so time grows with the square of the record count (about 4 minutes
at 2,000 records on the development machine); the pairs a strategy proposes are collected before the pair limit is
checked, so peak memory before an abort is bounded by the other limits rather than by `max_candidate_pairs`; and the
report size per pair is unchanged.

## Configuration schemas (v1 and v2)

`schema_version: 1` is the original Leads format (`config.example.json`) and is unchanged. Two things are now
enforced: role names under `field_roles` must be one of `name`, `email`, `phone`, `company`, `website`, `address`
(an unrecognised or misspelt role name is rejected instead of being silently ignored), and the key set is frozen, so
v1 has no `thresholds` or `csv` section.

`schema_version: 2` (see `tests/fixtures/module_configs/` for synthetic Leads, Contacts, Accounts and custom-module
examples) describes one module:

```json
{
  "schema_version": 2,
  "module": {"api_name": "Leads", "label": "synthetic_leads", "record_id_field": null, "csv_row_id_prefix": "r"},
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

- Role identifiers are free-form (`^[A-Za-z][A-Za-z0-9_]*$`), but every role must declare a supported `type`:
  `person_name`, `email`, `phone`, `organisation_name`, `website`, `address`, `identifier` or `text`. Unknown types,
  unknown keys, fields shared between roles, weights that do not sum to 100, strategy flags a type cannot support
  (`identity`/`exact_candidate` on `address` or `text`, `fuzzy` on anything but `person_name`) and invalid
  `phone_region` blocks are all rejected; nothing falls back to a default. `phone_region` is required when a `phone`
  role exists and rejected otherwise.
- `csv.column_map` maps a configured field name (or the record-ID field) to the header used in the CSV file. Records
  still use the configured names, so matching is unaffected; with no map the CSV is read exactly as before. It
  applies to CSV input only. Zoho CRM retrieval always uses the configured API names.
- `thresholds` overrides any of `exact_score`, `exact_coverage`, `exact_min_identity_roles`, `probable_score`,
  `probable_coverage`, `minimum_coverage`. Omitted values keep today's defaults. Scores and coverages are numbers from
  0 to 100 with `minimum_coverage <= probable_coverage <= exact_coverage` and `probable_score <= exact_score`.

**Current engine support.** The matching engine itself is unchanged and still knows only the six standard Leads roles.
A v2 file is therefore *validated* in full but only *runs* when its roles are exactly those (`name`, `email`, `phone`,
`company`, `website`, `address`, with their standard types and strategy behaviour). Contacts, Accounts and custom
modules validate but fail with `UnsupportedByEngineError` ("needs the role-type engine") until that engine exists;
use `zoho_dedupe.module_config.load_module_config` to validate such a file without running it. The `tests/test_golden_leads.py`
characterisation tests pin the Leads candidate pairs, scores, classifications, groups and report bytes for the legacy
and the v2 front-end.

## Merge preparation (dry run only)

`zoho_dedupe.merge` prepares, but never sends, a Zoho CRM v8 Find and Merge
request (`POST /crm/v8/{module}/{masterRecordId}/actions/merge`). It makes no
network calls, uses no credentials and does not touch the CRM request guard,
which still allows only `GET /crm/v8/Leads` and the OAuth token POST.

```
python -m zoho_dedupe.merge --approval approval.json --snapshot snapshot.json \
    [--labels output/phase20_consolidated_labels/consolidated_labels.csv] \
    [--report-dir output/phase21_merge_dry_run] [--data-center in] [--redact-values]
```

The `output/phase…` paths in this section are local files that are not part of
the repository. In a fresh clone, pass `--labels` with your own review export
(the default path will not exist).

- Only pairs labelled `DUPLICATE` are accepted. Labels and label sources
  (`owner_attested_bulk_confirmation`, `simulated_owner_instruction`) are never
  authorisation: an explicit approval object (`approved: true`, `approved_by`,
  timezone-aware `approved_at`) and an explicitly selected master are required.
- Exactly one child per request; the master is never inferred from record order
  or score. Fields to replace must be listed in `replace_fields`; otherwise the
  master's values are kept.
- The request is validated against the published `find_and_merge.yaml`
  (zoho/crm-oas, commit and hash recorded in `merge/spec.py`). Exit codes: 0
  valid, 2 rejected, 1 input error.
- Reports are written privately (directory 0700, files 0600) and never
  overwrite existing files. Values are masked on the terminal.
- A future merge POST needs `ZohoCRM.modules.<module>.WRITE` or `.ALL`; the
  status GET needs `.READ` or `.ALL`. These alternatives come from the current
  operation documentation, which supersedes the stale `CREATE` POST scope in
  the embedded OAS. This package never requests or grants scopes. The existing
  read-only CRM request guard remains unchanged.
- Limitations: Cases/Campaigns scopes are not given by the spec, custom modules
  are unsupported, previews use stored snapshots, and preconditions (locked
  records, closed deals, more than 1,000 related records) cannot be verified
  offline. Execution preflight checks only Notes, Attachments, Tasks, Events
  and Calls. It cannot establish full related-list coverage, so its separate
  coverage check is `INCOMPLETE` and blocks the operation.

### From a reviewed duplicate label to a dry-run merge request

`zoho_dedupe.merge.approval_csv` connects the consolidated human-review labels
to the dry run above. It reuses `load_labels`, `load_snapshots`, `prepare_merge`
and `run_dry_run` unchanged and does not change the approval JSON format. It is
offline: no HTTP request is made, no credentials are read, no CRM record is
changed and no merge is executed. Only the **Leads** module is supported.

**Workflow**

1. Detection and human review produce `consolidated_labels.csv` (one decision
   per pair: `DUPLICATE`, `NOT_DUPLICATE`, `INSUFFICIENT_INFORMATION`).
2. `template` writes an approval CSV with one row per `DUPLICATE` pair. Every
   reviewer column is blank: nothing is selected, filled in or approved.
3. A reviewer completes **one** row.
4. `convert` turns that row into the existing approval JSON (or `prepare` does
   this and the next step in one command).
5. The unchanged dry run validates the request against the embedded
   specification and writes the dry-run report.

```
# 1. blank template (optionally only some pairs: --pair-id ID, repeatable)
python -m zoho_dedupe.merge.approval_csv template \
    --labels output/phase20_consolidated_labels/consolidated_labels.csv \
    --output reviews/merge_approval.csv

# 2. one completed row -> the existing approval JSON
python -m zoho_dedupe.merge.approval_csv convert \
    --approval-csv reviews/merge_approval_completed.csv --snapshot snapshot.json \
    --output reviews/approval.json

# 3. convert + validate + build the request + dry-run report
python -m zoho_dedupe.merge.approval_csv prepare \
    --approval-csv reviews/merge_approval_completed.csv --snapshot snapshot.json \
    [--report-dir output/phase21_merge_dry_run] [--data-center in] [--redact-values]
```

The existing `python -m zoho_dedupe.merge --approval reviews/approval.json ...`
accepts the JSON written by `convert` unchanged. Exit codes: 0 valid, 2 rejected
(every problem is listed), 1 input error. Output files are private (directories
0700, files 0600) and are never overwritten.

**Approval CSV columns.** The first six are copied from the label and must not be
edited; they keep the provenance of the duplicate decision visible. The rest are
filled by the reviewer.

| Column | Filled by | Meaning |
|---|---|---|
| `pair_id`, `left_record_id`, `right_record_id` | template | The labelled pair, exactly as in the labels |
| `label_source`, `engine_classification`, `engine_score` | template | Provenance of the label and the engine's original output. They are context, **never authorisation** |
| `master_record_id` | reviewer | The record that is kept. Must be the left or the right record. Never inferred from creation time, order or score |
| `child_record_id` | reviewer | The *other* record; a real merge would delete it. Never inferred |
| `replace_fields` | reviewer | Zoho field API names whose values are taken **from the child**, separated by `;`, for example `Company;Website`. Names contain only letters, digits and `_`, so `;` is unambiguous. Must not be empty. Fields not listed keep the master's value |
| `approved` | reviewer | `true` approves this row; `false` or blank does not. Any other value is rejected |
| `approved_by` | reviewer | Who approved |
| `approved_at` | reviewer | ISO-8601 time **with a time zone**, for example `2026-12-20T16:30:00+05:30` |
| `duplicate_confirmed` | reviewer | `true`: the reviewer personally confirms the two records are the same entity. Required |
| `acknowledge_empty_child_fields` | reviewer | Fields from `replace_fields` whose child value is empty and which the reviewer accepts replacing anyway (this may clear the master's value). Without this a selection of an empty child field is rejected |

Spreadsheet tips: set the record-ID columns to *Text* (long numeric IDs are
otherwise rewritten, and the IDs are then rejected because they no longer match
the label), and type `approved_at` as plain text. Cells are read as plain
strings and whitespace around them is ignored.

**Checks.** `convert` and `prepare` require exactly one row with
`approved=true`. They reject a pair without a `DUPLICATE` label, left/right IDs
that differ from the label, a master or child outside the pair or identical, a
missing or untimed approval, empty or duplicated or malformed field names, fields
missing from the snapshot, and empty child values that are not acknowledged. The
last group of rules is the unchanged `prepare_merge`. The snapshot must be a JSON
snapshot or a `pair_details.csv` report. A review queue or labels CSV is refused
because it does not hold full record values.

**What the dry-run report confirms.** `executed: false`, `network_calls: 0`,
`crm_modified: false`, `credentials_used: false`. For one pair it records the
validated endpoint and body, a field-by-field preview (values replaced from the
child and values kept from the master, taken from the stored snapshot), the label
source with a warning that it is not authorisation, the approver, the OAuth
scopes a future live merge would need, and the preconditions that cannot be
checked offline. For example, `POST /crm/v8/Leads/{master}/actions/merge` with
`{"merge": [{"data": [{"id": "{child}", "_fields": [{"api_name": "Company"}]}]}]}`.

**Not implemented.** Executing a merge (no HTTP client, token scope or guard
path exists, and the read-only CRM guard still blocks every merge request).
Merging groups of three or more records (one pair, one master and one child per
run; a group needs a separate design). Modules other than Leads. Automatic
selection of the master, of the fields, or of conflict resolutions. A fresh
re-read of both records before a merge, and whether the merge scope or the
omitted-`_fields` behaviour is accepted by Zoho, are unverified.

### Bulk dry-run manifest for independently approved pairs

`zoho_dedupe.merge.bulk_plan` prepares **many** independently approved Lead
merges in one sealed planning artefact. It is offline and planning only: it makes
no HTTP request, reads no credentials, invokes no MCP tool, changes no record and
never executes a merge. It reuses `load_labels`, `load_snapshots`,
`build_approval` (which calls `prepare_merge`) and `run_dry_run` unchanged, once
per approved row, and copies the MCP arguments from the resulting plan. There is
no second request builder.

**Scope of this release.** Leads only. One master and one child per operation, one
operation per plan. Duplicate components are built from `DUPLICATE` labels and
must be **exactly two records**: groups of three or more, chains with missing or
non-`DUPLICATE` cross-pair decisions, and pairs whose record pair carries
conflicting decisions are blocked. A record may take part in at most one
operation and a pair may appear in only one approved row.

```
# 1. blank template: independent DUPLICATE pairs only (the same columns and
#    meaning as the approval CSV above; nothing selected, nothing approved)
python -m zoho_dedupe.merge.bulk_plan template \
    --labels output/phase20_consolidated_labels/consolidated_labels.csv \
    --output reviews/bulk_approval.csv [--include-group-pairs]

# 2. reviewers complete one row per pair they approve (master, child,
#    replace_fields, duplicate_confirmed, approved, approved_by, approved_at)

# 3. plan every approved row and write the sealed manifest (read-only, 0400)
python -m zoho_dedupe.merge.bulk_plan plan \
    --labels ... --approval-csv reviews/bulk_approval_completed.csv \
    --pair-details output/run/pair_details.csv \
    --target-org 123456789 --runtime-org 123456789 \
    --snapshot snapshot.json --output reviews/bulk/manifest.json

# 4. re-check the seal and the invariants at any time
python -m zoho_dedupe.merge.bulk_plan verify --manifest reviews/bulk/manifest.json
```

The template lists every excluded `DUPLICATE` pair and the reason on the terminal
(`--include-group-pairs` lists them anyway; the planner then blocks them). Rows
with `approved` blank or `false` are not planned and are listed under
`not_approved_rows`. Every row with `approved=true` (or an invalid `approved`
value) becomes an operation: either `PLANNED` or `BLOCKED` with its
`validation_issues`. Nothing is dropped silently, and a blocked row never changes
another operation's plan. `plan` exits 0 when every operation is planned, 2 when
any is blocked (the manifest is still written), 1 on an input error. It refuses
more than `MAX_BULK_OPERATIONS` (200) approved rows, and it never overwrites a
file.

Labels and engine results are context, never authorisation: only the reviewer's
completed row approves a merge. The manifest keeps the label source and marks
`owner_attested_bulk_confirmation` and `simulated_owner_instruction` as
`NOT_INDEPENDENTLY_VERIFIED`; `local_review_ui` is marked as
`SELF_DECLARED_REVIEWER_NOT_AUTHENTICATED`. The row's provenance columns must
equal the label's own values (`PROVENANCE_MISMATCH` otherwise).

When `--pair-details` is supplied, every pair ID and CRM record pair is checked
against the matching run and engine classification/score values must agree. An
explicit `--target-org` must be a numeric organisation ID and, when runtime
verification is supplied with `--runtime-org`, must match it. Runtime mismatches
are sealed as planning failures rather than inferred or corrected.

**Manifest** (`manifest_version` 1, `mode: DRY_RUN_MANIFEST`, `executed: false`,
`network_calls: 0`, `crm_modified: false`, `credentials_used: false`,
`mcp_invoked: false`):

| Key | Content |
|---|---|
| `created_at`, `sources` | Creation time and the file name and SHA-256 of the labels, approval CSV and snapshot (no paths) |
| `summary` | Row, operation, planned, blocked counts and the issue codes |
| `operations[]` | `operation_id`, `sequence`, `pair_id`, `master_record_id`, `child_record_id`, `replace_fields`, `approval` (reviewer, time, label provenance), `snapshot_fingerprint`, `mcp_tool`, `mcp_arguments`, `request_sha256`, `dry_run`, `planning_status`, `validation_issues` |
| `not_approved_rows`, `future_execution_requirements`, `notes` | What was not planned and what a later stage must do |
| `manifest_sha256` | SHA-256 of the canonical JSON of everything else |

A `PLANNED` operation carries exactly the arguments of the verified
`ZohoCRM_mergeRecords` input schema: `path_variables.module`,
`path_variables.masterRecordId` and `body.merge` with one child and its `_fields`.
Never `query_params` (`feature`), `master_record_fields` or `_data`. A `BLOCKED`
operation has no MCP tool, arguments, hash or fingerprint and must never be
executed. `request_sha256` is the SHA-256 of the canonical (sorted keys, compact)
JSON of `mcp_arguments`; `snapshot_fingerprint` is the same hash over the stored
values of the two records. Re-running with the same inputs and `--created-at`
gives a byte-identical manifest. `verify` (and `load_manifest`) fail if any value,
status or hash was changed, if the manifest claims to be executed, or if an
operation's arguments leave the supported shape. The manifest holds no values of
the records, no credentials, no tokens and no MCP URLs.

**Implemented.** Bulk template, per-row planning and blocking, group, conflict and
record-sharing checks, the sealed manifest and its verification.

### Phase 34B: prepare fresh CRM evidence (read-only)

`zoho_dedupe.merge.crm_snapshot` validates the Phase 34A review CSV against its
original `pair_details.csv`, then validates supplied **read-only MCP results**
before writing a private snapshot and a blank merge-approval template. The
Python package makes no CRM network calls. The connected MCP tool calls must be
performed separately, in this order:

1. Call `ZohoCRM_getOrganization` through your authorised Zoho CRM MCP
   connection and compare the returned numeric `id` with the explicit target organisation ID. Stop on a
   missing or different ID; do not make record calls.
2. For each eligible independent pair, call `ZohoCRM_getRecord` separately for
   each reviewed Lead ID using `module: Leads`. Do not search by name, email or
   phone. Also call `ZohoCRM_getFields` for Leads, requesting update permissions.
3. Call `ZohoCRM_getRelatedRecords` for each record and each of Notes,
   Attachments, Tasks, Events and Calls. Follow pagination to a terminal page.
   These five lists are the current Phase 2 requirements; this does not assert
   that all Lead relationships have been examined.
4. Save the raw tool envelopes in the evidence JSON shapes below, then run the
   offline validator. A mismatch or missing organisation ID exits before it
   opens the record-read, metadata or related-list evidence files.

```
python -m zoho_dedupe.merge.crm_snapshot \
    --labels output/review/consolidated_labels.csv \
    --pair-details output/matching_run/pair_details.csv \
    --target-organisation-id 123456789 \
    --organisation-response evidence/organization.json \
    --record-reads evidence/record_reads.json \
    --field-metadata evidence/leads_fields.json \
    --related-responses evidence/related_records.json \
    --evidence-kind mcp \
    [--approval-csv reviews/completed_approval.csv] \
    --output-dir private/phase34b
```

Use `--evidence-kind mocked` for synthetic or test responses. The report records
this distinction. `mcp` is an operator assertion that these supplied responses
were collected through the connected MCP server; the offline package cannot
authenticate their origin.

`record_reads.json` is `{"records": {"<CRM_ID>": {"organisation_id":
"<TARGET_ID>", "module": "Leads", "response": <raw ZohoCRM_getRecord result>}}}`.
The field metadata wrapper is `{"organisation_id": "<TARGET_ID>", "module":
"Leads", "response": <raw ZohoCRM_getFields result>}`. The related-list wrapper
is `{"organisation_id": "<TARGET_ID>", "module": "Leads", "records":
{"<CRM_ID>": {"Notes": [<raw page>, ...], ...}}}`. Each response must be
collected from the same verified MCP connection; wrapper IDs are caller-supplied
bindings, not cryptographic signatures. Keep CRM responses out of source report
folders.
The output directory must be separate from the source report directory and
private (`0700`); output files are exclusive, private (`0600`) and never
overwritten. The snapshot is exactly `{"records": {record_id: {field: value}}}`
and is round-tripped through the existing `load_snapshots()` loader.

Only `DUPLICATE` labels that form independent two-record pairs proceed.
Conflicting labels, groups, repeated CRM record assignments, missing/incomplete
reads, changed evidence, new personal conflicts, unverified metadata and
incomplete related-list pagination block a pair. The report retains label
provenance; `local_review_ui` reviewer IDs are self-declared and unauthenticated.
Historical simulated Phase 20 labels are not treated as independently verified
approvals. A supplied approval CSV is used only to identify proposed replacement
fields for metadata validation; its master, child and approval values are never
copied into the output template. Every generated reviewer field remains blank,
and a duplicate label is not merge authorisation.

The JSON report contains counts, field names and reasons, not full CRM values.
It states the organisation verification result, missing records, changed
identity fields, current metadata failures, related-list results, snapshot hash
and output paths. Changed identity evidence requires renewed human review.
Records are retrieved and snapshots are prepared only for exact ID reads in the
verified organisation. This phase does not prepare or execute a merge and does
not make any create, update, delete or merge call.

**Validation limitation.** Automated tests use mocked MCP responses and
synthetic CSVs. The maintainer has also run this once with live read-only
evidence for a single test pair; that evidence is private and not in the
repository, so verify it against your own test organisation.

**Execution boundary.** The offline package validates fresh reads, explicit
master/child and field selections, the sealed manifest, preflight, confirmation,
the append-only journal, merge-result evidence and post-merge verification. It
does not call MCP or execute any CRM operation. The Copilot agent performs CRM
reads and, only after the controlled runbook gates are met, the single merge
call through MCP. No automatic retry or unattended merge is supported.
Synchronous `SUCCESS` still needs post-merge verification. `SCHEDULED` stores
the job ID only as status-read evidence: `RUNNING` and `SCHEDULED` remain
pending; `COMPLETED` still requires post-merge verification; `FAILURE` is
recorded as `FAILED_JOB`; unknown or malformed status results are unresolved.
No job ID alone proves success.

The current preflight deliberately blocks operations because the available
related-record reads cover only Notes, Attachments, Tasks, Events and Calls,
not every possible related list. Zoho documents that a child with more than
1,000 related records in any related list schedules the merge. Until complete
coverage can be established, the five-list result is not sufficient for a
controlled merge. Groups of three or more records, two children per operation,
other modules, automatic master or field selection, and unattended execution
remain unsupported.

Official operation references: [Merge Records API](https://www.zoho.com/crm/developer/docs/api/v8/merge-records.html)
and [Get Records Merge Status API](https://www.zoho.com/crm/developer/docs/api/v8/get-merge-status.html).

### Controlled execution support (journal, MCP result adapter, verification)

Phase 2 adds the offline infrastructure for processing a sealed bulk manifest **one
operation at a time**. It is local only: the package makes no HTTP request, calls no
MCP tool and never invokes a merge. The Copilot agent performs every CRM read and the
single `ZohoCRM_mergeRecords` call through the connected Zoho CRM MCP server; the
package validates, decides and records. See
[MERGE_EXECUTION_RUNBOOK.md](MERGE_EXECUTION_RUNBOOK.md) for the agent procedure and
for recovery.

| Module | Role |
|---|---|
| `merge/execution_journal.py` | Append-only JSONL journal and the per-operation state machine |
| `merge/mcp_results.py` | Classifies MCP results: tool call versus what Zoho confirmed |
| `merge/execution_checks.py` | Preflight and post-merge verification decisions from evidence the agent saves |
| `merge/execution_cli.py` | `init status preflight preview confirm begin record-response record-job-status verify recover cancel skip` |

**Journal.** One journal per manifest, bound to `manifest_sha256` and to every
operation's `request_sha256`; a journal or event for a different manifest or request
is rejected. Each event has a sequence number and the SHA-256 of the previous event,
so edited, removed or reordered lines are detected, and the whole history is replayed
and validated under an exclusive lock before every append (pass the printed `head` as
`--expected-head` to also detect removed final events). It is created 0600 in a 0700
directory, never overwritten, opened without following symlinks and refused if its
mode is looser. Only short whitelisted audit fields are stored: no record contents,
credentials, tokens or MCP URLs.

States: `PLANNED`, `BLOCKED`, `PREFLIGHT_PASSED`, `PREFLIGHT_FAILED`,
`AWAITING_CONFIRMATION`, `CONFIRMED`, `CANCELLED`, `INVOKING`, `UNCERTAIN`,
`SCHEDULED`, `SUCCEEDED_VERIFIED`, `FAILED_REJECTED`, `FAILED_JOB`, `SKIPPED`.

```
PLANNED -> PREFLIGHT_PASSED -> AWAITING_CONFIRMATION -> CONFIRMED -> INVOKING -> SUCCEEDED_VERIFIED
              |  ^ (re-run)                                             |-> FAILED_REJECTED
              v                                                         |-> UNCERTAIN -> SUCCEEDED_VERIFIED (conclusive reads) | SKIPPED
        PREFLIGHT_FAILED                                                '-> SCHEDULED -> RUNNING/SCHEDULED -> COMPLETED -> SUCCEEDED_VERIFIED | UNCERTAIN
                                                                          \-> FAILURE -> FAILED_JOB -> SKIPPED
```

`INVOKING` is entered only from `CONFIRMED`, only once per operation, and is written
and flushed to disk **before** the tool may be called. An operation found in
`INVOKING` is recovered as `UNCERTAIN` (`recover`) and is never invoked again; no
transition leads back to `INVOKING` and no retry exists. A preflight is the only
re-entry point before invocation (a stale preflight or confirmation is repeated, which
voids the earlier confirmation). The preflight reads must be at most 600 seconds old
when the confirmation is recorded and the invocation must follow within 300 seconds.
No operation may begin while another is `INVOKING`, `UNCERTAIN`, `SCHEDULED` or
`FAILED_JOB`.

**MCP result classification.** `status: success` with `data.merge[0].code: SUCCESS` and the
planned master ID (the shape captured in Phase 27) is `MERGE_SUCCEEDED`; an outer
`success` alone proves nothing. A documented Zoho error body returned with
`status: failure` is `MERGE_REJECTED`. A documented scheduled response with a valid
job ID is `MERGE_SCHEDULED`, never completion. Use the documented status GET and
`record-job-status` to append status evidence. Uppercase `RUNNING` and `SCHEDULED`
remain pending; `COMPLETED` permits only the existing post-merge verification;
`FAILURE` enters the distinct `FAILED_JOB` state. Missing IDs, mismatched IDs,
unknown status values and malformed results fail closed to `UNCERTAIN`. The merge
POST is never invoked again because a status read fails.

**Preflight and verification.** The agent supplies raw read results; the package
decides with named checks that are `PASS`, `FAIL` or `INCOMPLETE`, and anything but a
complete set of passes blocks the operation. Preflight checks the master and child
exist, that their current values reproduce the manifest's `snapshot_fingerprint` (same
canonical rule as planning; `Modified_Time` alone is never trusted), that every
selected field exists, is writable and is not a file or image field, that neither
record is locked or in an approval, review or other process, that Notes, Attachments,
Tasks, Events and Calls were checked, and that the target organisation was attested.
A separate `related_list_coverage` check reports `INCOMPLETE` because those five
lists do not establish exhaustive coverage; this blocks the operation until a
supported method establishes full coverage. Verification
(after the merge) requires the master with the child's planned values for the copied
fields, its other snapshot values unchanged, and the child absent, with reads taken
after the invocation. A success response without conclusive verification is
`UNCERTAIN`. Decisions and journal entries name fields and IDs, never values.

**Not implemented.** Executing a merge from Python (the agent performs any actual
operation through MCP), automatic or unattended processing, automatic retries,
direct HTTP, groups of three or more records, two children per operation, other
modules, and exhaustive related-list enumeration. The confirmation is an attestation
by the agent; the package cannot authenticate the human. The automated tests never
contact a CRM. Until full related-list coverage is available, this preflight
intentionally prevents a merge from proceeding.
