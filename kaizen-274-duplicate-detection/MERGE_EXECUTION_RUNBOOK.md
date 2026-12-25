# Controlled merge execution: Copilot agent runbook

Scope: Zoho CRM **Leads**, independent two-record duplicate pairs, **one master and one child per operation**, operations
taken from a sealed Phase 1 bulk manifest (`python -m zoho_dedupe.merge.bulk_plan`). Every merge needs its own human
confirmation. There is no unattended mode, no retry, no group merge and no direct HTTP path.
Merge POST requires the authorised `ZohoCRM.modules.leads.WRITE` or
`ZohoCRM.modules.leads.ALL` scope; status GET requires `ZohoCRM.modules.leads.READ`
or `.ALL`. The package does not request or grant scopes. Current Zoho operation
documentation supersedes the stale `CREATE` POST scope in the embedded OAS.

## Who does what

| Python package (`zoho_dedupe.merge`) | Copilot agent |
|---|---|
| Verifies the sealed manifest and its request hashes | Calls the connected Zoho CRM **read** tools (fresh reads) |
| Decides preflight and post-merge verification **from the evidence the agent saves** | Saves the raw tool results as evidence files |
| Enforces the state machine and keeps the append-only journal | Shows the preview and asks the human for **EXECUTE MERGE** or **CANCEL** |
| Classifies the merge tool result | Invokes `ZohoCRM_mergeRecords` **once**, with the arguments the journal printed |
| Never contacts the CRM, never invokes a tool | Reads the records again after the merge and saves that evidence |

The agent never chooses a master, a child or a field, never edits the manifest, the snapshot or the journal, and never
treats the bulk approval CSV, a duplicate label or an engine score as permission to execute.

## Files

* `manifest.json`: sealed bulk manifest (read-only). `snapshot.json`: the snapshot it was planned from.
* `journal.jsonl`: created by `init`, appended only by the commands below.
* Evidence files contain **CRM record contents**. Keep them in a private directory (mode 0700, files 0600) outside any shared
  path and delete them when the operation is finished. The journal never stores them.

All commands: `python -m zoho_dedupe.merge.execution_cli <command> --manifest M --journal J ...`. Exit 0 = done, 2 = refused or
blocked, 1 = input error. Every command except `status` and `init` prints `head: <sha256>`; note it and pass it next time as
`--expected-head` to detect removed journal events.

## Procedure for one operation

0. **Once per manifest:** `init`. Run `status`. Operations marked BLOCKED are never executed.
1. **Target.** Call `ZohoCRM_getOrganization` and confirm with the human that this is the intended test organisation. Zoho can
   report a test organisation as `production`, so the human's confirmation is what counts. Set `target_confirmed: true` only
   after that.
2. **Preflight reads** (read tools only), for the operation's master and child:
   * `ZohoCRM_getRecord` for the master and for the child: **full records** (the lock and approval fields are required);
   * `ZohoCRM_getFields` for module `Leads`;
   * `ZohoCRM_getRelatedRecords` for the child, for each of `Notes`, `Attachments`, `Tasks`, `Events`, `Calls`
     (`fields=id`, `perPage=200`).

   Save **the raw tool results** as one evidence JSON object:
   ```
   {"retrieved_at": "<ISO-8601 with time zone>", "target_confirmed": true,
    "requested_ids": ["<master>", "<child>"],
    "record_reads": [<getRecord result for master>, <getRecord result for child>],
    "field_metadata": <getFields result>,
    "related": {"Notes": <result>, "Attachments": <result>, "Tasks": <result>, "Events": <result>, "Calls": <result>}}
   ```
   These five lists are the only lists the available read workflow checks; they do
   not establish exhaustive coverage. Zoho documents that a child with more than
   1,000 records in **any** related list schedules the merge. The separate
   `related_list_coverage` check therefore remains `INCOMPLETE`, even when all five
   named lists and their pagination are complete. Current preflight fails closed,
   so stop here; do not preview, confirm or invoke a merge until complete coverage
   can be established by a supported read method.
3. `preflight --operation op-NNNN --snapshot S --evidence E`. The values are compared with the snapshot by fingerprint (not
   `Modified_Time` alone). A failed or incomplete preflight is recorded as `PREFLIGHT_FAILED` and the operation stops. Fix the
   cause (for example a missing read) and run the preflight again; if records changed, the plan is stale: `skip` it.
4. `preview --operation op-NNNN --snapshot S` and **show the output to the human unchanged**: module, master, child (it will be
   deleted), fields copied from the child, fields retained from the master, warnings, the tool name, the exact arguments and
   the request SHA-256.
5. **Ask the human** (`ask_user`) with exactly two choices: `EXECUTE MERGE` and `CANCEL`. Only an explicit `EXECUTE MERGE` for
   this operation counts. `CANCEL`: run `cancel`. Confirmation expires: it must be recorded within 600 seconds of the preflight
   reads, and the invocation must follow within 300 seconds of the confirmation. Otherwise run the preflight again.
6. `confirm --operation op-NNNN --request-sha256 <hash from the preview> --confirmed-by "<who said EXECUTE MERGE>"`.
7. `begin --operation op-NNNN --request-sha256 <hash>`. This writes and flushes `INVOKING` **before** anything is sent and
   prints the arguments. Another operation may not begin while any operation is `INVOKING`, `UNCERTAIN`, `SCHEDULED` or
   `FAILED_JOB`.
8. Call `ZohoCRM_mergeRecords` **exactly once** with the printed arguments, unchanged. Do not add `query_params`,
   `master_record_fields` or `_data`. **Never call it again for this operation for any reason**: not on a timeout, not on an
   error, not on an unclear result.
