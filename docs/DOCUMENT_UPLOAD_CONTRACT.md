# Durable Django document uploads — UI-10C

Development implementation; SEC-HIST-01B remains INCONCLUSIVE, A1 effective,
A2 PENDING, SEC-HIST-01C unstarted and AUTH-02.4B blocked. Upload implementation
and local tests are not delivery/privacy, production storage or deployment acceptance.
Native upload forms, download and preview routes are outside this milestone.

## Authority and policy

`documents.upload_service.accept_upload` is the one write authority for the
ordinary Django API and future template forms. Call it outside caller-owned database
transactions: reservation must commit durably before object I/O. Request adapters
retain session authentication, completed-MFA middleware and real CSRF enforcement.
Workspace ownership and active actor are rechecked from the database, including
before external work and publication. The parent must belong to that workspace
and be live; Archive and Personal presentation filters do not grant or deny uploads.
No user-supplied owner, workspace pointer or legacy path establishes authority.

Accepted limits: 1–20 nonempty files, 16 MiB/file, 64 MiB batch payload, 70 MiB full
multipart request, 64 KiB non-file fields. Four open batches and 256 MiB pending
physical bytes per actor/workspace include uncertain/retired attempts until cleanup.
Accepted extensions: `.pdf`, `.txt`, `.md`, `.markdown`, `.tex`, `.docx`.
Text must be valid UTF-8 (optional BOM), without NUL/binary controls. PDF requires
its signature; unreadable/encrypted structure retains extraction-warning behavior.
DOCX requires its OOXML roots/content type, no macros, encryption, traversal,
symlinks or duplicate ZIP names: at most 2,048 entries, 64 MiB actual/declared
inflation and 100:1 per-entry expansion. XML validation uses the existing standard-library Expat parser with decoded
DOCTYPE, entity-declaration and external-entity callbacks that immediately reject.
It parses bounded chunks without a DOM or an external-resource resolver. UTF-8/BOM,
UTF-16 LE/BE and the parser's supported single-byte encodings use the same guards;
malformed, inconsistent or unsupported encodings are rejected. Normal predefined
entities and escaped text remain valid. The extraction subprocess does not protect
this earlier validation step. These are acceptance checks, not a malware scanner or permission to render documents.

Required XML members and every present `.rels` member are parsed even when they
contain zero bytes. ZIP member presence alone is insufficient: empty, whitespace-only,
BOM-only, declaration-only, malformed or truncated XML documents reject with
`invalid_docx` before durable reservation or staging. A valid empty XML element remains
permitted where the existing root/content-type policy allows it; this is not full
OOXML schema validation. Mixed valid/invalid batches reject before any publication.

Accepted filenames are basenames, at most 255 characters, without separators or
control characters; Django multipart normalization occurs first. The service does
not pretend to observe raw header names that Django has already normalized.
Filename classification is unchanged; filenames never become storage identities.

The first ordinary WSGI upload middleware counts actual request bytes and uses
anonymous temporary descriptors, avoiding named orphan request spools on process
failure. Gateway requests bypass it. ASGI uploads fail closed pending equivalent
ingress/prebuffer qualification. Front-proxy/Gunicorn request ingress and slow-client
limits still require environment validation; parser limits do not prove those limits.

## Identity, storage and publication

`UploadBatch` binds one existing `ApplicationRequestIntent` (kind `upload`) to its
parent, digest/policy version, state/revision, cancellation, lease/fence, retry schedule,
private prepared facts and cleanup outcome. `UploadEntry` binds stable ordinal UUID,
accepted name/size/hash and genuine first receipt time to one eventual Document.
`UploadAttempt` records immutable generation/key and receipt before external writes.
Migration `documents.0007_upload_batches` adds only ledger tables, relationships,
constraints and indexes; it does not rewrite files, Documents or activity timestamps.
Its dependencies are documents.0006 and core.0004, without forcing the latest
Application edit migration into historical migration tests.

The actor/workspace/request key binds the complete ordered manifest: kind/version,
parent, entry IDs, accepted names, sizes and actual SHA-256. A replay returns the
same batch/results; changing the parent/content/order/name under a key returns 409.
Equal bytes under separate entries/keys remain separate Document identities.
Hashes provide duplicate information and extraction-cache reuse only.

