# Django Migration Foundations

## 1. Purpose and authority

Status: Topics 1–9 accepted with the user's final refinements; consolidated
2026-09-12. This is an authoritative design specification, not a claim of
implementation or operational readiness. Application code may not yet satisfy it.

Source-of-truth responsibilities, in order:

1. Code and migrations establish what is actually implemented.
2. [Decisions](DJANGO_MIGRATION_DECISIONS.md) owns accepted product and architecture boundaries.
3. This document owns accepted detailed foundational implementation contracts within those boundaries.
4. [Status](DJANGO_MIGRATION_STATUS.md) owns the maintained implementation, verification, and readiness checkpoint.
5. [Migration plan](DJANGO_MIGRATION_PLAN.md), historical handoffs, and troubleshooting notes supply supporting context only, subordinate where stale or conflicting.

If Foundations appears to contradict Decisions, surface the conflict for review;
do not silently rewrite either side. Decisions 1–10 remain authoritative.
Implementation details may vary where the contracts explicitly leave flexibility.

The documentation checkpoint entering this consolidation is `a96cdf9`.
The supplied tested implementation baseline is `ecd1727`. No implementation,
real-data backfill, or operational validation is authorized by documenting this
design. Implementation requires separate explicit authorization.

## 2. Topic 1 — Lifecycle ownership, Trash, restore, purge

### Ownership and direct state

Workspace is the lifecycle root. Application owns its Documents and exclusive
metadata, including overrides and status history. Document owns its override and
exclusive derived artifacts. Shared extraction caches remain workspace-owned and
are retained while any surviving/restorable Document requires them.

Archive controls visibility/organization; Trash is reversible deletion; business
status, manual overrides, and review dismissal are separate concepts. Store direct
Trash state and derive effective Trash through true containment only. Preserve
prior child state without recursively rewriting descendants. A parent restore
must not restore children independently trashed earlier.

Category membership is organizational, not Application containment. Category
Trash hides its organizational presentation, not member Applications. Category
purge removes membership rows, not Applications or Documents. Category restore
preserves member Trash/archive/status. A live Application may explicitly leave or
be reassigned away from a trashed Category without restoring it; adding members
into an effectively trashed Category and Category-context bulk mutation are
blocked. Normal metadata mutation of that trashed Category remains blocked.

Workspace owns RetainedMessages. Application relationships do not transfer source
ownership. Application purge removes its owned evidence Documents and relationship
rows, not shared retained sources. Surviving references, including those from
restorable trashed objects, block direct source purge. Removing the last reference
does not automatically delete the source. Workspace purge can remove all its data.

### Lifecycle services

Dedicated services own Trash, restore, and purge. Ordinary Trash does not require
Archive and never physically deletes stored content. Permanent deletion requires
Trash plus a separate explicit confirmation; Workspace purge needs stronger
confirmation. There is no automatic user Trash expiration.

Restore requires accessible containment ancestors first. Trash permits authorized
inspection, not ordinary mutation. Restore is unavailable once purge begins.
Direct state, lifecycle revision, and purge-operation association must distinguish
reversible Trash from irreversible cleanup. No-op state setters do not churn
revisions. Parent purge includes all truly owned descendants, including those
independently trashed, but never expands ownership through generic references.

Purge uses a durable PurgeOperation and frozen cleanup manifest. Preview and
confirmation bind target, revision, and scope. Revalidate before irreversible
work; a changed scope needs renewed confirmation. Once begun, never silently add
targets. Track storage cleanup durably, retry idempotently, and keep incomplete or
uncertain cleanup visible. Do not report success until required files and records
are removed. Do not rely on signals or Celery delivery as the sole cleanup authority.

FK direction must resist incidental hard deletion: protect User→Workspace and
primary lifecycle boundaries; use cascades for exclusively owned metadata and
SET_NULL for meaningful provenance references where appropriate. Exact FK changes
must follow typed ownership. Disable default admin hard-delete bypasses; privileged
writes still use lifecycle services. No generic Trash UI is implied for every
model: Posting/Discovery dismiss/restore remains review state, and independent
source deletion actions require their own approved workflow.

Workspace Trash suspends ordinary background/provider work while preserving data
and credentials. Restore does not automatically restart email access; explicit
resume is required. Explicit disconnect removes credentials. Maintenance barriers,
Trash, and purge are distinct (Topics 6 and 9).

### Files

Each Document owns its governed storage object. Rename changes the visible
filename, not necessarily the storage key; previews/downloads/exports use the
current visible name. Preserve PDF, text, and web-rendered DOCX viewing and browser
download/open behavior. No desktop launch assumption. Physical cleanup belongs to
permanent deletion; orphan objects are not a recovery mechanism.

## 3. Topic 2 — Application identity and reconciliation

Application PK remains normal Django/API identity; preserve existing PK/FKs.
Add immutable `portable_id`, generated once and unique within Workspace, for
export/reconciliation. Legitimate same-record restore preserves it. A conflict is
explicit reconciliation, never silent UUID regeneration or overwrite.

Company, role, section, category, dates, paths, and source labels are descriptive,
not uniqueness or identity. Remove the existing descriptive/path uniqueness in
coordination with new creation behavior. Repeated identical attempts are valid;
no mandatory application date, requisition ID, or artificial attempt number.
Existing non-pipeline Application rows and relationships remain intact.

ImportSource represents source lineage. ApplicationSourceMapping identifies
`(import_source, source_record_key)`. Distinct source records map to distinct
Applications by default. Several historical keys may map to one Application only
through explicitly established same-record rename/move/alias lineage. Labels,
paths, fingerprints, and content equality alone are insufficient. Services may
enforce alias semantics where relational constraints cannot express them.
Verified embedded lineage permits automatic source registration; request manual
registration selection only when lineage genuinely cannot be established.

Prefer retaining mappings in terminal removed state after Application purge,
with only source identity, needed portable identity, and minimal operation metadata.
No notes, documents, bodies, or descriptive snapshots remain for replay protection.
Routine import cannot resurrect a terminal target; explicit new intent is required.
Workspace purge removes its mappings.

PostingApplicationConversion distinguishes operation identity, posting-to-attempt
relationship, operational conversion time, and live/removed target. Many conversions
per posting require explicit new-attempt intent. Ordinary retry resolves the old
conversion, including a purged target's terminal state. A conditional surviving
posting/application uniqueness constraint may protect duplicate links; never make
posting alone unique. Transitional `applied_application` is backfill-only and must
be removed after verified conversion-backed reads/writes take over. Null historical
links do not prove prior conversion; preserve unknown time as unknown.

Duplicate warnings are advisory, initially normalized company/role comparisons.
Include authorized archived/directly or effectively trashed candidates with state;
never expose another Workspace or purged descriptive data. Opening existing or
explicitly creating another attempt is supported. Warnings do not reserve identity.
Fuzzy/alias matching may improve warnings later, never identity. Established import
mappings bypass human duplicate-warning flows. Continuations are intent-bound
409-class challenges (Topic 8), not reusable `force=true`.

One creation service creates actual new attempts. Manual creation, posting new
attempt, and accepted discovery creation call it with explicit intent. Import
reconciles first and creates only when required. Initial related database records
are transactional; arbitrary IntegrityError must not become a company/role warning.
`source_relpath` remains transitional read-only provenance until consumer inventory
and Topic 7 backfill replacement are verified; normal flows do not depend on it.

## 4. Topic 3 — Timestamp provenance and Application derivation

### Separate meanings and precision

Keep five classes separate: factual/source timestamps; operational/storage times;
manual dates; derived Application dates/activity; recorded status-history times.
Source facts may be uncertain claims. Preserve actual instant, calendar-date-only,
or unknown precision with a constrained representation exposed in APIs. Never
manufacture midnight instants. Keep source offset/semantics where known; historical
naive time without reliable zone remains uncertain rather than assumed UTC/local.

Workspace has explicit calendar timezone, UTC only until configured. Do not infer
geography from server or browser. Store real instants as aware UTC values; leave
dates as dates. Compare mixed precision at workspace-calendar-day granularity where
sufficient; do not invent within-day order when one value is date-only.

Document-owned provenance preserves source candidates and selects activity by:

1. Retained/provider timestamp for generated email evidence when it actually represents the evidence event.
2. Specifically identified evidence-event date/time.
3. Verified preserved legacy filesystem mtime.
4. Original upload time only for genuinely new user uploads without better evidence.
5. Unknown.

Import, restore, extraction, retention, regeneration, and conversion execution
times never manufacture activity. A random parseable document date is not evidence
of activity. Preserve source facts separately from selected derived values.
Shared extraction caches describe bytes, not individual Document arrival/source
identity, retained-message provenance, or fallback time. Extraction method/version,
evidence tier, supporting source, precision, and conflict/unavailability must be
representable without copying per-Document assumptions into the cache.

### Derived state and manual values

Persist reproducible first/last activity with precision/provenance. Clear derived
values when evidence becomes ineligible; no eligible evidence means unknown, not
Application creation/import/derivation time. Keep derivation version, input revision
or fingerprint, operational `derived_at`, and completeness states such as current,
pending, incomplete, needs reconciliation. These metadata never affect business state.

Automatic status uses effective Document classification, including user correction:
`rejected > interviewing > applied > drafted > unknown`; non-pipeline rows retain
`n/a`. This is classification priority, not chronological event interpretation.
Manual status always wins. Ghosted is explicit/manual only, with choices, validation,
frontend, metrics, filtering, and history parity; never infer it from age. Preserve
legacy attention semantics separately from Ghosted and explicit due actions.

Maintain an automatic confirmation-date candidate separately from stored dates.
Effective application date is deterministic:

| Mode | Effective value |
|---|---|
| automatic | Eligible strong-confirmation candidate |
| manual/accepted | Explicitly entered or accepted stored date |
| legacy-preserved | Protected ambiguous historical stored date |
| suppressed | Null until explicitly reset to automatic |

Do not label ambiguous legacy dates as manual or fabricate user intent. Preserve
available historical source labels without pretending they prove intent. Such
values survive evidence changes until explicitly replaced, suppressed, or reset.
Recalculation never overwrites stored manual/legacy values. Posting evidence is a
suggestion; explicit acceptance is a manual decision with provenance. Strong
candidates agreeing on a calendar date may support autofill; materially conflicting
strong dates require review with no arbitrary winner. Never use filename, insertion
order, or earliest-wins as an unapproved tie-breaker. Automatic dates retract/change
with evidence; manual/accepted/legacy values persist even when source becomes unavailable.

Needs Attention precedence is explicit activity reset → effective application date
→ derived last Document activity. Unknown remains unknown. Day thresholds, due
and snooze calculations use Workspace calendar semantics. Archive, Trash, snooze,
next-action dates, and business status retain separate rules.

### Service and history

Use one deterministic per-Application calculation/service, callable by ordinary
mutations, extraction completion, import/reconciliation, and repair. Update only
automatic fields; input revision prevents stale writes. Normal GETs do not derive,
extract, write caches, or autofill dates. Replace dossier GET mutation through this
explicit workflow. Report pending/incomplete/conflicted derivation honestly.

Document create/extraction/type correction recalculates relevant evidence; rename
creates no activity but may alter filename classification/status. Document Trash
excludes its evidence for a live Application; restore reuses original evidence;
purge removes contribution. Parent Application/Workspace Trash preserves its last
valid internal snapshot and blocks ordinary processing. Reconcile as needed on
restore. Category membership/lifecycle alone never invokes derivation.

History appends only genuine effective user-visible status changes; suppress future
consecutive duplicates. Automatic changes hidden by manual override are not effective
transitions. Removing override may expose a real transition. Recorded transition
time is when JobTracker recorded it, not the evidence date; supporting evidence can
be referenced separately. Imported history preserves original known times and
existing duplicates. Import/backfill/repair must not fabricate historical transitions
at execution time. Operational reconciliation audit is distinct from user history.

## 5. Topic 4 — Category schema and membership

Category has Workspace ownership, stable PK, immutable workspace-scoped portable
ID, mutable display name, broad section, independent Archive and lifecycle state.
Rename/section change preserves identity. Empty Categories are valid; no placeholder
Document. Multiple Categories share a section. No name, normalized-name, section,
path, member-set, or creation-order identity/uniqueness.

CategoryMembership explicitly connects zero/one Category per Application to many
Applications per Category. Enforce Application.workspace == Category.workspace in
services, API, import, admin, workers, and database where practical. Membership has
no independent Archive/Trash. Category purge removes memberships only; Application
purge removes its membership. Absence means uncategorized, not a synthetic row.
Live records remain discoverable through system/pipeline and uncategorized views
after category removal or unresolved mapping. Category-context hiding never hides
live Applications from authoritative system views.