9. Save the raw tool result to a file (or note that there was none) and run
   `record-response --operation op-NNNN --response FILE` (or `--no-response` after a timeout or crash).
   If the result is `MERGE_SCHEDULED`, do not treat it as a completed merge. Use the
   `verify --operation op-NNNN --snapshot S` once without `--evidence` to record
   the `SCHEDULED` state (it will exit 2 because the operation remains unresolved).
   Then use the read-only `ZohoCRM_getMergeJobStatus` tool for the same module/master
   and recorded `job_id`, save the raw status result and append it with
   `record-job-status --operation op-NNNN --response FILE`. This records uppercase
   `RUNNING`, `SCHEDULED`, `COMPLETED` or `FAILURE`; it never calls the merge again.
   `RUNNING` and `SCHEDULED` remain pending. A malformed status read is unresolved.
10. **Post-merge reads:** only after a synchronous `SUCCESS` response or a documented
   job status of `COMPLETED`, call `ZohoCRM_getRecord` for the master (full record) and `ZohoCRM_getRecords` with
    `ids=<child>` and `fields=id` for the child. Save as evidence with `retrieved_at` taken **after** step 8 and
    `requested_ids: ["<master>", "<child>"]`, then run `verify --operation op-NNNN --snapshot S --evidence E`.
11. The result is `SUCCEEDED_VERIFIED` only if the master exists with the planned values for the copied fields, its other
    snapshot values are unchanged (system timestamps excepted) and the child is gone. Anything else is `UNCERTAIN`: stop.

## What the merge result can mean

`record-response` separates the tool call from what Zoho confirmed. Only `status: success` **and** `data.merge[0].code: SUCCESS`
with the planned master ID (the shape observed in Phase 27) is `MERGE_SUCCEEDED`, and even that is not final until post-merge
verification. A documented Zoho error body returned with `status: failure` is `MERGE_REJECTED` (`FAILED_REJECTED`). A
documented `SCHEDULED` response with a valid job ID enters `SCHEDULED`, not success. The status GET response is accepted only
when it is successful, names the same job ID and contains one documented uppercase status. `RUNNING`/`SCHEDULED` remain
pending; `COMPLETED` still requires post-merge verification; `FAILURE` is recorded as `FAILED_JOB`. Unknown or malformed
status responses become `UNCERTAIN`. A job ID alone never proves success, and no status-read failure causes another merge call.

## Recovery

* **Interrupted after `begin`** (crash, lost connection, session ended, unknown whether the tool was called): run `recover`.
  Every operation left in `INVOKING` becomes `UNCERTAIN`. **Do not call the merge tool again.**
* **`UNCERTAIN`** (including after `recover`, a timeout, or an inconclusive verification): the merge may or may not have
  happened. Take the post-merge reads (step 10) and run `verify` again.
  * Conclusive evidence (master holds the planned values, child gone) resolves it to `SUCCEEDED_VERIFIED`.
  * Anything else leaves it `UNCERTAIN`. Investigate manually (for example in the CRM UI and the MCP server log). If the human
    decides to abandon the operation, run `skip --reason "..."`. An abandoned operation is never retried in the same journal;
    a new plan needs a new manifest and a new journal.
* **A record changed or a lock appeared** before the call: the preflight fails. Re-plan; do not edit the manifest.
* **Journal errors** (`Refused: ... hash chain ...`, `different manifest`, permissions): stop. Do not repair or recreate the
  journal; the history is the audit trail. Report it.

## Never

* Never invoke `ZohoCRM_mergeRecords` before `begin` succeeded, without `EXECUTE MERGE`, or more than once per operation.
* Never merge a BLOCKED operation, a group of three or more records, or more than one child per call.
* Never call any other write tool (`createRecords`, `updateRecords`, `upsertRecords`, ...), and never use direct HTTP or REST.
* Never choose or change the master, the child or the fields; never "fix" an evidence file to make a check pass.
* Never put credentials, tokens or MCP server URLs into evidence, the journal or any report.

## Known limits

* The confirmation is an attestation by the agent that the human chose `EXECUTE MERGE`; the package cannot authenticate the human.
* Related lists checked are the five above (the set used in Phase 27), not every related list of the module. Since the
  official asynchronous threshold covers any related list and exhaustive coverage cannot be established, the current
  preflight remains `INCOMPLETE`; no merge is ready to run.
* `$approval_state` other than `approved`, and any set approval, review or process flag, blocks the operation: only the values
  observed on ordinary records are accepted.
* Tail truncation of the journal is only detected with `--expected-head`.
* Official scope, scheduled response, status endpoint and uppercase status values are documented below. The embedded scope
  data is stale for merge POST; current documentation requires `WRITE` or `ALL`, and status GET requires `READ` or `ALL`.
  The tests validate these adapters with synthetic MCP envelopes, not live MCP responses.
* The Python package does not execute MCP calls. The agent performs any actual CRM operations. The automated tests never
  contact a CRM, and no automatic merge retries or unattended merges are supported.

## Official Zoho references

* [Merge Records API](https://www.zoho.com/crm/developer/docs/api/v8/merge-records.html): POST scope alternatives, scheduled response/job ID, and the `>1,000` records in any related-list threshold.
* [Get Records Merge Status API](https://www.zoho.com/crm/developer/docs/api/v8/get-merge-status.html): GET scope alternatives, optional `job_id`, response shape and statuses `RUNNING`, `SCHEDULED`, `COMPLETED`, `FAILURE`.