Every physical attempt uses a new exact private key:
`u/<workspace>/<application>/<attempt UUID>.<validated extension>`. No automatic
alternate-name save and no overwrite on uncertain response are permitted. Local
writes use a recorded `.part`, fsync, exclusive install and per-key OS lock; S3 uses
conditional single PUT and actual-byte verification, not ETag-as-SHA. ETag/version
receipts remain private. No storage I/O occurs in the publication transaction.

Existing live-document inputs/current extraction caches are fingerprinted. Missing
facts are prepared outside publication locks using the existing parser algorithms,
with a private child (30 seconds/file, bounded result; 512 MiB address-space cap on
Linux). macOS tests do not prove Linux memory behavior. Current usable-digest
caches remain unchanged; unsupported extraction still produces the existing incomplete result.
Prepared facts contain existing structured extraction results, not raw document
text; they are private, bounded to 16 MiB/batch and cleared on terminal completion.
Upload preparation keys usable SHA-256 digests by exact existing spelling; missing,
empty, whitespace or malformed digests use the stable Document ID instead. Such
per-document facts never read/write a shared extraction cache. Existing unusable-hash
cache rows are ignored and retained unchanged; no replacement hashes or remediation
are performed. A private preparation-format fingerprint invalidates older incomplete
preparation maps without changing the request manifest or database schema.
Foreground legacy processing is bounded to 20 seconds and the remaining staging
response budget; recovery advances bounded 45-second units with retained progress.

Under the Workspace → Application → Documents → upload ledger gate, publication
rechecks authorization, lifecycle, lease/fence and input fingerprint. Changed evidence
requires preparation again. One transaction creates all Document rows referencing
verified immutable objects, installs missing/stale extraction facts, derives the
application/history once using prepared-only facts, and records successful results.
No post-commit storage copy/rename or URL issuance is required. Manual overrides,
evidence dates and history rules remain authoritative. `original_upload_at` is the
frozen genuine receipt time; retries do not manufacture activity. Normal Document
publication time remains `uploaded_at`; uploads do not invent edit revisions.

## State and recovery

Normal flow: `awaiting_action/receiving → queued/preparing → running/preparing →
running/publishing → succeeded/published`. No normal half-published batch exists.
`retry_wait`/`reconciling` are nonterminal; exhausted/unsafe work needs explicit
`awaiting_action`. Cancelled intents never reopen. Published results survive lost
responses, replay and later Trash/removal without allocating replacements.

- Storage succeeded, receipt/DB failed: probe the durable attempt key and checksum
  before adoption; retire ambiguous/missing attempts before allocating a fresh key.
- DB publication failed: all Document/cache/history/result writes roll back together;
  retained staged bytes remain available for explicit retry/reconciliation.
- One file failed: other entries stay private; re-submit the original ordered batch
  with its key after status inspection. Verified entries are not written again.
- Staged bytes were lost: no Document publishes; expose missing input and require
  explicit original-input re-submission. Hashes cannot reconstruct bytes.
- Lost success response: read status by batch or original key; never create a fresh
  key merely because the client timed out.
- Expected extraction failures yield existing warnings/incomplete derivation.
  Unexpected processing failures require review; no automatic bug-replay loop.
- Crash/expired lease: a new fenced owner reconciles known effects. Heartbeats every
  15 seconds extend 120-second leases; takeover does not prove the old writer stopped.
  Automatic transient retries use 5/30/120-second jittered backoff, at most three;
  repeated abandoned leases also exhaust into explicit review.
- Receiving expiry after 24 hours cancels unpublished work. This does not expire
  normal Documents, Archive or Trash. Lost authorization retires only that operation's
  unpublished attempts under a system cleanup gate.

Existing Beat schedules `documents.tasks.reconcile_document_uploads` every minute.
The task polls authoritative database work directly; no per-batch broker delivery
must succeed after a domain commit. Duplicate/missed ticks cannot duplicate publication.
Run `manage.py reconcile_document_uploads` for one bounded operational sweep. No
Redis result, session token or generic job framework is upload authority.

Cleanup operates on exact irreversibly retired keys only, after checking all selected
entries and exact Document.file references (including inconsistent historical scope).
Active/published references block deletion. Local writers/cleaners share a key lock.
Empty deny markers prevent late writers from reviving retired content; compact key,
result and fence identities remain until a separately governed purge/drain. S3 cleanup
uses conditional deletes and never blindly deletes a changed marker. Unknown effects
remain visible.