Category.section is organizational navigation; Application.section is existing
system classification. Neither is silently rewritten when the other changes.
Display mismatches consistently, not automatic repair. Applications is a protected
pipeline concept, never a Category row. Preserve existing non-pipeline records;
no entity-type split is authorized.

Names may duplicate with authorized section/lifecycle context in warnings. Normalize
for comparisons/sorting only, not merging. Preserve display spelling, reject empty
names/control characters, and do not apply filesystem identity semantics. Reserve
normalized case-insensitive `Applications` in normal create/rename. Imported original
text remains provenance without ambiguous pipeline navigation. Rename collision
warns; restore cannot fail solely on a duplicate name. Established source identities
bypass interactive duplicate warnings during import.

Recognized source sections map to supported system sections. Unknown/custom legacy
slugs map explicitly to `misc`, preserving original slug/path and distinct Category
name/identity/navigation. Report the mapping; never claim misc was original or merge
all custom categories. No custom section-definition system is introduced.

Category Archive affects organizational visibility only. Trash preserves memberships;
restore preserves archive/member state. Apply the asymmetric membership rule in
Topic 1: live Applications can leave trashed Categories, but cannot enter them;
effectively trashed Applications require restoration before ordinary reorganization.
Archive alone permits explicit movement. Membership changes cause no derivation/history.
Order by section/navigation order, normalized name, stable ID. Manual ordering deferred.

Category source mappings follow Topic 2, including verified aliases and terminal
removed state. Inventory FolderOverride into verified physical provenance, synthetic
section groups, standalone metadata, and ambiguous/stale records. Never convert all
rows blindly. Create only supported synthetic representation when that is all that
is known; do not fabricate historical folders or copy one ambiguous archive flag onto
several Categories as observed fact. Preserve old structures until validated backfill
and rollback requirements permit removal. New Category-ID services are sole writes;
retire destructive section-based category deletion. Frontend changes remain narrow.

## 6. Topic 5 — Retained-message identity, ownership, and relationships

Separate authorization episode, durable mailbox lineage, provider-side locator,
workspace RetainedMessage, workflow relationship, and generated Document. Existing
EmailAccount may safely evolve into either account role without gratuitous renaming.
Credentials remain separate. Disconnect removes usable credentials/access but keeps
lineage/content; reconnect obtains fresh authorization and reuses lineage only when
verified, never from email-address equality alone. Provider principal identifiers
are preserved when available, not invented.

RetainedMessage has runtime PK and immutable workspace-scoped portable ID. It belongs
to Workspace, never the first Application/Discovery/Posting/connection. No cross-
Workspace retained-content sharing, even for identical bytes. Subject, sender, hash,
RFC Message-ID, and thread ID are not retained identity.

MessageSourceIdentity represents a strong complete namespace: provider, mailbox,
folder namespace where applicable, locator kind/value, stability/version metadata
such as UIDVALIDITY. Strong identity uniqueness excludes weak identifiers. Preserve
RFC Message-ID, References, In-Reply-To, and provider conversation identifiers as
metadata; threads never prove one Application owns all messages. Missing RFC ID
must not discard relevant mail. With no strong locator or established import lineage,
create an unresolved case only after relevance qualifies for retention. Fingerprints
support exact observation retry recognition, not proof of same-message identity.
Preview/review remains possible; uncertain identity blocks automatic downstream
Application/Posting/evidence effects.

Same strong locator plus materially conflicting normalized/versioned content means
reconciliation: preserve observations safely, never overwrite or create another
supposedly identical source, and pause automatic effects. Harmless normalization
changes are not material conflicts. Content hashes are comparison evidence only.

### Retained posting extraction provenance — approved bounded contract, 2026-09-27

RetainedPostingExtraction records one trusted producer's declared completed operation
against one canonical RetainedMessage. RetainedPostingExtractionOutput records zero
or more ordered immutable output observations. Neither model identifies a durable
source item, establishes cross-run continuity, selects an interpretation, creates a
PostingSource, or authorizes JobPosting writes. Recording never executes parsing.

Workspace derives through the source; no redundant Workspace/account/domain FK.
Both source and output-parent FKs use PROTECT. Ordinary saves (including replacement
instances with existing PKs), reparenting and deletion are forbidden. Routed PK
checks protect ordinary insertion; bulk/QuerySet/raw SQL remain maintenance surfaces.
Future approved purge must explicitly handle these rows and replay protection.

Extraction has integer PK, required caller UUIDv4 operation_id, method/version,
snapshot_version=1, input_spec, SHA-256 payload_digest, producer extracted_at and
server recorded_at. Source/operation UUID is unique; the same UUID on another source
is permitted. Output has integer PK, callable UUIDv4 portable_id, recorder-assigned
position and fields. Extraction/portable UUID and extraction/position are unique.
Positions are contiguous 0..n-1 but diagnostic only. Portable output reference is
Workspace lineage + source portable ID + operation UUID + output UUID, never proof
that outputs of different operations are the same item.

The finite initial extractor is `job_alert_rules` version `1`, naming the parser
semantics at `6863f277`. Parser/provider/fallback/output-semantic changes increment
that version; behavior-preserving refactors do not. Preparation changes increment
transform version; recording shape changes increment relevant schema versions.
Historical contracts remain recognizable. No free-form producer versions are accepted.

Input specification v1 has exactly version=1, representation_version=1, selectors
and transform. Selectors contain subject=`content.subject`, body=`content.text.value`,
and sender={role: `from` or `sender`, index: integer 0..99 selecting an existing entry}.
Sender may be null only if neither role has an entry. Transform is exactly
{method: `retained_text_arguments`, version: `1`}: selected address without display
name, unchanged subject and unchanged text value, including nulls. No HTML, stripping,
entity decoding, concatenation, whitespace preparation or URL extraction. Existing
retention normalization and parser-internal behavior retain their separate versions.
This is the future producer's declared input contract, not adoption of current sync.

Source representation/content versions must agree at 1; canonical content digest
and retained shape are validated. Source, mailbox and provider scopes must agree.
Content/completeness remains on the source, not duplicated in extraction rows.
Partial/unavailable text stays honest; zero outputs never proves absence of jobs.

Each output has exactly source/title/company/location/salary/employment_type. Source
is non-null, at most 64 UTF-8 bytes, one of linkedin/handshake/lensa/indeed/honeywell/
jobs2web/awseducate/builtin/symplicity. Other fields allow null or unchanged strings,
including blanks, up to 4096 UTF-8 bytes each. At most 1000 outputs, 2048 canonical
input-spec bytes and 2 MiB complete canonical replay payload. Unknown/missing keys,
wrong types (including boolean indexes), NUL, invalid Unicode and non-finite numbers
reject atomically; no truncation or normalization of output labels.

extracted_at is a producer-declared RFC3339 instant with explicit Z or ±HH:MM offset,
seconds and at most six fractional digits; invalid dates, naive times, leap seconds
and UTC conversion overflow reject. Canonical form is UTC with six fractional digits.
No relative-to-retention/server-time claim. recorded_at is immutable server insertion
time. Producer must preserve UUID, completion instant and full envelope across retries.

Digest version 1 binds server-resolved Workspace/source PKs, source portable UUID,
representation version/content digest, operation UUID, extractor method/version,
snapshot version, validated input_spec, canonical completion instant and ordered
{position, fields} outputs. SHA-256 uses sorted JSON keys, compact separators,
ensure_ascii=False, allow_nan=False and UTF-8. Generated output UUIDs/new PKs and
recorded_at are excluded. This is local replay authority, not portable business identity.

Sole writer `record_posting_extraction` authenticates and bounds input, then takes
Workspace gate → scoped source lock → source integrity/selectors/digest → operation
lookup. Exact replay returns original evidence before mutable source-conflict admission.
Changed valid payload returns 409 idempotency_key_reused; invalid input returns
400 invalid_posting_extraction; unauthorized/foreign/inconsistent scope returns 404.
Malformed retained representation returns 409 retained_source_invalid. New work uses
the existing 409 retained_source_ineligible conflict policy. Insert operation and all
outputs atomically. No later mailbox/Application/JobPosting locks or hidden retries.

Internal scoped reader and read-only admin expose evidence and current eligibility;
no public API. A subsequently conflicted source remains inspectable/exactly replayable
with source_eligible=False, never downstream authorization. Contention may require
explicit caller retry. This does not implement execution, task identity/dispatch or
exactly-once scheduling. Additive schema starts empty; no historical extraction inference.

### Durable posting items and initial associations — approved contract, 2026-09-28

RetainedPostingItem is one explicitly established posting occurrence within exactly
one canonical RetainedMessage, not a global vacancy, extraction observation,
JobPosting or PostingSource. Identity survives interpretation changes. It has an
integer PK, immutable callable UUIDv4 portable_id, protected source FK and creation
time. UUID uniqueness is source-scoped; portable reference includes Workspace
lineage + retained-message portable UUID + item UUID. No redundant Workspace/account
FK, descriptive fields, current pointer or lifecycle flags.

RetainedPostingItemAssociation is immutable initial assertion evidence, not guaranteed
real-world truth or an effective/current decision. A protected OneToOne output relation
allows at most one initial assertion; protected item and actor FKs preserve attribution.
Many outputs, including several in one extraction operation, may describe one item.
Item and output must resolve to the same retained source. The service and ordinary
model insertion enforce that invariant using persisted endpoints. Database checks
restrict mode to allocate_new/attach_existing, method to explicit_owner and version to 1.

The sole internal writer associate_posting_output requires a persisted authenticated
current Workspace owner. No staff override, actorless/system path or automatic parser
integration. It records the caller's deliberate assertion; authentication cannot prove
human review. allocate_new atomically creates the item and its first association;
attach_existing requires a same-source item. No canonical orphan-item allocator.
Unassigned output means unresolved; no ambiguity row or automatic first-observation
allocation. Labels, URL equality, positions, hashes and extraction versions never
establish continuity. Existing outputs serve as interpretation evidence without copies.

Output identity is the one-shot initial-decision key. Same allocation replays its original
item; same attachment replays its original association. Different mode/target/method/
version conflicts. A different currently authorized owner can replay, preserving the
original actor and timestamps. No RequestIntent or new caller key. Invalid shape gives
400 invalid_posting_item_association; missing/foreign/inconsistent endpoints give 404;
changed decision gives 409 posting_item_association_conflict. Existing retained source
integrity/ineligibility errors remain unchanged.

Writer order is bounded validation, atomic Workspace gate/ownership revalidation,
Workspace-scoped output lookup, derived source lock/integrity, item/output endpoint
validation, existing assertion lookup and replay/conflict, new-work source eligibility,
then atomic inserts. No item/output/mailbox/JobPosting/Application locks or hidden retries.
Integrity is required even for replay; later sticky conflict allows exact replay/read
with source_eligible=False but blocks new work. Insert failure leaves no orphan item.

Ordinary edits, replacement-instance writes, reparenting and deletion reject, with
routed write-database checks. QuerySet/bulk/raw SQL remain privileged maintenance
surfaces. Actor PROTECT also blocks deletion after ownership changes; generalized purge
must be separately designed. Corrections below preserve initial assertions and item
identity; split/merge lineage remains deferred. Ambiguous outputs may remain unassigned.

Owner-scoped readers expose optional initial association, item and bounded association
history ordered by (created_at, id), default 100/max 200. A validated item-scoped
(timestamp, id) cursor provides continuation, not a cross-page snapshot. No current
interpretation is selected or synthesized. Admin is privileged read-only inspection.
No public API. Additive postings 0005 starts empty; no historical backfill, JobPosting
mapping, PostingSource, parser execution, provider integration or automatic ingestion.

### Append-only posting-item corrections — approved contract, 2026-09-28

RetainedPostingItemCorrection appends explicit owner decisions to one immutable initial
association. It has a protected initial-association FK, caller-supplied RFC UUIDv4
operation_id, positive BigInteger revision, associate/withdraw mode, nullable protected
target item, protected actor, explicit_owner method, decision_version 1 and server
creation time. No redundant source/Workspace/output FK, expected-revision column,
mutable pointer or interpretation fields. Six constraints enforce scoped operation
uniqueness, scoped revision uniqueness, positive revision, mode/target shape, method
and version. Migration 0006 creates only this empty table and its constraints.

