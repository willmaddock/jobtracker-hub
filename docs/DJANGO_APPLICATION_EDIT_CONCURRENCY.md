# Application edit revisions — UI-04C.1

Approved backend prerequisite, 2026-11-22. This adds no native editing screen,
company/job-title API, status-transition policy or document-delivery capability.
Django remains authoritative; the React/FastAPI gateway remains the reference/fallback.

## Read and write contract

`Application.edit_revision` is a server-maintained non-negative bigint, initially
zero. Migration `applications.0011_application_edit_revision` only adds this column
with default zero. It does not derive or rewrite business data or history. New
creation can advance the initial revision through its existing explicit derivation
and initial override writes. API application representations include `edit_revision`.

`POST /api/workspaces/<workspace_id>/applications/<id>/override/` accepts optional
`expected_revision` alongside its existing override fields. Supply an integer in
0..9223372036854775806. Null, booleans, negatives and malformed values are rejected;
the field is a precondition, not an editable model attribute. Existing integer-field
parsing also accepts numeric strings. Unsupported `If-Match` semantics are not added;
use the documented body field.

A stale precondition returns HTTP 409 with the existing normalized error shape:

```json
{"detail":"The application changed. Reload its current values before editing again.","code":"stale_revision"}
```

No override, history or revision changes commit on that rejection. A current true
no-op succeeds without incrementing the revision. Ownership, MFA, CSRF and live-record
checks remain authoritative. Missing/foreign records are not disclosed by a stale
revision response. Read requests do not allocate or change revisions.

The native form must use `applications.editing.edit_overrides`, which requires
`expected_revision`; omission or null cannot fall back to unversioned behavior. This
entry point delegates to existing `apply_overrides`, preserving field-presence,
clear/reset, derivation and history behavior. UI-04C.2 implements that consumer;
it does not introduce another write authority.

Bulk override accepts optional `expected_revisions`, a map from every selected
application ID (as a string) to its loaded revision. Missing/extra map entries reject
with 400. Any stale target rolls back the whole bulk write. A singular
`expected_revision` is explicitly rejected on bulk requests. Existing Pipeline action
POSTs also enforce an optional explicit `expected_revision`; existing forms need no
new field. Stale Pipeline submissions return the same 409 code and no redirect.

## Transaction mechanism and writers

The existing workspace gate and application locks remain. Inside the authoritative
transaction, a guarded request executes a conditional SQL update matching both ID
and revision, setting the revision to itself. This claims the write lock without
incrementing a no-op. A failed match raises `stale_revision`. The lock is retained
through the mutation; successful material writes atomically increment the counter
using a revision-matched `F` update. Counter and business writes roll back together.

PostgreSQL rechecks the conditional predicate after a competing update commits.
SQLite obtains its write gate before transactional reads; contention can still return
the existing 503 busy response. No automatic retry is introduced. A deliberate retry
must retain its original expected revision, never silently adopt a newer one.

### SQLite admission limitation — UI-04C.2B decision, 2026-11-22

The accepted SQLite shared-cache test contract permits both simultaneous requests
to receive **503 `lifecycle_busy`** when neither obtains workspace admission. This
records a verified backend/test limitation, not a product feature, production-readiness
acceptance or a change to the backend transaction mechanism.