Lease acquisition alone is not retry admission. The shared service rejects processing
in awaiting_action and enforces recorded backoff for unleased retry_wait/reconciling
work. Legacy and native upload replay cannot resume a held/exhausted processing failure;
use the existing revision-checked retry action. Due automatic recovery, queued work
and expired-owner reconciliation retain their approved paths. An explicit original-input
transfer can complete receiving/awaiting_action only when it is the initial receipt or
reconciled missing input with a remaining budget; uncertain writes first need due
reconciliation and exhausted receipts need explicit retry. Cancelled work never reopens.

Three failed cleanup sweeps require review; a deliberate cancel of
an already cancelled operation with its current revision can resume cleanup only.
Descriptive completed ledger names compact after 30 days; unfinished work is retained.

## API and consumer migration

New ordinary Django API:

- `POST /api/workspaces/W/applications/A/uploads/`: multipart `files` and required
  `Idempotency-Key` (16–128 ASCII letters/digits/underscore/hyphen); normally 202 plus
  scoped operation Location; completed replay 200.
- `GET /api/workspaces/W/operations/uploads/B/`: read-only status, 200 even for
  failed business outcome. No extraction, cache refresh, storage URL or task issuance.
- `GET /api/workspaces/W/operations/uploads/?application_id=A`: bounded recent list;
  supplying the original `Idempotency-Key` header instead resolves its one batch.
- `POST .../B/retry/` or `cancel/`: integer `expected_revision`; conflicts return 409.

Native results whitelist state/phase/revision, entry IDs/name/size/state, owned
Document IDs/name/lifecycle, factual progress, allowed actions and safe error codes.
They do not use DocumentSerializer, call storage.url, expose storage keys, signed
URLs, extraction/contact facts, lease credentials, tokens or Celery IDs.

Existing `POST /api/workspaces/W/applications/A/documents/` retains multipart `files`
and successful keyed `201 {ok, documents}`. Its existing DocumentSerializer/file field
is used only after successful publication for compatibility. Failure to serialize
that response cannot undo/reallocate a committed batch: return 503 with its Location.
Incomplete staging returns 503 `upload_incomplete`; fully staged processing pending
returns 503 `upload_pending`, with operation metadata and Location. Keyless calls
return 400 `upload_identity_required` before durable allocation. Changed manifest/key
intent conflicts 409; byte/count limits 413; capacity 429; standard ownership 404,
missing authentication 401, MFA/CSRF 403. Scope/body validation retains existing rules.

Consumer inspection found no production repository caller of the scoped Django
upload API. Existing Django upload tests now explicitly supply keys and valid upload
fixtures while retaining their old security/classification/navigation assertions.
The protected React uploader uses unscoped FastAPI `/api/applications/{id}/documents`
through the gateway; it and generic API-client tests remain unchanged. No native
form is introduced here. External scoped-Django consumers must add stable keys,
retain the exact ordered batch, read operation status after uncertainty, accept the
approved type/size policy and handle explicit 409/413/429/503 responses before rollout.
Server-generated fallback keys cannot provide lost-response recovery and are absent.
Opaque storage keys change direct storage-URL basenames; download filename handling,
signed URLs, file delivery and previews remain separate contracts, not concealed
compatibility guarantees of this upload work.

## Validation and acceptance limits

Run disposable SQLite upload/API/failure/parser fixtures; the ordinary Django and
frontend regressions; and `tests/backend/run_database_validation.py --plan uploads`
for an owned socket-only PostgreSQL 17 cluster and concurrent real connections.
Run gateway Django/Chromium, JavaScript, native-template Chromium, Ruff, system,
migration consistency and whitespace checks. Migration execution is test-only;
never migrate the development database to run tests.

S3 SDK fixtures are not provider acceptance. Product S3 uploads fail closed while
`DOCUMENT_UPLOAD_S3_QUALIFIED=False`. Do not enable it without separately recorded
provider conditional PUT/delete behavior, checksums, timeout races, IAM/private bucket
and retention/version-history acceptance. The opt-in provider test requires a new
explicit disposable-test-object authorization and a dedicated test bucket; it is
not activated by this milestone. Versioned cleanup stays unresolved instead of
claiming historical bytes erased. Real ingress limits, Linux resource behavior,
worker scheduling/capacity and disaster recovery remain environment requirements.
No automated result establishes browser-history privacy or production readiness.

## UI-10C-F1 correction and cleanup-verification boundary

The three UI-10C-R P2 defects are addressed by per-document uncached preparation,
encoding-aware parser callbacks and authoritative state admission. Regression evidence
includes failing-before cases, HTTP replay/backoff, harmless encoded declarations,
conflicting retained evidence and deterministic PostgreSQL retry/cancellation/cleanup
windows. Existing cleanup code and its architecture are not changed by F1.