No initial association means effective item/revision None; corrections reject with
initial_association_required. Initial-only means revision 0 and initial item, without
persisting a revision-zero row. Each successful correction appends expected_revision+1;
associate selects the same-source target, withdraw selects None. Numeric revision,
never timestamps, determines effect. Old items and their UUIDs survive zero effective
membership. Membership is not lifecycle or current descriptive interpretation.

The sole internal writer correct_posting_item_association authenticates the persisted
current Workspace owner, validates bounded UUID/revision/mode/target shape, then uses
atomic Workspace gate/ownership revalidation → scoped output → derived source lock
and integrity → initial/target source consistency → operation lookup. Changed valid
payload under a used UUID conflicts before chain/stale checks. Shared chain validation
precedes exact replay; new work then checks expected revision, source eligibility,
no-op, increment capacity and insertion. No extra endpoint locks or hidden retries.

Operation identity is scoped to initial association and binds mode, target/null,
expected revision (stored revision minus one), method and version. Actor is attribution,
not replay identity. A later owner may replay without rewriting actor/time. Exact replay
returns the historical correction plus separately resolved current effective state;
old operations never reapply. Initial AssociationResult.item remains the historical
initial target; use the correction-aware reader for effective membership.

For a new UUID, association to the already-effective target or withdrawal while already
withdrawn returns 409 posting_association_unchanged: no row, revision advance or UUID
reservation. A future intentional request should use a new UUID. Exact successful
replay precedes this test. expected_revision is an actual integer, excluding bool,
in 0..9223372036854775807; new work at the upper bound returns
posting_correction_revision_exhausted, while exact replay still works.

Malformed input returns 400 invalid_posting_item_correction; missing/foreign endpoints
return non-leaking 404. Other 409 codes are idempotency_key_reused, stale_revision,
posting_association_history_invalid and existing retained_source_invalid/ineligible.
Invalid representation/digest/receipt provenance blocks reads and replay. Sticky conflict
allows reads/exact replay with source_eligible=False but blocks every new correction,
including withdrawal. Source eligibility is not downstream authorization.

One resolver validates persisted initial endpoints, count/min/max contiguity and every
correction's method/version/mode/target/source in a captured revision prefix. Corruption
fails closed, never repairs. Ordinary model insertion validates persisted routed-write
endpoints, UUID, next revision and shape without relying on full_clean; ordinary edits,
replacement saves, reparenting and deletion reject. Database uniqueness is final
protection; direct model writes are not an independent concurrent-write protocol.
Privileged bulk/QuerySet/raw SQL remain maintenance bypasses, not tamper-proof auditing.

Owner-scoped effective reads return output, optional initial assertion, effective item,
revision, decision type/reference and current eligibility. History uses numeric revision,
default 100/max 200, and cursor (output, initial association, through_revision,
last_revision); subsequent pages use last < revision <= through. Appends do not change
that captured prefix. Readers do not write or select descriptive interpretation.
Admin remains privileged read-only inspection. No public API, parser, PostingSource,
JobPosting write, automatic split/merge or historical inference is introduced.

### Initial PostingSource mapping — approved contract, 2026-09-28

PostingSource is an explicit owner assertion that one durable RetainedPostingItem
corresponds to and supplies provenance for one existing JobPosting. It is scoped
identity-mapping evidence, not global vacancy equivalence, descriptive interpretation,
automatic dedupe, allocation or canonical ingestion authority. One item has zero/one
immutable initial mapping; one posting may have many source items. Retained-message
many-to-many posting provenance is expressed through these items.

The row has integer PK, item OneToOne PROTECT, posting and actor PROTECT FKs,
explicit_owner method, decision_version 1 and server creation time. Item uniqueness
and two policy checks are the complete semantic constraints. No mapping UUID, operation
UUID, revision, mode, redundant Workspace/source FK, output/decision binding, mutable
state or descriptor snapshot. Portable references translate existing item/JobPosting
endpoint identities; database PKs are not portable. Migration 0007 starts empty.

Sole internal writer attach_posting_source accepts actor, Workspace, item ID and posting
ID. Item identity is the one-shot decision key. Same target/policy replays original
mapping/actor/time; changed target/policy gives 409 posting_source_conflict. Actor is
attribution, not replay identity, so a later owner may replay. No allocation mode.

Order: persisted current-owner authorization → bounded IDs → atomic Workspace gate
and owner revalidation → scoped item → derived source lock/integrity → posting/account
scope → existing mapping and persisted endpoint validation → replay/conflict → new-work
source eligibility → insert. Source and posting/account must belong to the authorized
Workspace; source mailbox scope/provider must agree. Retained source account need not
match posting account. No descriptor/output/mailbox/Application locks or hidden retry.
FK integrity protects endpoint deletion races; database failures are not success.

Malformed IDs and missing/foreign/inconsistent endpoints use non-leaking 404. Reader
navigation errors use internal 400 invalid_posting_source. Invalid source representation,
digest or receipt provenance blocks read/replay/write through existing integrity helpers.
Sticky conflict permits read/exact replay with source_eligible=False but blocks new mapping
with retained_source_ineligible. Source integrity precedes replay; replay/conflict precedes
new-work eligibility. Source eligibility is not evidence sufficiency or downstream authority.

Ordinary insertion validates persisted routed-write endpoint scope, mailbox/provider
consistency, persisted actor and exact policy, without requiring full_clean. Current-owner
authorization/content admission belong to the service. Ordinary edits, replacement-instance
saves, reparenting and deletion reject; bulk/QuerySet/raw SQL remain privileged bypasses.

Zero effective outputs neither erase identity nor prevent an explicit mapping. Later
output remap/withdrawal never changes, deactivates, deletes or transfers PostingSource.
There is no item-wide membership revision; no evidence-set snapshot/support flag is
synthesized. Initial mapping is historical assertion only. Future mapping correction/
effective-state authority must precede canonical ingestion, dedupe, descriptor projection,
allocation or automated evidence consumers. Inspection/tests/read-only admin are allowed.

Owner-scoped read_initial_posting_source returns item, optional initial_source/posting,
source_eligible and replay indicator. list_initial_posting_sources returns initial entries,
default 100/max 200, ordered by PK, cursor (posting ID, last mapping ID), query id > last.
Cursor must belong to the posting. This is keyset navigation, not snapshot isolation;
later appended rows may appear. Returned endpoints/source integrity are validated.
No current/effective mapping or interpretation is exposed. Admin disallows all mutation.

New/dismissed/saved/converted postings are eligible targets; those transitions preserve
mapping. PROTECT intentionally blocks mapped posting/item/actor deletion and account
cascades reaching a mapped posting; Workspace deletion may also be blocked. Disconnect
retains accounts and mappings. Existing Workspace DELETE may surface an unhandled
ProtectedError; translation, account decoupling, posting Trash and generalized purge are
separate work. No reference is weakened to CASCADE. No historical inference/backfill.

### PostingSource corrections and effective mapping — approved contract, 2026-09-28

PostingSourceCorrection appends explicit owner decisions to an immutable initial
PostingSource. The initial row remains historical evidence and anchors revision 0;
no revision-zero event is inserted. Corrections use contiguous revisions 1..N,
associate/withdraw modes, caller-supplied RFC UUIDv4 operation_id, nullable protected
JobPosting target, protected actor, explicit_owner method, decision_version 1 and
server creation time. Initial-source FK is PROTECT. Six database constraints enforce
chain-scoped operation/revision uniqueness, positive revision, mode/target shape,
method and version. Additive postings 0008 starts empty; no backfill or initial-schema
change. No mutable current-state row, redundant item/source/Workspace FK, expected
revision column, timestamp ordering or interpretation field.

Sole internal writer correct_posting_source accepts actor, Workspace, item_id,
operation_id, expected_revision, mode and optional target_posting_id. Ordering is
persisted current-owner/input validation → atomic Workspace gate/ownership recheck →
scoped item and retained-source lock/integrity → initial assertion validation → target
scope → operation lookup/payload collision → validated chain → exact replay → expected
revision → source eligibility → no-op → capacity → append. No extra endpoint locks or
hidden retries. SQLite lock refusal remains caller-retry behavior with the same UUID
and payload. Constraints protect collisions; direct model insertion is not a separate
concurrent-write protocol.

Operation identity is (initial_source, operation_id), binding mode, target/null,
expected revision (stored revision minus one), method and version. Actor is attribution,
not replay identity. Exact replay returns the original correction/actor/time plus
separately resolved current effective state, even after later events. A later current
owner may replay; no ownership-transfer workflow is introduced. Changed valid payload
uses idempotency_key_reused. A new request must match current revision. Associate to
the effective target or repeated withdrawal rejects with posting_source_unchanged,
without reserving UUID/revision. Returning to a former target appends a new event.
Expected revision is an actual integer in 0..9223372036854775807; new work at capacity
rejects with posting_source_revision_exhausted, but exact replay still succeeds.

Existing JobPosting targets only: posting and posting.account must belong to the
source's authorized Workspace, but need not match the retained source account.
Initial and every historical correction endpoint are validated from persisted rows.
New/dismissed/saved/converted targets remain eligible. Remapping never mutates the old
or new posting, descriptors, conversions or unrelated provenance, allocates a posting,
executes parsing/ingestion, or selects an interpretation. Zero-effective-output items
remain valid; output→item correction never appends or modifies mapping decisions.

Source representation/digest/provenance corruption fails closed for reads/replay/new
work. Sticky conflict permits reads and exact replay with source_eligible=False, but
blocks all new events, including withdrawal. Initial scope/policy retains not_found /
posting_source_conflict behavior. Missing initial assertion uses
initial_posting_source_required; stale revision uses stale_revision. Invalid command
shape/navigation uses invalid_posting_source_correction (400). Correction prefix gaps,
invalid policy/shape or historical target scope use posting_source_history_invalid
(409), never a fabricated withdrawn state. Source errors retain existing codes.

One alias-aware resolver reloads persisted initial endpoints, captures count/min/max
revision boundary, validates contiguity and every event's policy/shape/target account
scope, and derives effective state by revision. Subsequent queries stay within the
captured prefix. Model insertion validates UUID, persisted actor/endpoints, bounds,
contiguous revision and actual state change on the supplied write alias. Ordinary
edits/replacement saves/reparenting/instance deletion reject through provenance guards;
privileged bulk/QuerySet/raw SQL remain maintenance bypasses, not tamper-proof auditing.

read_effective_posting_source returns item, initial_source, effective_posting,
effective_revision, decision_type/effective_decision, source_eligible and advisory
can_append_correction. Without initial mapping, revision/decision/target are None;
initial-only is revision 0; withdrawal has a correction revision/event and null target.
can_append_correction requires an initial mapping, eligible source and remaining
revision capacity; it does not authorize a particular request. Initial readers remain
historical. No reverse effective-posting listing is added.

list_posting_source_corrections returns ascending revisions, default 100/max 200,
through_revision, next_cursor and current source eligibility. Cursor is (item ID,
initial_source ID, through_revision, last_revision); pages use last < revision <= through.
Identity/shape/bounds and positive boundary existence are checked. Revision 0 is a valid
empty prefix. Later appends are excluded. This freezes decisions, not current source
eligibility, ownership or posting descriptors. Admin is privileged read-only inspection.

Historical posting/anchor/actor references remain PROTECT even after remap/withdrawal;
account/Workspace cascades may be blocked. Purge, deletion-error translation, account
redesign, portability, PostgreSQL operation, production-scale optimization and canonical
consumers remain separately authorized work. No API/frontend or legacy changes.

### Retained posting interpretation selection — approved contract, 2026-09-29

RetainedPostingInterpretationDecision anchors directly to RetainedPostingItem. It
selects one whole retained output through its initial RetainedPostingItemAssociation,
without a redundant output FK or composed descriptor object. Empty history is revision
0/unresolved; the first actual decision is revision 1. There is no initial interpretation
assertion, mutable state row, Meta.ordering or timestamp ordering authority.

Fields are protected item, caller UUIDv4 operation_id, positive signed-64-bit revision,
select/withdraw mode, nullable protected selected_association, nullable nonnegative
signed-64-bit membership_revision, protected actor, explicit_owner method, version 1,
and server created_at. Six constraints enforce item-scoped operation/revision uniqueness,
positive revision, exact select/witness versus withdraw/null shape, method and version.
Only automatic FK and unique indexes are used. Additive postings 0009 creates an empty
interpretation table; no backfill or changes to existing tables.