Django's in-memory SQLite test database uses a shared-cache URI. SQLite table locks
can reject the workspace gate's no-op `UPDATE accounts_workspace SET name = name`
with extended error **262, `SQLITE_LOCKED_SHAREDCACHE`**. The existing atomic boundary
rolls the request back; `LifecycleContentionMixin` maps the lock exception to
`lifecycle_busy`. An admission read can also conflict with a concurrent gate. This
can happen before the application revision comparison. The observed 262 failures
returned immediately despite the existing five-second busy timeout; they were not
expired `SQLITE_BUSY` waits. See [SQLite shared-cache locks](https://www.sqlite.org/sharedcache.html)
and [SQLite error codes](https://www.sqlite.org/rescode.html).

For two revision-zero SQLite test writers, the only accepted unordered outcomes are:

| Responses | Required persisted state |
|---|---|
| 200 + 409 `stale_revision` | Exactly one material update; rejected writer changes nothing |
| 200 + 503 `lifecycle_busy` | Exactly one material update; busy writer changes nothing |
| 503 `lifecycle_busy` + 503 `lifecycle_busy` | No material update, revision advance or history change |

These are conditional integrity assertions, not unrestricted status allowances.
The regression verifies real SQLite lock-error provenance at workspace admission,
the exact successful writer's values, revision advancement, unchanged history for
notes-only writes, unrelated records and mutation-free rejection. A retained real
shared-cache read lock exercises the two-503 rollback case deterministically, without
sleeps, synthetic responses, retries or modified database timeouts.

PostgreSQL retains the strict concurrent **200 + 409 `stale_revision`** expectation.
Its workspace row lock serializes admission; the second revision comparison observes
the committed version. PostgreSQL must never inherit SQLite's busy allowances.
Dedicated disposable file-backed SQLite coverage checks the same state invariants,
deterministic successful/stale writes and transactional rollback, while preserving
the existing test-database defaults and changing only its private test filename.
Passing file-backed races do not establish unconditional successful-writer progress.

`lifecycle_busy` means SQLite admission failed; `stale_revision` means the supplied
revision did not match at the authoritative comparison. They are not interchangeable.
Override writes have no automatic request-intent idempotency/replay guarantee. Clients
must refresh and reconcile after busy or uncertain submissions, not blindly replay a
mutation. A deliberate subsequent attempt retains the original revision unless the
user explicitly reviews current state and prepares a separate new save. Existing
native review/preparation does not save, merge or automatically retry entered values.

Application/Override model save hooks maintain revisions for existing service,
Pipeline, API, bulk, admin-inline and automatic-derivation writes. Direct deletion
of a nonempty Override also invalidates its parent. An empty/default Override row
is storage only and does not itself invalidate an edit. The counter cannot be reset
by saving a stale Application instance. Admin displays it read-only. These internal
maintenance hooks do not authorize writes or replace the public write services.
Raw SQL or QuerySet.update of business fields is not a supported writer; a future
writer using those mechanisms must explicitly integrate the revision authority.

## Invalidation scope

Covered stored override values: manual status; notes; application date, mode and
source; next action/date; archived; snoozed-until; and activity reset. Stored null,
blank and false distinctions retain their existing semantics.

Covered Application values: company, job title and section when changed by existing
writers; automatic status and application date; first/last activity instants and
calendar dates; activity provenance; date-candidate data; and derivation state.
No new label-editing pathway is added. Automatic changes invalidate even when a
manual override currently masks them, because clearing it would expose new data.

A derivation that changes only bookkeeping (`derived_at`, derivation fingerprint or
version) does not increment the edit revision. Identical re-derivation, reads,
unchanged saves and metadata-only document renames do not increment it unless one
of the covered values changes. A logical operation can contain multiple material
writes and advance by more than one; clients treat the revision as an opaque version,
not a count of user actions. Returning to an earlier value never restores an old version.

Category membership keeps its independent `category_revision`; category assignment
alone does not change `edit_revision`. Lifecycle transitions keep their independent
revision and eligibility checks. Neither counter is repurposed as an edit revision.
Creation duplicate challenges, request-intent digests and status choices are unchanged.

## Compatibility and limits

Unversioned API, Pipeline and admin writers retain their existing last-write-wins
behavior, while material changes advance the shared revision. Consequently they
invalidate an older guarded native submission, but they are not themselves protected
from every stale unversioned save. This is an explicit initial compatibility limit.

Override writes still have no request-intent replay guarantee. A response lost after
a successful versioned write can lead to a stale response on resubmission; refetch
and reconcile explicitly. Never allocate a replacement or automatically reapply under
a fresh version. This checkpoint does not claim deployment, browser-history privacy
acceptance, or protection from unsupported direct database writes.