The database eligibility check and filesystem removal remain separate. Supported writers
cannot re-adopt a retired attempt: a late publish is fenced, a replay of a cancelled
intent returns its terminal result, and a new upload gets a different key. Local key
locks and deny markers protect against late cooperating writes. These assertions do
not cover a manual/import writer outside the service assigning a retired key, direct
filesystem mutation, or provider immutability. New writers must join this protocol;
An already-started external write may still finish before the deny marker exists;
its recorded retired key remains unpublished and cleanup reconciles/removes that
effect. Fencing does not make the external write disappear. S3 qualification remains
outstanding and the product gate stays disabled.

Existing data that was already derived incorrectly before this correction is not
rewritten. Any persisted-data remediation requires separate authorization. F1 test
success is readiness for independent UI-10C-R2 re-verification, not independent
acceptance, Git authorization, A2 approval or production/security acceptance.

## UI-10D native upload interface (development implementation)

The native Document Library links to a workspace-scoped parent chooser; known
owned live Application Detail pages link directly to their upload page. Discovery
honors explicit Archive and Personal inclusion. Those filters are presentation,
not authorization: known owned archived/Personal records remain eligible under
the same shared upload service. Gateway upload behavior is unchanged.

`web.upload_views` adds safe-method-only native pages and a metadata-only JSON
projection on the nested upload page (`Accept: application/json`). The projection
uses existing ownership-filtered document and application read services, never
DocumentSerializer, file access, extraction, or derivation-on-read. All mutations
remain on the committed native upload/status/retry/cancel APIs. No migration or
new storage operation is introduced. After confirmed publication the projection
refreshes document identities and effective application status/date; equal bytes
do not merge Document records. Links lead only to metadata detail, not delivery.

`web/upload.js` uses the centralized API transport and workspace generation
context with an XHR adapter for request identity and measured transfer progress.
It keeps files and one random request key only in page memory. Repeated presses
cannot dispatch another mutation while one is pending. An unknown outcome uses
read-only by-key reconciliation; it never silently creates another key. Retry
and cancellation require current server actions and revision. A stale or lost
transition response triggers a status read, not an automatic repeated mutation.
Receiving-phase resend requires explicit retry admission plus the original
in-memory files and identity. After reload recent activity recovers status, not
file bytes or keys; an incomplete batch may need cancellation before deliberately
starting another upload. The UI never persists document bytes or upload metadata
in browser storage. Removing a selected file, stopping a browser request, asking
for durable cancellation, and confirmed cancellation are separate operations.

Native acceptance remains asynchronous: HTTP 202 and completion of the measured
multipart transfer are not publication. Status reads never advance processing.
The existing recovery worker must run for production-like processing; no product
Celery/Beat operational acceptance is implied by the disposable browser fixture's
explicit calls to the shared processor. Processing has no fabricated percentage.
Polling stops on held/terminal/retired states or after twelve reads, with a manual
read-only refresh available. Hiding/leaving the page, session retirement signals,
identity changes, or changed navigation close the controls and reject late
callbacks. A request already dispatched may still complete on the server.

Client format/size checks are immediate feedback only; authoritative bounded
content validation, MFA, CSRF, ownership, lifecycle locking, atomic publication,
fencing, retry admission and cleanup remain server responsibilities. No downloads,
previews, signed links, production S3 enablement, or unresolved security acceptance
are included. SEC-HIST-01B remains INCONCLUSIVE; A1 effective; A2 PENDING.

### UI-10D-F1 filename and focus corrections

Selection and upload-entry receipt length checks use Unicode code points, matching
Python `len(str)` in the committed filename validator. They do not count UTF-16
units, grapheme clusters or encoded bytes, and do not normalize or truncate names.
The existing 255-code-point boundary and other receipt-structure checks remain.
Old entry-name redaction by the retention service remains readable. Independently
bounded HTTP parsing still applies: a browser multipart header can exceed Django's
header-byte bound even when its filename has at most 255 code points. That request
is rejected before upload allocation; the frontend does not bypass that limit.

When a focused upload action becomes disabled, hidden or detached during a render,
focus moves to the existing visible status region. This also covers retry and
rebuilt saved-status controls sharing the cancellation defect. Unrelated focus is
left alone, subsequent polling does not pull focus back, and retired/hidden or
navigated interfaces never receive a focus repair. No authentication, recovery,
storage, request-identity or publication semantics change.