A membership witness names initial association revision 0 or its correction prefix N.
Every historical selection validates that prefix, including initial policy/mode, and
requires its effective item to equal the interpretation item. This proves logical
membership; canonical serialization establishes that the witness was current at append.
Current membership revision differing from the recorded witness makes a selection stale,
even after an away-and-back correction. Reaffirming the same output at its newer current
witness appends a meaningful decision. Membership changes never append interpretation
history. Invalid historical witnesses are corruption, never normal staleness.

The new interpretation module validates complete persisted extraction evidence without
changing extraction contracts. It bounds output reads to MAX_OUTPUTS+1, checks exact
contiguous stored positions, portable UUIDv4 identities, snapshot version, fields,
metadata, timestamp and input specification; resolves selectors against retained content;
and reconstructs the existing envelope and source identity for payload-digest comparison.
Source identity is workspace_id, retained_message_id, retained_message_portable_id,
representation_version and content_digest. Corrupt unselected sibling outputs invalidate
the batch. Validation covers all referenced selections in the captured interpretation
prefix, including selections preceding withdrawal. Only per-call caching is allowed;
there is no parsing, evidence repair or mutation.

Sole command decide_posting_interpretation accepts actor, workspace, item_id, operation_id,
expected_revision, mode, output_id and expected_membership_revision. Ordering is owner/
bounded-input validation → atomic Workspace gate/ownership recheck → scoped item/source
lock and integrity → requested endpoint → operation lookup/payload collision → validated
history/evidence → exact replay → interpretation revision → source eligibility → current
membership/witness/target → no-op → capacity → append → current result. No hidden retries
or posting/mapping locks. Current membership revision mismatch precedes target mismatch.
Cross-workspace/source endpoints return not_found; same-source wrong/withdrawn membership
returns posting_output_not_member; absent initial association is posting_membership_required.

Operation identity is (item, UUID), binding mode, output/null, expected interpretation
revision (stored revision minus one), expected membership revision/null, method and version.
Actor is attribution only. Exact replay preserves the original actor/time and returns that
immutable decision plus freshly resolved current state, even if stale or superseded.
It never reapplies the selection. Future current owners may replay old operations; former
owners cannot access them. New requests reject stale_revision/stale_membership_revision.
Unresolved withdrawal, repeated withdrawal and the same output/witness reject with
posting_interpretation_unchanged without reserving UUID or revision. New work at capacity
rejects posting_interpretation_revision_exhausted; exact replay remains available.

Invalid command/navigation uses invalid_posting_interpretation (400). Interpretation
history corruption uses posting_interpretation_history_invalid (409); invalid persisted
extraction evidence uses posting_interpretation_evidence_invalid (409). Existing source
integrity, eligibility and membership-history errors remain in use. Changed operation
payload uses idempotency_key_reused before replay or stale checks. Sticky source conflict
allows validated reads/replay but blocks new select and withdraw; source corruption fails
all validated surfaces. No automatic repair path is introduced.

read_posting_interpretation returns a frozen result: item, revision, latest_decision,
state, selected_output, recorded_membership_revision, current_membership_revision,
applicable_output, source_eligible and advisory can_append_decision. States are exactly
unresolved, withdrawn, selected, stale. Stale retains selected evidence but has no applicable
output; unresolved/withdrawn have neither. Corruption is an exception. Eligibility is
separate from membership applicability; advisory append permission reflects eligibility
and revision capacity, not waiver of command validation.

Effective and history readers use a short atomic Workspace/source boundary for coherent
interpretation and membership observation. SQLite's Workspace gate executes a no-op update;
these reads preserve domain state but are not SQL-select-only. History returns frozen
page metadata and recorded witness rows, ordered by revision, default 100/max 200 with
limit+1. Cursor (item_id, through_revision, last_revision) fixes the validated interpretation
prefix, excluding later appends; it does not freeze current source eligibility. History
rows have no live applicability annotation. Effective reads supply live applicability.

Ordinary model insertion validates persisted evidence, contiguous revision, current witness,
actor and actual state change on the supplied write alias. Ordinary updates, replacement-PK
saves and instance deletion reject; protected historical references survive withdrawal.
Bulk/QuerySet/raw operations remain privileged bypasses, not tamper-proof auditing. Admin
is inspection-only, with no add/change/delete/actions.

Interpretation works before mapping and independently of mapping creation, remap,
withdrawal/restoration or mapping corruption. Multiple items mapped to one posting retain
independent item-level interpretation authority; this layer does not select a posting-level
winner (the separately approved arbitration layer is described below). Retained fields are
source/title/company/location/salary/employment_type, with existing null/blank and length
semantics preserved. There is no retained URL. Descriptor length mismatch belongs to later
projection. No JobPosting allocation, descriptor projection, ingestion, membership/mapping
write, conversion/lifecycle mutation, API/frontend or legacy change is authorized here.

### Posting-level interpretation arbitration — approved contract, 2026-09-29

This layer requires explicit owner selection of the exact retained item interpretation
that supplies descriptive authority for one existing JobPosting. Zero, one or many
candidates all leave revision 0 unresolved until an explicit decision. No ranking,
recency heuristic, fallback, transfer, automatic reactivation or descriptor projection.
This extends the preceding item-level slice's boundary; item interpretation remains
independent of mapping and does not itself confer posting-level authority.

JobPostingInterpretationDecision inherits insertion-only PostingItemProvenance. Fields:
posting (PROTECT, interpretation_decisions), caller-supplied operation_id UUID (no default),
revision PositiveBigInteger, mode select/withdraw (max 16), nullable selected_interpretation
(PROTECT, posting_decisions), nullable initial_source (PROTECT, interpretation_decisions),
nullable mapping_revision PositiveBigInteger, actor (PROTECT,
job_posting_interpretation_decisions), method explicit_owner (max 32, not editable),
decision_version 1 (PositiveSmallInteger, not editable), created_at auto-now-add and
implicit BigAutoField ID. No Meta.ordering, mutable current pointer, copied item/output/
interpretation revision or descriptor snapshot. Timestamps have no ordering authority.
Revision range is 1..9223372036854775807, mapping witness range 0..that maximum.

Six constraints: job_post_interp_operation unique(posting, operation_id),
job_post_interp_revision unique(posting, revision), job_post_interp_positive (revision
at least 1), job_post_interp_selection (select requires all three witness fields,
nonnegative mapping revision; withdraw requires all null), job_post_interp_method and
job_post_interp_version fix policy. Migration 0010 depends on postings 0009 and swappable
user, creates one table with normal FK/unique indexes; no data operation or backfill.
Existing postings naturally resolve revision 0/unresolved.

Every historical selection reloads both witnesses: initial_source.item must equal the
selected interpretation's item. Existing mapping resolver through recorded mapping_revision
must target the posting anchor. Existing item-interpretation resolver through the exact
selected revision must return that select event and validate its historical membership
and complete extraction envelope/digest, including unselected sibling evidence. No duplicate
digest logic or reparsing. Invalid historical witnesses are corruption, never normal stale.
Per-call mapping/interpretation caches include identity and prefix revision; extraction
validation is deduplicated only within the call.

The command decide_job_posting_interpretation accepts actor, workspace, posting_id,
operation_id, expected_revision, mode, item_id, expected_interpretation_revision and
expected_mapping_revision. Select needs a positive item ID, interpretation revision at
least 1, mapping revision at least 0; withdraw needs all candidate fields null. Bounded
actual integers reject bool; operation UUID must satisfy existing canonical v4 validation.
An absent/inaccessible exact (item, interpretation revision) endpoint is not_found;
an existing older endpoint yields stale_interpretation_revision during new-work checks.

Ordering: authorize current owner/bounded input → atomic Workspace gate/owner recheck →
scoped posting → capture posting-history boundary/discover sources → ascending source
locks/integrity → requested endpoints → posting-scoped UUID lookup/payload collision →
validate captured history/dependencies → exact replay with fresh state → expected posting
revision → relevant source eligibility → current mapping witness/target → current item
interpretation/membership applicability → no-op → capacity → one event → fresh result.
After valid mapping history, stale_mapping_revision precedes job_posting_item_not_mapped.
Current item withdrawal or membership staleness gives job_posting_interpretation_not_applicable.
Initial mapping absence gives job_posting_mapping_required. No hidden retry loop.

The serialization boundary for commands and both readers is one atomic transaction:
Workspace gate first, then deduplicated retained sources locked in ascending numeric ID
order. Source discovery includes every captured historical selected interpretation's item,
every captured initial mapping anchor's item, and the requested candidate item. Discovery
is not validation; all cross-item/source links are validated afterward. No newly discovered
source lock is acquired later; no item, mapping or descriptor locks. SQLite's gate is a
no-op Workspace update: reads preserve domain state but are not SQL-SELECT-only.

Operation identity is (posting, UUID), binding mode, item, exact interpretation revision,
mapping revision, expected posting revision (event revision minus one), method and version.
Actor is attribution, not payload identity. Exact replay preserves original row/actor/time,
validates historical dependencies and returns fresh live applicability without advancing
witnesses or reselecting. Later current owners can replay; former owners cannot. Changed
valid payload is idempotency_key_reused before stale checks. Endpoint and source-integrity
checks still precede operation lookup according to the ordering above.

Replacement checks only the new candidate source's sticky-conflict eligibility. Older
valid conflicted sources do not prevent eligible replacement. Withdrawal checks the latest
selected source and is blocked by its sticky conflict, even when authority is stale.
Reads and exact replay are permitted during sticky conflict. Corruption in any dependency
required by the captured history prefix blocks all validated operations; no repair/fallback.

Effective states are unresolved, withdrawn, selected, stale. Latest withdrawal has no
selected references/witnesses. Historical selected evidence remains visible when stale.
Stale reasons accumulate as an immutable tuple in order: mapping_revision_changed,
interpretation_revision_changed, membership_revision_changed. Effective reads always check
the current membership of the historically selected output, even when current item
interpretation selects another output or withdraws. Mapping away-and-back stays stale.
Membership changes require item-level reaffirmation before posting reselection. Source
conflict is separate: selected can coexist with source_eligible=False and no applicable
output; conflict never invents a stale reason. Corruption raises an exception, not a state.

The frozen effective result exposes posting, revision, latest_decision, selected_item,
selected_interpretation, selected_output, initial_source, recorded/current mapping,
interpretation and membership revisions, state, stale_reasons, source_eligible,
applicable_output, can_append_revision and can_withdraw. Eligibility is None without a
selected source. Append advisory reflects capacity only; withdrawal advisory requires
latest select, eligible source and capacity, not absence of staleness. Applicable output
requires all witnesses current and an eligible source.

History returns only frozen decisions tuple, through_revision and next_cursor; no aggregate
source eligibility across multiple sources. Cursor (posting_id, through_revision,
last_revision), actual integers, default 100/max 200, limit+1, ascending revision. Validate
posting, bounds, last<=through and existence of positive through; zero prefix is valid.
Validate the entire captured prefix, exclude later posting appends and do not attach live
lower-layer applicability to individual history rows.

Unresolved/repeated withdrawal and identical interpretation/anchor/mapping witness are
job_posting_interpretation_unchanged, reserving neither UUID nor revision. A newer valid
interpretation or mapping witness is meaningful. Capacity failure is
job_posting_interpretation_revision_exhausted. Narrow errors are 400
invalid_job_posting_interpretation and 409 job_posting_interpretation_history_invalid;
other new conflicts above use 409. Reuse not_found, idempotency_key_reused, stale_revision,
retained_source_invalid/ineligible and existing mapping, interpretation, membership and
extraction-evidence integrity errors.

Ordinary insertion validates persisted scope/actor, contiguous revision, historical and
current witnesses and actual state change using only the supplied write alias. Ordinary
updates, replacement-PK saves and instance deletion reject. Admin disables add/change/
delete/actions. Protected posting, interpretation, initial source and actor references
survive withdrawal; transitive evidence protection remains. Privileged coherent bulk/raw
rewrites are outside these guards, and purge/cascade handling remains separate.

Only new arbitration events are domain writes. No JobPosting allocation, descriptor
mutation/normalization/truncation/composition, URL fabrication, projection snapshots,
source mapping/correction, item interpretation, membership, extraction, ingestion/parser,
conversion/lifecycle, candidate enumeration, API/frontend or legacy changes. Existing
JobPosting descriptor admin behavior is unchanged. Projection needs separate authorization.


### Descriptor projection authority — approved contract, 2026-10-03

`JobPostingDescriptorProjection` is an immutable event plus atomic materialization
of exactly `source`, `title`, `company`, `location`, `salary`, `employment_type` on
an existing JobPosting. It binds one exact JobPostingInterpretationDecision and
retains an exact six-key snapshot. No allocation, fallback, automatic reprojection,
clearing, transfer, projection withdrawal, parsing, normalization or reconciliation.
URL, dedupe, portable/runtime identity, account/workspace, email metadata, status,
saved state, conversions and timestamps are outside materialization authority.

The PostingItemProvenance subclass has BigAuto ID; protected posting (reverse
`descriptor_projections`), arbitration_decision (same reverse name) and actor
(reverse `job_posting_descriptor_projections`); caller UUIDv4 operation_id without
implicit default; PositiveBigInteger revision; JSON snapshot; Char64
expected_descriptor_digest; fixed Char32 method `explicit_owner`; fixed positive
small projection_version 1; auto-created timestamp. No Meta.ordering, mutable
pointer, mode, redundant evidence FK or second digest. Constraints are
job_post_proj_operation unique(posting,operation_id), job_post_proj_revision
unique(posting,revision), job_post_proj_positive revision>=1, job_post_proj_method
and job_post_proj_version. Python enforces contiguous signed-64-bit revisions,
canonical UUID and lowercase SHA256 syntax. Only normal FK/unique indexes.

Migration 0011 depends on postings 0010 and the swappable user. One additive table,
no JobPosting alteration, widening or data operation. Existing postings have empty
projection history. PROTECT may block posting/account/workspace/user deletion;
future purge remains separate. JSON snapshots require no further protected FK.

Retained snapshots reuse extraction_contract.validate_fields: exact key set,
supported source string, five nullable strings, valid Unicode and retained byte
limits. Destination character limits are additionally 64/255/255/255/255/64 in
field order above. Capacity failures report field names and limits, never values,
and reserve no event, revision or UUID. Preserve null, blank, whitespace, case and
Unicode exactly; no coercion or truncation, even on permissive SQLite.

Current-value precondition is SHA256 of canonical JSON
`{"descriptor_digest_version":1,"fields":{...six current columns...}}`.
Canonical JSON sorts keys recursively, uses separators comma/colon, ensure_ascii
false, allow_nan false and UTF-8; digest is 64 lowercase hex characters. Current
columns are not subjected to retained vocabulary/byte limits. The matched caller
precondition is persisted on the event. The immutable snapshot reconstructs the
post-write digest; the precondition does not prove/reconstruct prior values.
A→B→A is undetectable when final values match: no descriptor-history counter exists.

Ownership is existence of any projection event, independent of history validity,
latest applicability, withdrawal, drift or sticky conflict. Ordinary event save,
including create and replacement-PK save, always rejects; inherited deletion rejects.
A private canonical append helper deliberately uses base-model insertion only
inside the same validated transaction as six-column QuerySet.update. Exactly one
posting must update; fresh reread must equal snapshot or the transaction rolls back.
No public bypass flag or ambient context exists. Privileged bulk/raw writes remain
maintenance bypasses, not supported authority commands.

Existing descriptor-writing JobPosting saves resolve the write alias and effective
write set before loading deferred fields, serialize Workspace then posting, compare
persisted identity and protected values and hold serialization through save. Changed
owned descriptors raise ValidationError code descriptor_projection_owned. Explicit
status/saved-only writes and deferred saves not writing descriptors remain allowed.
Full stale-instance saves cannot overwrite protected values. Equal protected values
are allowed. Identity guards remain intact; dedupe is never recomputed by save.

Ingestion preserves parser/positional URL/incoming dedupe calculation. Per-output
atomic Workspace gate precedes posting lookup/lock; account scope is revalidated.
Missing rows retain creation semantics. Existing unprojected rows retain descriptor
updates; projected rows preserve all six while existing URL/email metadata behavior
continues. Global unique dedupe is the final safeguard. Cooperating ingestion calls
serialize; unrelated bypass-writer races can surface IntegrityError. No hidden retries
or message-wide atomicity. Serialization does not invent actor authorization for this
existing internal account-based ingestion function.

Admin keeps six descriptors editable before projection and read-only afterward; URL
stays editable. POST serialization precedes form construction and validation. The
inline form rejects submitted protected descriptor keys once ownership exists,
including keys excluded by dynamic readonly fields, with a non-field reload error.
Privileged admin need not be Workspace owner. Model save is final enforcement.
Projection provenance uses the existing no-add/change/delete/actions admin pattern.

Command project_job_posting_descriptors accepts actor, workspace, posting_id,
operation_id, expected_projection_revision (0..MAX), expected_arbitration_revision
(1..MAX), expected_descriptor_digest. Actual integers reject bool; canonical UUIDv4
contract is reused. Caller supplies no descriptor content. Exact arbitration endpoint
is (posting,revision). New work needs the current exact selection, current mapping,
item interpretation and historically selected output membership, valid complete
retained evidence and eligible current selected source.

Ordering: authorize/bounded inputs → atomic Workspace gate/owner recheck → scoped
posting lock → capture boundaries → discover/deduplicate/sort all source IDs → source
locks → exact requested endpoint → operation lookup/payload collision → history and
dependency validation → replay → expected projection revision → expected arbitration
revision/applicability → current source eligibility → derive/validate snapshot and
capacity → compute/compare current descriptor digest → no-op → revision exhaustion
→ append → six-column materialization → fresh verification/result → commit.
Capacity precedes stale descriptor precondition. No late source lock or hidden retry.

Discovery covers all referenced arbitration prefixes through their recorded revisions,
including selected interpretation item and initial mapping item source references,
plus current arbitration for commands/effective reads. Corrupt cross-anchor references
are discovery data, never authority. Reuse arbitration Dependencies, _source_ids,
resolve_chain and _state under one context; do not invoke public readers or repeatedly
acquire arbitration contexts. History-only reads exclude later arbitration dependencies.
SQLite Workspace gates are no-op writes; coherent readers preserve domain state but
are not SQL-SELECT-only. Conversion and existing arbitration retain compatible gate
ordering. Caller-held row-first locks are outside the writer contract.

Historical projection validation checks posting, UUID, contiguous revision, policy,
actor existence, exact same-posting arbitration FK/prefix and exact validated output
snapshot, capacity and digest syntax. Later authority changes do not corrupt history.
Corrupt required old evidence fails closed; valid old sticky conflict does not prevent
projection under a different eligible current selection.

States are unprojected, projected and stale. Ordered reasons:
arbitration_revision_changed; arbitration_not_applicable; descriptor_drift.
A valid replacement alone supplies the first reason. The second reflects recorded
selection lower-layer staleness or unresolved/withdrawn/stale current arbitration.
Expose recorded lower-layer and current arbitration reasons separately. Drift is
current six columns differing from immutable latest snapshot, without guessing actor
or cause. Sticky conflict alone adds no stale reason: state can remain projected,
source_eligible false and applicable_snapshot null. No automatic descriptor rewrite.

Operation identity (posting,UUID) binds exact arbitration, predecessor projection
revision, expected descriptor digest, method/version; actor is attribution only.
Exact replay validates history and returns original event plus fresh state, never
materializing, even after later projection/arbitration, drift or conflict. Changed valid
payload is idempotency_key_reused before stale checks. First equal-value projection
is meaningful; identical latest authority/snapshot/current columns is unchanged.
URL-only changes remain unchanged. New authority with equal values or explicit drift
repair is meaningful. Rejected work reserves no UUID/revision.

New errors: 400 invalid_job_posting_projection; 409
job_posting_projection_history_invalid, projection_capacity_exceeded,
stale_projection_revision, stale_arbitration_revision,
job_posting_projection_not_applicable, stale_descriptor_digest,
job_posting_projection_unchanged, job_posting_projection_revision_exhausted.
Reuse NotFound, idempotency_key_reused and lower evidence/history/eligibility errors.

Frozen effective result includes posting/revision/latest event, recorded arbitration,
detached immutable projected/current snapshots, current digest/drift, current arbitration
revision/state/reasons, recorded authority reasons/source eligibility, projection state/
reasons, applicable snapshot, can_append_revision and can_project. Advisories do not
promise a future caller's preconditions match. History returns events tuple, through
revision and next cursor (posting,through,last); ascending, default100/max200, strict
integer limits, limit+1, entire prefix validated, positive boundary existence checked,
zero empty prefix allowed, later appends excluded. No live per-row applicability or
aggregate source eligibility.

Allocation, API/frontend, candidate enumeration, manual override events, purge,
provider integration, field widening, PostgreSQL operational validation, legacy cutover
and historical reconciliation remain excluded. Existing consumers display stored
materialized values even when authority later becomes stale.

### Canonical JobPosting allocation — approved bounded contract, 2026-10-04

`allocate_job_posting(actor, workspace, item_id, operation_id,
expected_interpretation_revision)` is an explicit owner-only, item-local one-shot
creation command. It atomically inserts a new JobPosting, its initial PostingSource,
and JobPostingAllocation. It never parses, fetches providers, creates Applications,
automatically arbitrates/projects, discovers semantic duplicates or attaches existing.

JobPostingAllocation has BigAuto PK; protected OneToOne posting (`allocation`), item
and initial_source (`job_posting_allocation`); protected interpretation_decision,
account_binding and actor FKs (`job_posting_allocations`); caller UUIDv4 operation_id
without default; fixed Char32 explicit_owner method; fixed positive small version 1;
auto created_at. OneToOne uniqueness is sufficient; UUID is nonunique and item-scoped.
Checks are job_post_alloc_method and job_post_alloc_version. No revision, snapshot,
withdrawal, duplicate portable identity or mutable pointer. Runtime ordinary saves,
replacement inserts and instance deletion reject. Private validated base insertion
is confined to the canonical atomic operation; bulk/raw maintenance remains a bypass.

New work requires current selected/applicable item interpretation, current membership
witness, complete valid extraction evidence, eligible source, no earlier allocation,
and no initial PostingSource ever (including withdrawn/remapped history). It derives
account from the source mailbox's current AccountMailboxBinding; workspace/provider
must agree throughout. Missing binding fails; disconnected/blocked status is allowed.
No credentials are inspected. Binding PROTECT preserves allocation-time routing only,
not historical fetch identity. Account deletion can consequently be blocked; credential
disconnect remains allowed. Purge and unbound-source allocation remain separate.

The posting receives a generated portable UUID and reserved key
`retained-allocation:v1:<item database PK>` (maximum 42 characters). Six descriptors,
URL and optional email metadata start null; status/new and saved/False use defaults.
message_id is the exact retained locator_value. Persisted locator tuple is revalidated:
gmail_message_id / graph_immutable_id / imap_uid, valid nonempty Unicode without NUL,
512 UTF-8 bytes, provider folder/stability and IMAP UID/UIDVALIDITY bounds. Every valid
locator fits the destination's 512-character capacity; never truncate/hash/coerce.
The value is convenience metadata, not a complete provider-fetch/thread identity.

Ordinary creation/mutation into the reserved prefix raises
job_posting_allocation_namespace_reserved, except an allocated row retaining its key.
Existence of any allocation protects dedupe changes with
job_posting_allocation_identity_owned, even if history is malformed. Preserve effective
update_fields/deferred/explicit-empty semantics, identity checks and projection guards.
Key-writing existing saves serialize Workspace then posting. Descriptor ownership
still begins only at first projection; manual/admin edits before then remain allowed.
Ingestion preserves six descriptors if either allocation or projection exists, using
existence only; URL/email metadata behavior is unchanged. Its SHA keys remain separate:
similar real-world jobs may become distinct postings. No cross-pipeline semantic merge.

Order: authorization/bounded input -> atomic Workspace gate -> scoped item -> optional
existing posting lock -> source lock -> allocation lookup/history validation/replay ->
reject initial mapping -> interpretation revision/applicability -> source eligibility
-> locator -> account binding -> global reserved-key collision -> posting insert ->
shared private initial mapping insert -> allocation insert -> persisted verification.
Never lock an existing posting after source. No item locks or hidden retries. Unique
constraints backstop the workspace/source serialization. Unsupported bypass-writer
IntegrityError rolls back the entire transaction; no querying a broken transaction.

Replay validates historical integrity first, then different UUID is already-allocated;
same UUID/different valid interpretation revision is idempotency_key_reused; exact
match returns identical immutable facts without writes. Same UUID on different items
is permitted. Current owner may replay while original actor/time remain. Later source
conflict, interpretation change, mapping correction or disconnect do not invalidate
historical admission. Historical validation resolves exact interpretation prefix,
membership/extraction evidence, locator, initial mapping and binding/account scope;
checks policy/UUID/actor/key; it does not require current descriptors or applicability.
Coherent privileged history rewrites are not cryptographically detectable.

Readers by posting and item return frozen detached scalar records, allocation=None
for existing authorized endpoints without provenance, NotFound for foreign/missing
endpoints. No pagination or current mapping state. Remap leaves original posting and
allocation intact, can leave an orphan and never allows reallocation for that item.
Arbitration starts unresolved at revision 0 and projection history remains empty;
existing explicit arbitration then projection works unchanged.

Errors: 400 invalid_job_posting_allocation; scoped 404; 409
job_posting_allocation_history_invalid, job_posting_already_allocated,
retained_item_initial_mapping_exists, stale_interpretation_revision,
posting_interpretation_not_applicable, job_posting_allocation_account_unavailable,
job_posting_allocation_key_conflict; reuse idempotency_key_reused and retained evidence/
eligibility errors. Key collision reveals no conflicting posting/workspace identity.
Migration 0012 creates only the empty allocation table; depends on postings 0011,
email_sync 0007 and swappable user. No backfill or existing schema alteration.
Commands use default-DB authority helpers; historical validators honor explicit alias.
Public API/frontend, cutover, URL enrichment, widening, cleanup/purge and PostgreSQL
operational validation are excluded.

### Retained Posting Review Orchestration — approved contract, 2026-10-04

A stateless postings-specific review_retained_posting command uses RetainedPostingItem
as its unit, delegates attach_existing or allocate_new, then optional explicit posting
selection and optional projection. Projection requires same-bundle selection and binds
the exact returned decision revision. Caller operation IDs, expected revisions and
descriptor digest are never silently refreshed. Initial attach has no UUID; allocation,
selection and projection use distinct caller UUIDv4 values. No orchestration UUID.

Frozen slotted MappingRequest, SelectionRequest, ProjectionRequest and
RetainedPostingReviewCommand DTOs have strict parsing/revalidation. Unknown fields,
invalid phase combinations, boolean/noncanonical revisions, invalid UUID/digest,
duplicate normalized UUIDs and allocation/selection interpretation mismatch reject
before phases with 400 invalid_retained_posting_review. Zero revisions remain valid
where the underlying authority permits them.

The default connection must be outside atomic and have autocommit enabled, checked
before database-backed authorization; otherwise 400
retained_posting_review_transaction_context_invalid. No TestCase escape. No outer
transaction, new locks, retries or compensation: public canonical phases commit
independently and each reauthorizes. Review orchestration is replay-safe/resumable,
not globally atomic. Earlier decisions survive later failure.

RetainedPostingReviewResult contains detached receipts and phase progress. Canonical
APIException failures retain status, recursive code/detail in a frozen snapshot within
an ordinary RetainedPostingReviewPhaseError chained to the original exception.
Unexpected command errors have conservatively unknown outcome; receipt failure after
successful return retains completed/replayed status. Later requested phases remain
unattempted; absent phases are unrequested. No post-commit receipt lookup is performed.

Retry exact original phase IDs/CAS inputs after uncertainty; completed phases replay.
Known uncommitted changed intent can use a new operation ID. Initial attach replay
never restores corrected mapping, and allocation replay remains its original posting
P after remapping to Q. No implicit redirect: Q work and phase-only follow-up use
existing explicit commands. No-op errors remain errors, not invented replays.

The composed reader returns immutable advisory observations of item interpretation,
initial/effective mapping, allocation origin, target arbitration and projection plus a
final mapping observation. Target observations retain their posting ID and mapping
revision anchor. changes_detected flags mapping or observed arbitration-revision
mismatch; false does not prove a global snapshot. No broad can_* admission flags,
extra locks, current-state persistence or parallel history validator.

No new review identity/model/migration, high-level durable interaction audit,
Application/disposition side effect, automatic correction, candidate discovery,
semantic dedupe, API/frontend, provider fetching/cutover or cleanup. The caller retains
the original bundle for continuation. SQLite tests do not prove PostgreSQL operations.
See [orchestration review](DJANGO_RETAINED_POSTING_REVIEW_ORCHESTRATION.md) for exact
DTOs, error/receipt fields and validation evidence.

### Content and relationships

Messages remain transient until needed for retained evidence, Discovery/review,
or Posting sources. Do not persist irrelevant observations or a whole mailbox.
Already-retained relevance processing should be replayable without routine refetch.
Initially store approved textual representation in PostgreSQL: subject; structured
From/Sender/Reply-To/To/Cc/available Bcc; ordered/repeated Date, Message-ID,
In-Reply-To, References and selected MIME/charset headers; provider timestamp
metadata; readable decoded text and original HTML within configured limits.
Do not retain raw MIME or attachment bodies by default. Explicit later attachment
ingestion creates its own governed Document/source relationship.

Preserve HTML as source but render only sanitized derivatives: disable scripts,
forms, event handlers, unsafe URLs, remote images/tracking. Sanitizer upgrades do
not rewrite original content. Complete, partial/truncated, unavailable, conflict
states must be honest, including truncation reason/location when known. Extraction
and evidence generation must know when content is incomplete.

Preserve header-sent, genuine provider-received/internal, observation, and retention
times separately under Topic 3. Never backfill Outlook/IMAP header Date as verified
receipt. Legacy PDF-only evidence stays a Document; do not reverse-engineer a body
and claim original source recovery. Missing source is explicitly unavailable.

ApplicationMessage is many-to-many, unique per Application/source (plus purpose
if multiple purposes are required). Application owns link, not source. Discovery
references source; candidates are suggestions, dismissal is review state. PostingSource
supports many-to-many postings/sources without content-based posting identity.
Thread hints preserve supporting provenance where known. All endpoints must be
same-Workspace across every execution surface.

EvidenceGeneration identifies Application + retained source + purpose, not filename,
Document ID, renderer version, or time. Track current Document, terminal state, and
operational version/time. Each Application owns its own generated file. Retries
reuse generation and cannot restore/recreate intentionally trashed/purged artifacts.
Explicit regeneration needs the unresolved artifact policy in section 14.
Dismissal/disconnect never implies evidence deletion. Source purge checks all
surviving/restorable references; no automatic orphan deletion or generic Trash UI.

Backfill across accounts, matches, discoveries, thread hints, postings, and evidence
only when source identity is established. Metadata-only sources may preserve known
links. Preserve conflicting observations and existing relationships during staging;
no fabricated provider IDs, mailbox continuity, or external fetches in migrations.
Exports include approved content/provenance/relationships/terminal state, never
credentials or live authorization. Each launch provider separately validates locator,
reconnect, folder movement, timestamps, missing IDs, pagination/retry and thread semantics.

### Retained Application review disposition — approved bounded contract, 2026-09-26

Whole-review dismissal means the retained review is no longer an active Application-
association review. It is not candidate rejection, generic handled/accepted state,
source-global irrelevance, Trash, or deletion of sources, evidence or relationships.
Immutable RetainedApplicationReview and candidate snapshots remain provenance;
a separate mutable one-to-one disposition owns only dismissal and its revision.

Nullable `dismissed_at` represents active (null) or dismissed (timestamp); no redundant
boolean is stored. Missing disposition means active/revision 0 and creates no row on
read or restore no-op. First actual dismissal allocates revision 1. Restore clears
the timestamp, increments revision and retains the sidecar. Current-revision no-ops
preserve revision/timestamp. Check revision before no-op detection; stale requests
return `409 stale_revision`. One desired-state setter handles both actions, without
a toggle or required HTTP Idempotency-Key. Ordinary deletion must not reset history.
The timestamp records the current dismissal, not a complete transition audit log.

Disposition and review-mediated attachment serialize through the Workspace gate.
Check current disposition under that gate and hold it through relationship delegation.
A dismissed review cannot create a new Application/source pair (`409 review_dismissed`);
an existing canonical pair still delegates to `attach_message()` for current Trash/
source-conflict eligibility. Corrupt references reject, never authorize creation.
`attach_message()` remains the sole relationship writer; the direct relationship API
is independent of disposition. Attachment never dismisses or alters disposition.

If attachment wins serialization, its pair survives later dismissal. If dismissal
wins, subsequent new review-mediated attachment rejects. No source/review row lock
may precede Application locking in a conflicting order. Disposition itself does not
need Application/source locks or relationship writes. Source conflict permits dismiss/
restore. Application Trash/Restore and review disposition never update each other.
Zero, one and many relationships remain valid with either review disposition.

Expose explicit nested disposition in review list/detail and action responses. Keep
list defaults inclusive; disposition filtering/queue UX is deferred to frontend scope.
No data backfill or inference from legacy Discovery; historical reviews, sources,
observations, candidates, relationships and legacy state remain unchanged. This bounded
contract adds no candidate decisions, accept/create, detach, evidence generation,
PostingSource/ingestion, historical reconciliation, provider actions or generalized Trash.

### Retained review Create Application — approved bounded contract, 2026-09-26

Create Application is explicit new-attempt orchestration, not review acceptance,
handled state or dismissal. It uses the existing Application allocator/RequestIntent
and canonical `attach_message()` writer. Successful creation, source attachment,
immutable review-creation result and request completion commit atomically; a pending
confirmation may persist without allocation. No partial Application/link/result is
published. Review/source row locking must not precede Application locking; Workspace
serialization covers admission through final completion.

`RetainedReviewCreationResult` records protected review, one request intent, optional
candidate and one canonical ApplicationMessage, plus insertion timestamp and versioned
explicit-input snapshot. Many results per review are valid; each successful intent and
relationship has at most one result. The relationship supplies Application/source
identity. No redundant Workspace/Application/source identity or new portable UUID is
required. Ordinary result edits/deletion and admin mutation are prohibited. Protected
references do not implement purge: future purge must explicitly compact terminal replay
facts and remove descriptive provenance under its approved policy.

Inputs explicitly supply company and optionally role, manual status, Category and
candidate. Section is fixed to applications; absent/null Category means uncategorized.
Candidates are immutable suggestion provenance, not live field defaults; a removed or
trashed candidate target may still inform a creation if its remaining provenance is
valid. No email-derived status/date/activity or evidence generation is implied.
Snapshot version 1 retains only explicitly supplied validated company, role_label,
status, category_id and candidate_id, distinguishing omission/blank/null. It excludes
challenge, key, credentials, source contents and inferred defaults, and never becomes
editable Application truth or request identity authority.

Review creation has its own versioned RequestIntent digest binding Workspace, review
and explicit fields. Existing manual/posting digests remain stable. A fresh key cannot
bypass confirmation when prior review-created results, existing source relationships
or ordinary descriptive duplicate candidates exist. These signals remain distinct;
confirmation creates a new Application, never merges/reuses an attached one. Challenges
bind request identity, disposition revision, relevant result/link sets and displayed
state, duplicates and Category context. A dismiss/restore cycle stales old confirmation.

New work reads current disposition under the Workspace gate, without a caller revision;
dismissed review or ineligible source rejects. Completed replay reauthorizes and verifies
durable result integrity before returning the original result with current lifecycle and
disposition. It does not allocate, attach, reinsert or reapply new-work eligibility.
Missing completed result is corruption, never permission to repair/recreate. Application
Trash/Restore and review disposition preserve creation provenance independently.

Expose creation results on bounded review detail, separately from relationships and
disposition. List remains inclusive/lightweight; queue/filter UX is outside this slice.
No historical Discovery/result inference, backfill, posting/provider/legacy write,
PDF/evidence generation or generalized purge/export is authorized by this contract.

## 7. Topic 6 — Workspace scoping contract

Normal resources/actions use `/api/workspaces/{workspace_id}/...`, including object,
file, search, count, settings, review, import/export and operation URLs. Repeat Workspace
in object URLs even with global PKs. No backend mutable current/active Workspace.
No normal header/session/body alternate scope; reject conflicting redundant scope.
Normal payloads cannot assign owner/Workspace or move entities across Workspaces.

Lookup order: authenticate → authorized Workspace → lifecycle eligibility → scoped
object lookup → nested endpoint validation → service with resolved context. Do not
fetch unscoped objects then check. Same-owner Workspaces remain isolated for reads,
writes, references, counts, suggestions, files, caches and jobs. Nested Document
URLs validate both Workspace and Application parent. Ordinary synchronous bulk
mutations prevalidate every ID/state before any effect; reject mismatches rather
than silently skipping. Use bounded atomic database effects.

| Condition | Public contract |
|---|---|
| Missing/expired authentication | 401 authentication_required |
| CSRF rejection | 403 csrf_failed |
| Unknown/unowned/mismatched scoped resource | 404 not_found |
| Invalid payload/reference | 400 validation_error or generic unavailable-reference outcome without foreign details |
| Authorized lifecycle/duplicate/reconciliation conflict | 409 with specific code |

Verify framework configuration actually implements these distinctions. Same-origin
Django session auth and CSRF protect state changes, including login. Basic auth is
not normal production product access. Narrow unscoped endpoints: auth/session/CSRF,
Workspace selector/create, Workspace-addressed lifecycle, tenant-free health,
validated OAuth callbacks, internal admin/system scheduling. Selector is not an
all-workspace dashboard.

Creation derives scope from route; new Workspace owner derives from actor. Import
archive ownership is provenance only. Import-as-new establishes destination first.
Frontend per-tab route/hash-route is selection authority. User/tab sessionStorage
may assist navigation, never override route. No shared localStorage active selection
or sensitive payload cache. Clear prior-user context on session identity change.
Capture immutable Workspace/intent per request/retry; navigation never retargets a
write. Abort obsolete reads or ignore late responses by Workspace/navigation generation.

Cache keys include applicable actor, Workspace, query/resource, lifecycle visibility,
and content/derivation version. Hash is not authorization. Sensitive file/preview/export
access initially is authenticated and scoped; raw storage keys are not product IDs.
Later signed URLs require scoped issuance and honest bounded bearer lifetime, not
claims of immediate revocation.

OAuth attempts independently bind unguessable state, user/session, Workspace,
provider, PKCE where needed, safe return location, expiry and consumption/cancellation.
Callbacks resolve exactly one attempt, reject replay, revalidate actor/scope/lifecycle,
and return to bound Workspace. Concurrent tabs cannot overwrite one provider session
slot. Jobs persist immutable Workspace/actor/targets/intent and revalidate before
sensitive access and significant commits. Scope loss gives explicit result, not
retargeting. System scheduling can enumerate eligible workspaces but dispatches
scoped units; UI Sync all means selected Workspace only.

Staff/superuser never broadens normal product querysets. Admin is explicit privileged
access with scoped relationship validation, hidden credentials, lifecycle services,
and actor/Workspace mutation logs. User deletion cannot incidentally cascade Workspace
purge. Replace owner-wide paths workflow-by-workflow; migrate frontend, verify, disable
old write path. No singleton-workspace inference or fallback. Temporary read adapters
must be removed before legacy retirement.

## 8. Topic 7 — Import/export representation and reconciliation

### Modes and identity

Actor/workflow explicitly selects mode before mutation:

| Mode | Contract |
|---|---|
| Same-logical-Workspace restore | Empty/new recovery destination; preserve lineage and portable graph identities, relationships and direct/terminal states; local PKs may change |
| Legacy import | New target lineage where native lineage absent; preserve legacy identity through ImportSource, never claim legacy had a native UUID |
| Existing-Workspace reconciliation | Established mappings and reviewed field-aware plan, no silent overwrite |
| Independent copy | New Workspace and graph portable identities; remap relationships; preserve origin as provenance only |

Workspace portable identity is independent of PK, owner, name, path, and artifact.
No initial destructive restore over populated live Workspace. If active same-lineage
destination exists, require recovery/reconciliation rather than two active authorities.
Copy is a fork, never synchronization. Do not assign independent UUIDs mechanically
to joins: typed endpoint keys suffice for membership, overrides, source links where
no independent durable history is needed.

### Format and validation

Use explicit versioned manifest/data ZIP, not Django fixture/database dump. Manifest
records format major/minor, required features, snapshot ID, source lineage, operational
export time, completeness, entity/file counts, member sizes/SHA-256, exporter version,
and known source unavailability. Data groups encode entities and typed portable
references; files may use Document portable ID plus safe current filename. Exact
visible filename stays metadata; equal bytes never merge Documents or physical
ownership. Each imported Document gets its own governed storage object.

Use explicit supported-version adapters. Reject unsupported major/required semantics
before domain mutation; tolerate unknown optional fields only by format contract.
Checksums prove integrity, not source identity/authenticity/authorization. ZIP checksum
is never ImportSource identity. Validate paths, traversal, duplicate members, links/
special entries, compressed/uncompressed limits, entry counts/decompression exhaustion,
required files/checksums, portable uniqueness, relationship cardinality, same-Workspace
and terminal/lifecycle invariants. Imported text/HTML/filenames are untrusted.

Complete export must verify every required file; unreadable/missing content fails.
Diagnostic incomplete artifacts are labelled non-restorable and rejected by normal
restore. Explicitly unavailable original email content can be a complete known-state
representation when evidence/relationships are intact. Empty Categories are structured
records, not folders/placeholders.

Include Applications, Documents/files/overrides, Categories/membership, all manual/
legacy/suppression state, history with original known times/duplicates, retained bodies/
headers/availability/source identities, Discovery/thread/evidence relationships,
postings/sources/conversions, generation terminal state, settings/timezone, aliases,
sender rules and provenance mappings. Preserve settings card/link semantics without
assuming old group keys are Category IDs. Export derived state as comparison checkpoint;
rederive and report differences without fake history. Caches are rebuildable, not
canonical restoration data; retain unreconstructable known provenance as uncertain.

### Reconciliation and publication

ImportSource is persistent lineage; ImportRun is execution against mode/artifact.
New artifact normally means new run, not source. A trustworthy BASE is last applied
source state; compare semantically with LOCAL and INCOMING. Incoming unchanged keeps
local changes; local unchanged permits incoming proposal subject to protected rules;
both changed differently means conflict; missing trustworthy base forbids guessed
overwrite. Manual status/date/corrections, legacy-ambiguous dates, suppression, archive,
direct Trash, review decisions and terminal state are protected. Source absence is
not deletion of entities or relationships. Verified aliases only; terminal mappings
block routine resurrection and retain no purged payload.

Complete same-lineage exports include live, archived, direct/restorable Trash and
independently trashed descendants plus minimal terminal state. Do not flatten effective
Trash. Independent copies may preserve snapshot states under new identities.
Exclude tokens/passwords/keys, session/CSRF/OAuth attempt state, signed URLs, infrastructure
credentials and live authorization through an explicit allowlist. Restored mailbox
provenance is disconnected; reconnect is fresh authorization. Portable export is not
operational PostgreSQL/object-storage/configuration disaster-recovery backup.

Stages: validate → immutable/versioned plan → resolve/review conflicts → stage files
→ maintenance barrier → revalidate destination revision → bounded DB publication →
derive/verify. Plan binds mode, destination, lineage, artifact, expected revision,
mappings, creates/updates, protected choices, files, unresolved references and validation.
Approval applies to that plan; stale plans require recompute/review, not mutation of
approved intent. No normal half-import visibility. Keep database transactions out of
upload/decompression/hashing/storage/user-review waits. Track staged objects durably.

Export barrier captures consistent database/file state and prevents relevant mutations/
purge until verification; release safely on failure. Import barrier covers shortest
practical final window. Reads may show consistent pre-operation state. Block/wait
exports during active purge rather than snapshot mixed deletion state.

Before publication: validation does not mutate domain data; bounded DB failure rolls
back that unit; staging cleanup handles abandoned artifacts; cancellation exposes no
partial import. After publication, never blindly delete imported records as rollback;
use coordinated checkpoint recovery or reviewed compensation. Same-run retry resumes;
new run reconciles. Sensitive temporary archives use authenticated scoped access and
controlled retention. Original legacy folder/ZIP/database/evidence remains unmodified;
use snapshots/read-only adapters, not legacy helpers with migration side effects.
ZIP materialization/import time never substitutes for uncertain source timestamps.

## 9. Topic 8 — Idempotency strategy

Four independent identities: HTTP request, durable business operation, source mapping,
and worker attempt. New HTTP key does not authorize another posting attempt; source
existence does not prove downstream processing completed; task delivery is not new intent.

Clients generate one cryptographically random opaque Idempotency-Key before consequential
record/artifact allocation or destructive initiation. Retry preserves key, Workspace,
route/kind/targets/material payload/plan. New explicit intent gets a new key. Scope
normal uniqueness to durable actor + Workspace + key, not session cookie; replay always
reauthorizes. System operations use explicit system principal. Bind versioned canonical
digest to semantic fields, including omission/null/false, collection ordering, modes,
plan/challenge revisions, file-entry IDs/digests. Exclude cookies/CSRF/tracing/time.
Same key with changed intent returns 409 idempotency_key_reused.

RequestIntent holds minimal digest/context/state and linked result/operation, not full
sensitive bodies. Typed domain operations remain authoritative. Replay resolves original
effect with current authorized state: live/trashed result, minimal removed outcome,
or completed export with expired artifact. Never recreate because response is unavailable.
Detailed replay metadata defaults to 30 days after completion, configurable; compact
consequential key mappings remain through required lifecycle, normally Workspace purge.
Expiry never makes old keys reusable. Operational request records are not user history
or source/activity timestamps.

Duplicate/new-attempt challenge defaults to 15 minutes, configurable; binds actor,
Workspace, intent, candidates/revision. Atomically validate/consume and continue the
same intent. Expiry/material changes need renewed review, not automatic execution.
No reusable force flag. Explicit another-attempt intent creates new Application and
conversion; different HTTP key alone is insufficient. Discovery acceptance similarly
has durable acceptance result and requires explicit intent for another attempt.

Prefer desired-state setters with expected revision, not toggles. Current revision
applies/no-ops; changed revision gives 409 stale_revision. No-op causes no revision or
history churn. Keys optional for simple setters needing transparent lost-response
recovery; otherwise refetch uncertain outcome. Membership obeys Topic 4. Trash/restore
obey lifecycle revision and prior child state. Permanent purge requires frozen confirmed
scope and durable manifest; unexpected references cause conflict, not scope expansion.
OAuth single-use attempt supplies protocol identity without generic client key.

Sync separately tracks reconciliation and unfinished matching/review/posting/evidence
stages. Posting ingestion uses durable source-item mapping, not connection/company/title
or parser order; uncertain parser changes need reconciliation. Evidence generation
uses Application/source/purpose and terminal artifact state; renderer upgrades never
create automatic duplicates. Upload batch key plus stable entry IDs reconciles staged
successes; digests bind bytes, not global Document identity. Stage storage before bounded
DB publication and reconcile uncertain writes. Same ImportRun retries; new run reconciles;
export retry preserves original snapshot even after artifact expires.

PostgreSQL unique constraints enforce request/source/relationship/operation invariants;
row locks and bounded transactions protect mutable decisions. Define consistent lock
ordering; deadlock/serialization retries keep identity. No frontend button, process
mutex, cache, or Celery task ID is final authority. Domain operation and outbox commit
together; dispatcher may publish twice. Workers use attempts, leases and fencing.
Expired lease does not establish non-effect: reconcile uncertain storage/provider
outcomes before retry. Domain/source terminal deletion protection outlives replay-cache
expiration. Workspace purge removes its state; late scoped requests cannot recreate it.

## 10. Topic 9 — Async task/API contract

### Durable execution and public state

Keep business operation, outbox event, Celery delivery, worker attempt, and public
projection separate. PostgreSQL is authority; Redis result expiry or Celery success
is not business outcome. Shared envelope complements typed ImportRun, ExportOperation,
PurgeOperation, EvidenceGeneration, conversion, upload and sync records. Scope, kind,
target, intent, approved plan and idempotency binding are immutable; changed intent
requires new operation. Envelope supplies actor/system principal, state/typed phase,
revision, cancellation flag, factual progress, attempt/retry scheduling and safe result.

Public states: queued, running, retry_wait, awaiting_action, reconciling, succeeded,
partially_succeeded, failed, cancelled. Succeeded/partially_succeeded/cancelled are
normally terminal. Failed resumes only by permitted explicit recorded transition on
same intent. Never silently reopen completed/cancelled work. Retry_wait, awaiting_action,
reconciling are non-terminal. Cancellation requested is a flag, not completion.
Phase is workflow-specific (e.g. import validating/planning/staging/publishing/deriving/
verifying); no mandatory global phase enum. Outbox publication is internal diagnostics,
not competing public broker states.

Async acceptance: 202 plus Location and scoped operation representation containing ID,
kind/state/phase/revision, factual progress, allowed actions, result/error. Poll/list/
cancel/retry routes are `/api/workspaces/{workspace_id}/operations/...`. Poll GET returns
200 for successful retrieval even if business failed. All links remain scoped; no raw
storage or Celery access IDs. Authorization/replay always follows Topics 6–8.

### Workflow contracts

Bounded setters, membership, Archive/Trash/restore, creation/conversion/acceptance
are generally synchronous. Email sync, posting extraction, missing previews/extraction,
evidence generation, import/export, purge/storage cleanup, bulk repair, long upload
publication are async. Derivation uses the same bounded local service synchronously
or asynchronously. Normal GET never starts extraction, cache writes, evidence or sync;
return availability and already-started operation links. Creation success does not
claim pending evidence succeeded.

SyncAll parent records scoped child operations and their outcomes. Sync supports
explicit per-source/stage partial success: committed work survives later failure;
fetched count is not completed downstream count. Cursor advancement cannot abandon
unfinished retained-source processing. Scheduler creates durable scheduled identity
and prevents equivalent overlap; initial 15-minute cadence is configurable. Manual
and scheduled runs can differ but serialize safely per connection.

Upload entries stage independently/retry without duplication, but initial Document
publication is batch-level: no normal half-created batch. Import remains non-visible
until approved publication; after publish cancellation is not rollback. Complete export
requires consistent verified content/artifact; missing required files is failed, not
partial backup. Expired artifact leaves succeeded operation with unavailable artifact;
new export requires new intent. Evidence generation success requires verified governed
artifact, not renderer invocation. Purge success requires complete confirmed cleanup.

### Cancellation, retries and operations

Cancel cooperatively before external access where practical, between bounded units,
before publication and irreversible cleanup. Completion may win cancellation race;
report actual result. After irreversible purge begins, cancel is unavailable: finish,
retry or reconcile frozen scope. No process kill implies business rollback.

Retry only explicitly transient network/provider/rate-limit/storage/database conditions,
with bounded backoff/jitter/provider guidance. Invalid input, revoked/disconnected access,
stale plans, lost authorization, source conflict and uncertain effects are failed,
awaiting_action or reconciling, not blind retry. Reconciling is first-class for possibly
completed external effects; inspect known identities/checksums/state before repeating.

OperationAttempt tracks operation, lease owner/expiry, fence, heartbeat, start/finish
and outcome. Commit only under current fence; operation/attempt staging prevents stale
workers overwriting published external artifacts. Lease expiry permits takeover but
never proves no prior effect. Outbox event and operation commit atomically; dispatch
ack loss/duplicate delivery safe through durable identity, not solely on_commit.

Polling initially starts around 2 seconds, backs off toward 10 with jitter/server guidance,
pauses/slows for hidden tabs/action states, stops on terminal state, refreshes on focus/
network recovery. These are configurable defaults, not protocol invariants. Reload
recovers scoped recent/unfinished operations; no sensitive localStorage result cache.
Progress reports unit/completed/failed/skipped/pending/total-if-known/bytes/last meaningful
time and determinate state. No invented percentages. Partial success only where contract
permits permanent mixed outcomes, not unfinished staging/purge/export/import.

Public error: stable code, safe message, retryability, next action and correlation ID.
No raw exceptions, credentials, email bodies, provider payloads, signed URLs/storage keys
or foreign identifiers. Protected logs correlate Workspace/operation/attempt/outbox/category
without duplicating sensitive content. Detail/progress retention defaults ~30 days after
completion; export artifacts ~7 days, configurable. Compact consequential results persist
for accepted lifecycle. Never silently expire unfinished work. Temporary cleanup is not
user Trash expiration.

Workspace Trash stops ordinary work at safe boundaries and requires explicit email
resume after restoration. Maintenance may wait/revalidate; purge permits only confirmed
cleanup, not broad processing. Late ordinary jobs cannot write into purged Workspace.
A minimal short-lived purge receipt outside deleted graph is actor/admin-principal-bound,
opaque Workspace/operation identity plus minimal status/timestamps only. No names/content,
restoration authority, source mapping, or ghost Workspace. After deletion, use a narrow
receipt reference, never surviving general Workspace operation API. Account/privacy
policy may remove receipt sooner; exact short retention configurable.

Production roles: web, workers, Beat/scheduler, outbox dispatcher, recovery loop.
Packaging may combine safe lightweight loops, responsibilities stay distinct. PostgreSQL
is authoritative; Redis transport/results optional operational convenience. Bounded
capacity-separated queues prevent long imports/storage/purge starving ordinary work.
Graceful restart preserves outbox/queued/retry work, recovers expired leases and fences
old workers. Do not depend on Redis result history. Replace old synchronous sync,
direct delay and Beat write paths; disable/drain or safely reject old deliveries before
new authority. Provider fetch/normalize happens outside long transactions; bounded
source commits/checkpoints follow. Real production-component validation is mandatory.

## 11. Cross-topic ownership/reference table

PK means normal runtime identity; portable identities are Workspace-scoped except
Workspace lineage. Logical keys avoid unnecessary join UUIDs. FK spelling does not
supersede the lifecycle service rules.

| Record | Lifecycle owner/root | Portable/source identity | Containment versus reference and deletion effects |
|---|---|---|---|
| Workspace | Protected User ownership; lifecycle root | Workspace lineage UUID; PK runtime | Purge all owned graph; no incidental User cascade |
| Application | Workspace | PK + portable UUID; source mappings | Owns Documents/overrides/history; not Category or source |
| Category | Workspace | PK + portable UUID; category mappings | Owns organizational metadata/memberships, never Applications |
| CategoryMembership | Endpoint-owned relationship in Workspace | Application/Category portable endpoints | One per Application; endpoint purge removes link only |
| Document | Application, same Workspace | PK + portable UUID | Owns file/override/exclusive artifacts; shared source is reference |
| RetainedMessage | Workspace | PK + portable UUID; strong source identities | Survives individual link purge; required references block source purge |
| ApplicationMessage | Application | Application/source/purpose | Link removal never automatically removes retained source |
| Discovery/review | Workspace | PK; durable review identity/source reference | Candidates not ownership; dismissal preserves source |
| JobPosting | Workspace | PK + portable UUID; source-item mappings | Dismissal not deletion; conversion does not own Application |
| PostingSource | Posting relationship in Workspace | Posting/source endpoints | Link removal never automatically purges source |
| PostingApplicationConversion | Posting/Workspace | Durable conversion/operation identity | Application FK can null; terminal outcome survives target purge |
| EvidenceGeneration | Application/Workspace | Application/source/purpose | Owns logical generation state; Document purge leaves replay protection |
| ImportSource | Destination Workspace | Source lineage registration | Owns mappings, not mapped domain entities; terminal mapping may survive target |
| ImportRun | Destination Workspace | Durable run/plan identity | Staging cleanup separate from published domain ownership |
| RequestIntent | Workspace, actor/system scope | Scoped key + versioned intent digest | Operational link, not owner of created content |
| Durable/public Operation | Workspace; public projection not separate owner | Operation ID and typed intent | Typed rules govern effect; no deletion of targets by generic operation cleanup |
| OperationAttempt | Durable operation | Attempt ID/fence | Execution metadata, never a new business intent |
| PurgeOperation | Workspace until purge; narrow external receipt afterward | Frozen confirmed operation/manifest | Deletes true owned scope only; never broadens references into ownership |

## 12. Migration safety

Distinguish normal schema additions from data backfills, populated intermediate
upgrades, and legacy import. Preserve existing PK/FKs unless a specific accepted
migration requires otherwise. Add nullable/transitional fields and backfill verified
portable IDs/mappings before required constraints/authority cutover. Inventory consumers
before dropping source_relpath, FolderOverride, old account/message metadata or posting
links. Remove old authorities only after replacement reads/writes and rollback needs
are verified; never run permanent parallel writes.

Populated databases require inventories and rehearsals independent of fresh-schema
tests. `documents 0002` deletes/recreates DocumentOverride under a historical no-data
assumption; older populated states need explicit preservation before that path.
Do not fabricate request IDs, provider IDs, dates, lineage, conversions, manual intent,
source bodies, or status transitions. Known unknowns remain explicit. No external
mailbox fetch inside schema/data migration; no source-mutating legacy helper calls.

Before material real-data repair/backfill, comparison plans show stored/proposed values,
source, precision, confidence, manual/automatic/legacy/unknown mode, conflicts, mappings,
relationships and file availability. Source-level and target-level uncertainty are
reported, not guessed. Writing a migration or accepting design does not authorize
real-data changes. Preserve original local sources and rollback artifacts through
cutover acceptance. Implementation remains separately authorized.

## 13. Verification requirements

| Layer | Required evidence |
|---|---|
| Unit/service | Deterministic derivation, ownership, state setters, semantic comparisons, conflict/replay logic, redaction |
| Model/schema migration | Constraints, unchanged populated PK/FKs, honest backfill, terminal state, lock/fence invariants |
| API/contract | Session/CSRF/errors, explicit scope, nested references, bulk atomicity, challenges, polling/actions |
| Integration/workflow | Full browser/import/email/evidence/lifecycle flows, repeat effects, partial stages, restoration and failure boundaries |
| Operational/production | Actual services/providers, concurrency, crashes, restart recovery, capacity, coordinated backups/restoration |

Mandatory scope fixture: actor owns A and B; second actor owns C. Verify positive
and negative access in lists, objects, nested relationships, counts/search/files,
OAuth attempts, workers, replay and late frontend responses.

Crash tests include lost response after commit; simultaneous same-key create; changed
payload; new key without new-attempt authority; challenge races/stale revision; partial
upload; storage success before DB publication; DB/outbox commit before publish; duplicate
publish; expired lease with old worker alive; existing source with unfinished stages;
Trash/purge before replay; Workspace purge before late jobs. Test Category purge leaves
Applications/files discoverable, and parent restore preserves independent child Trash.

Exercise all four import modes for counts, identities, relationships, checksums, manual/
ambiguous dates, history, repeated attempts, Categories, retained/unavailable content,
conversions, terminal state, secret exclusions, derivation and repeat/failure/cancellation.
Support historical format fixtures and representative large Workspace rehearsals.

Automated unit/integration success does not establish operational validation of
PostgreSQL concurrency, Redis redelivery, Celery workers, Beat, outbox/recovery loops,
object storage, production session/CSRF, actual provider locator/reconnect behavior,
deployment drains/restarts, or coordinated backup/restore. Validate each enabled provider
with appropriate test accounts and real components. Record operational evidence separately
from suite counts. The [Status](DJANGO_MIGRATION_STATUS.md) checkpoint
`c71f6cdcf183a4e76333b2c62582b8ecfdb1fc68` separately records real PostgreSQL evidence
for exercised retained-extraction/retention Workspace-gated scenarios only. This does
not establish unexercised subsystem behavior or production readiness. No tests were
run for this documentation reconciliation.

## 14. Explicit unresolved/deferred items

### Requires explicit decision before implementation

- Evidence regeneration artifact behavior: replacement versus governed supersession.
  Retry identity is settled; artifact behavior must not be chosen silently.

### Implementation/operational details still to determine or validate

- Provider-specific locator guarantees, reconnect and timestamp behavior.
- Posting source-item reconciliation examples/rules within accepted identity boundaries.
- Exact field names/model decomposition where multiple schemas satisfy the contracts.
- PostgreSQL lock ordering outside the exercised extraction/retention cooperating
  boundary, including other subsystems, callers outside that boundary and untested
  multi-Workspace ordering; production load/contention, worker queue/concurrency sizing
  and deployment/runtime behavior. Bounded evidence is recorded in Status, not a
  universal concurrency guarantee.
- Retention configuration values within the accepted configurable policies.
- Exact API spelling and archive serialization subdivision.
- Hosting vendor/infrastructure specifics and validated launch-provider subset.

These are not reopened product decisions. No additional design topic or implementation
is authorized here. Existing product deferrals remain in Decisions: frontend modernization,
public onboarding, offline synchronization, new desktop wrapper, whole-mailbox retention,
automatic Trash expiration and broader event lifecycle are not added to this scope.

### Application edit-concurrency prerequisite — approved 2026-11-22

UI-04C.1 adds a dedicated server-maintained application edit revision and atomic
expected-revision enforcement for guarded overrides. Existing unversioned clients
retain last-write-wins compatibility while invalidating older guarded submissions.
Native editing must use the required-version service; category and lifecycle
revisions remain separate. The field scope, writer participation, 409/503 behavior,
no-op semantics and compatibility limits are defined in
[Application edit revisions](DJANGO_APPLICATION_EDIT_CONCURRENCY.md).
This does not authorize native editing UI, label-editing APIs or new status policy.
Code and fresh verification determine implementation, recorded separately in Status.
