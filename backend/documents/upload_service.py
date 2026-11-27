"""Single durable upload authority. Object I/O is always outside DB transactions."""
from datetime import timedelta
import json
import random
import time
import uuid
from contextlib import contextmanager

from botocore.exceptions import BotoCoreError, ClientError
from django.db import transaction
from django.db.models import Max, Q
from django.utils import timezone
from rest_framework.exceptions import NotFound
from applications.creation import digest, lock_workspace, validate_request_key
from applications.models import Application
from core.lifecycle import require_live
from core.models import ApplicationRequestIntent
from .models import Document, DocumentExtraction, UploadAttempt, UploadBatch, UploadEntry
from .extraction import EXTRACTOR_VERSION, SUPPORTED_TEXT_EXTENSIONS, prepared_document_key, prepared_hash_key
from .services import classify_doc_type
from .upload_storage import StorageUncertain, upload_storage
from .upload_validation import MiB, UploadError, validate_files

TERMINAL = {'succeeded', 'cancelled', 'failed'}
LEASE_SECONDS, HEARTBEAT_SECONDS = 120, 15
NAMESPACE = uuid.UUID('160dbedf-3a56-4753-80cd-c4f4f35e5ce0')


class InputRequired(Exception):
    def __init__(self, entry_id):
        self.entry_id = entry_id


def _automatic_retry(error):
    if isinstance(error, ClientError):
        return error.response.get('Error', {}).get('Code') in {
            'RequestTimeout', 'SlowDown', 'ServiceUnavailable', 'InternalError',
            '500', '502', '503', '504', '429'}
    if isinstance(error, UploadError):
        return False
    return isinstance(error, (OSError, StorageUncertain, BotoCoreError))



def _authorize(actor, workspace, application_id, live=True):
    if not actor.is_authenticated or not actor.is_active:
        raise NotFound()
    # Do not trust a caller's cached owner_id or mutable Workspace object.
    if not type(workspace).objects.filter(pk=workspace.pk, owner_id=actor.pk, owner__is_active=True).exists():
        raise NotFound()
    app = Application.objects.filter(pk=application_id, workspace=workspace).first()
    if app is None:
        raise NotFound()
    if live:
        require_live(app)
    return app


def _get(actor, workspace, batch_id, live=False):
    batch = UploadBatch.objects.select_related('request_intent__actor', 'request_intent__workspace').filter(
        pk=batch_id, request_intent__actor=actor, request_intent__workspace=workspace,
        application__workspace=workspace).first()
    if batch is None:
        raise NotFound()
    _authorize(actor, workspace, batch.application_id, live=live)
    return batch


@contextmanager
def _gate(actor, workspace, batch_id, live=False):
    with transaction.atomic():
        lock_workspace(actor, workspace)
        batch = _get(actor, workspace, batch_id, live)
        Application.objects.select_for_update().get(pk=batch.application_id, workspace=workspace)
        batch = UploadBatch.objects.select_for_update().get(pk=batch.pk)
        yield batch


def _touch(batch, **changes):
    for name, value in changes.items():
        setattr(batch, name, value)
    batch.revision += 1
    batch.save()


def _pending_bytes(actor, workspace):
    batches = UploadBatch.objects.filter(request_intent__actor=actor, request_intent__workspace=workspace)
    attempts = UploadAttempt.objects.filter(entry__batch__in=batches).exclude(state='published').exclude(cleanup_state='cleaned')
    physical = sum(attempts.values_list('size', flat=True))
    missing = UploadEntry.objects.filter(batch__in=batches.exclude(state__in=TERMINAL), attempts__isnull=True)
    return physical + sum(missing.values_list('size', flat=True))


def _reserve(actor, workspace, application_id, key, files):
    manifest = []
    for ordinal, file in enumerate(files):
        entry_id = uuid.uuid5(NAMESPACE, f'{actor.pk}:{workspace.pk}:{key}:{ordinal}')
        manifest.append({'id': str(entry_id), 'ordinal': ordinal, 'filename': file.filename,
                         'ext': file.ext, 'size': file.size, 'sha256': file.sha256})
    binding = digest({'version': 1, 'kind': 'upload', 'actor': actor.pk, 'workspace': workspace.pk,
                      'application': application_id, 'entries': manifest})
    with transaction.atomic(durable=True):
        lock_workspace(actor, workspace)
        _authorize(actor, workspace, application_id)
        intent = ApplicationRequestIntent.objects.filter(actor=actor, workspace=workspace, key=key).first()
        if intent:
            if intent.kind != 'upload' or intent.digest != binding:
                raise UploadError('idempotency_key_reused', 409)
            return UploadBatch.objects.get(request_intent=intent)
        open_count = UploadBatch.objects.filter(request_intent__actor=actor, request_intent__workspace=workspace).exclude(state__in=TERMINAL).count()
        if open_count >= 4 or _pending_bytes(actor, workspace) + sum(f.size for f in files) > 256 * MiB:
            raise UploadError('upload_capacity', 429)
        intent = ApplicationRequestIntent.objects.create(actor=actor, workspace=workspace, key=key, digest=binding, kind='upload')
        batch = UploadBatch.objects.create(request_intent=intent, application_id=application_id,
            receiving_expires_at=timezone.now() + timedelta(hours=24), next_action_at=timezone.now() + timedelta(hours=24))
        received_at = timezone.now()
        for row in manifest:
            UploadEntry.objects.create(batch=batch, first_received_at=received_at, **row)
        return batch


def _admitted(batch, *, receiving, now):
    """Admission is authority, not a side effect of acquiring a lease.

    A missing-input transfer is an explicit receipt of the original bytes, not
    permission to resume a held processing failure or exhausted retry budget.
    """
    if batch.state in {'retry_wait', 'reconciling'}:
        # A crashed owner's heartbeat schedule is not a retry backoff. The
        # lease expiry itself controls takeover; _claim still rejects live leases.
        return batch.lease_owner is not None or (batch.next_action_at is not None and batch.next_action_at <= now)
    if batch.state == 'queued':
        return not receiving and (batch.lease_owner is not None or batch.next_action_at is None or batch.next_action_at <= now)
    if batch.state == 'running':
        return not receiving and batch.lease_owner is not None
    if batch.state == 'awaiting_action' and batch.phase == 'receiving' and batch.retry_count <= 3:
        if batch.error_code == '':
            # Initial input, or reconciliation of a killed receiving owner.
            return receiving or batch.lease_owner is not None
        if receiving and batch.error_code == 'upload_incomplete':
            return not UploadAttempt.objects.filter(entry__batch=batch, state='writing').exists()
    return False


def _claim(actor, workspace, batch_id, *, receiving=False):
    with _gate(actor, workspace, batch_id, live=True) as batch:
        if batch.state in TERMINAL:
            return None
        now = timezone.now()
        if batch.receiving_expires_at <= now and batch.phase == 'receiving':
            return None
        if not _admitted(batch, receiving=receiving, now=now):
            return None
        if batch.lease_expires_at and batch.lease_expires_at > now:
            raise UploadError('upload_busy', 409)
        if not receiving and batch.phase == 'receiving' and batch.state != 'reconciling' and batch.lease_owner is None:
            return None
        if batch.lease_owner is not None:
            batch.retry_count += 1
            if batch.retry_count > 3:
                _touch(batch, state='awaiting_action', error_code='recovery_exhausted',
                       lease_owner=None, lease_expires_at=None, fence=batch.fence + 1, next_action_at=None)
                return None
        owner = uuid.uuid4()
        _touch(batch, lease_owner=owner, lease_expires_at=now + timedelta(seconds=LEASE_SECONDS),
               heartbeat_at=now, fence=batch.fence + 1, next_action_at=now + timedelta(seconds=LEASE_SECONDS))
        return owner, batch.fence


def _check(batch, lease):
    if (batch.lease_owner != lease[0] or batch.fence != lease[1] or not batch.lease_expires_at
            or batch.lease_expires_at <= timezone.now() or batch.cancellation_requested or batch.state in TERMINAL):
        raise UploadError('stale_upload_attempt', 409)


def _heartbeat(actor, workspace, batch_id, lease):
    last = [0.0]
    def beat(force=False):
        if force or time.monotonic() - last[0] >= HEARTBEAT_SECONDS:
            with _gate(actor, workspace, batch_id, live=True) as batch:
                _check(batch, lease)
                _touch(batch, heartbeat_at=timezone.now(), lease_expires_at=timezone.now() + timedelta(seconds=LEASE_SECONDS),
                       next_action_at=timezone.now() + timedelta(seconds=LEASE_SECONDS))
            last[0] = time.monotonic()
    return beat


def _release(actor, workspace, batch_id, lease, **changes):
    with _gate(actor, workspace, batch_id) as batch:
        _check(batch, lease)
        _touch(batch, lease_owner=None, lease_expires_at=None, **changes)


def _check_attempt(entry, attempt, workspace_id, application_id):
    prefix = f'u/{workspace_id}/{application_id}/'
    if (attempt.entry_id != entry.pk or attempt.sha256 != entry.sha256 or attempt.size != entry.size
            or not attempt.object_key.startswith(prefix) or attempt.temporary_key != attempt.object_key + '.part'):
        raise NotFound()


def _stage_entry(actor, workspace, batch_id, entry, file, lease, storage, beat):
    beat(force=True)
    # Reconcile all previous effects before considering a fresh immutable attempt.
    attempts = list(entry.attempts.exclude(state__in=['retired', 'published']).order_by('-generation'))
    selected = None
    for attempt in attempts:
        _check_attempt(entry, attempt, workspace.pk, entry.batch.application_id)
        receipt = storage.inspect(attempt, beat)
        if receipt:
            with _gate(actor, workspace, batch_id, live=True) as batch:
                _check(batch, lease)
                attempt.state, attempt.receipt = 'verified', receipt
                attempt.save(update_fields=['state', 'receipt'])
                UploadEntry.objects.filter(pk=entry.pk).update(selected_attempt=attempt, state='verified')
                entry.attempts.exclude(pk=attempt.pk).exclude(state='published').update(state='retired', cleanup_state='pending')
            selected = attempt
            break
        # Absence is not proof that a delayed writer cannot finish. Retire its
        # identity before allocating a different key; cleanup installs deny markers.
        with _gate(actor, workspace, batch_id, live=True) as batch:
            _check(batch, lease)
            UploadAttempt.objects.filter(pk=attempt.pk).update(state='retired', cleanup_state='pending')
            UploadEntry.objects.filter(pk=entry.pk, selected_attempt=attempt).update(selected_attempt=None, state='missing')
            _touch(batch, cleanup_state='pending')
    if selected:
        return
    if file is None:
        return
    with _gate(actor, workspace, batch_id, live=True) as batch:
        _check(batch, lease)
        if _pending_bytes(actor, workspace) + (entry.size if entry.attempts.exists() else 0) > 256 * MiB:
            raise UploadError('upload_capacity', 429)
        generation = (entry.attempts.aggregate(value=Max('generation'))['value'] or 0) + 1
        attempt_id = uuid.uuid4()
        key = f'u/{workspace.pk}/{batch.application_id}/{attempt_id.hex}{entry.ext}'
        if len(key) > 100:
            raise UploadError('unsupported_object_identity', 409)
        attempt = UploadAttempt.objects.create(id=attempt_id, entry=entry, generation=generation, object_key=key,
            temporary_key=key + '.part', size=entry.size, sha256=entry.sha256, fence=lease[1])
    receipt = storage.write(attempt, file.stream, beat)
    with _gate(actor, workspace, batch_id, live=True) as batch:
        _check(batch, lease)
        attempt.state, attempt.receipt = 'verified', receipt
        attempt.save(update_fields=['state', 'receipt'])
        UploadEntry.objects.filter(pk=entry.pk).update(selected_attempt=attempt, state='verified')
        entry.attempts.exclude(pk=attempt.pk).exclude(state='published').update(state='retired', cleanup_state='pending')


def accept_upload(*, actor, workspace, application_id, key, files):
    _authorize(actor, workspace, application_id)
    if not isinstance(key, str) or not key:
        raise UploadError('upload_identity_required')
    validate_request_key(key)
    files = validate_files(files)
    batch = _reserve(actor, workspace, application_id, key, files)
    if batch.state in TERMINAL:
        return read_batch(actor=actor, workspace=workspace, batch_id=batch.pk)
    if batch.phase != 'receiving':
        # A replay observes already staged work; it cannot reset retry budgets or
        # automatically resume an explicit-review state.
        return read_batch(actor=actor, workspace=workspace, batch_id=batch.pk)
    lease = _claim(actor, workspace, batch.pk, receiving=True)
    if lease is None:
        if batch.receiving_expires_at <= timezone.now():
            raise UploadError('upload_expired', 409)
        return read_batch(actor=actor, workspace=workspace, batch_id=batch.pk)
    beat = _heartbeat(actor, workspace, batch.pk, lease)
    deadline = time.monotonic() + 45
    try:
        storage = upload_storage()
        for entry, file in zip(batch.entries.order_by('ordinal'), files, strict=True):
            if time.monotonic() >= deadline:
                raise StorageUncertain('Staging budget exhausted')
            _stage_entry(actor, workspace, batch.pk, entry, file, lease, storage, beat)
        complete = not batch.entries.exclude(state='verified').exists()
        _release(actor, workspace, batch.pk, lease, state='queued' if complete else 'awaiting_action',
                 phase='preparing' if complete else 'receiving', error_code='', next_action_at=timezone.now())
    except (OSError, StorageUncertain, UploadError, BotoCoreError, ClientError) as error:
        _record_failure(actor, workspace, batch.pk, lease, 'upload_incomplete', receiving=True, automatic=_automatic_retry(error))
    except Exception:
        _record_failure(actor, workspace, batch.pk, lease, 'staging_failed', automatic=False)
    return read_batch(actor=actor, workspace=workspace, batch_id=batch.pk)


def _snapshot(batch):
    from applications.derivation import validate_cache_scope
    intent = batch.request_intent
    docs = list(Document.objects.live().filter(workspace=intent.workspace, application_id=batch.application_id).order_by('pk'))
    validate_cache_scope(intent.workspace, docs, prepared=True)
    rows = [[d.pk, d.content_hash, d.ext, d.file.name] for d in docs]
    from accounts.models import Workspace
    context = Workspace.objects.values('calendar_timezone').get(pk=intent.workspace_id)
    caches = list(DocumentExtraction.objects.filter(workspace=intent.workspace,
        content_hash__in=[d.content_hash for d in docs if prepared_hash_key(d.content_hash)] + list(batch.entries.values_list('sha256', flat=True)))
        .order_by('content_hash').values('content_hash', 'extractor_version', 'extracted_json', 'extracted_at', 'document_id'))
    return digest({'prepared_format': 2, 'docs': rows, 'context': context, 'caches': json.loads(json.dumps(caches, default=str))}), docs, caches


def _prepare(batch, storage, beat, deadline=None, persist=None):
    from .content_extract import bounded_extract
    beat(force=True)
    fingerprint, documents, caches = _snapshot(batch)
    original_beat = beat
    def work_beat(force=False):
        if deadline is not None and time.monotonic() >= deadline:
            raise TimeoutError('Upload processing budget exhausted')
        original_beat(force=force)
    beat = work_beat
    facts = dict(batch.prepared_facts) if batch.source_fingerprint == fingerprint else {}
    facts.update({prepared_hash_key(c['content_hash']): c['extracted_json'] for c in caches
                  if c['extractor_version'] == EXTRACTOR_VERSION and prepared_hash_key(c['content_hash'])})
    def extract(raw, ext):
        remaining = 30 if deadline is None else min(30, deadline - time.monotonic())
        if remaining <= 0:
            raise TimeoutError('Upload processing budget exhausted')
        return bounded_extract(raw, ext, beat, timeout=remaining)
    def save_progress():
        if len(json.dumps(facts).encode()) > 16 * MiB:
            raise UploadError('prepared_facts_limit', 409)
        if persist:
            persist(fingerprint, facts)
    # Preserve existing Document-id order before new-entry ordinal order. Hash
    # collisions reuse extraction facts only; every entry retains its identity.
    for document in documents:
        key = prepared_document_key(document)
        if key not in facts:
            beat(force=True)
            if document.ext.lower() not in SUPPORTED_TEXT_EXTENSIONS:
                from .content_extract import extraction_facts, extract_stream
                import io
                facts[key] = extraction_facts(*extract_stream(io.BytesIO(), document.ext))
                save_progress()
                continue
            with document.file.open('rb') as source:
                raw = source.read(16 * MiB + 1)
            if len(raw) > 16 * MiB:
                from .content_extract import extraction_facts
                facts[key] = extraction_facts('', False, 'Extraction resource limit')
            else:
                facts[key] = extract(raw, document.ext)
            save_progress()
    for entry in batch.entries.select_related('selected_attempt').order_by('ordinal'):
        beat(force=True)
        if not entry.selected_attempt_id:
            raise StorageUncertain('Input not verified')
        _check_attempt(entry, entry.selected_attempt, batch.request_intent.workspace_id, batch.application_id)
        if not storage.inspect(entry.selected_attempt, beat):
            raise InputRequired(entry.pk)
        key = prepared_hash_key(entry.sha256)
        if key not in facts:
            raw = storage.read(entry.selected_attempt, beat)
            facts[key] = extract(raw, entry.ext)
            save_progress()
        if len(json.dumps(facts).encode()) > 16 * MiB:
            raise UploadError('prepared_facts_limit', 409)
    return fingerprint, facts


def _publish(actor, workspace, batch_id, lease, fingerprint, facts):
    from applications.derivation import _derive_locked
    with transaction.atomic(durable=True):
        lock_workspace(actor, workspace)
        observed = _get(actor, workspace, batch_id, live=True)
        app = Application.objects.select_for_update().get(pk=observed.application_id, workspace=workspace)
        list(Document.objects.filter(workspace=workspace, application=app).select_for_update().order_by('pk'))
        batch = UploadBatch.objects.select_for_update().get(pk=batch_id)
        _check(batch, lease)
        if _snapshot(batch)[0] != fingerprint:
            _touch(batch, state='queued', phase='preparing', lease_owner=None, lease_expires_at=None,
                   prepared_facts={}, next_action_at=timezone.now(), error_code='evidence_changed')
            return
        entries = list(batch.entries.select_for_update(of=('self',)).select_related('selected_attempt').order_by('ordinal'))
        for entry in entries:
            attempt = entry.selected_attempt
            if entry.state != 'verified' or attempt is None or attempt.state != 'verified':
                raise UploadError('stale_upload_attempt', 409)
            _check_attempt(entry, attempt, workspace.pk, app.pk)
            doc = Document.objects.create(workspace=workspace, application=app, file=attempt.object_key,
                filename=entry.filename, ext=entry.ext, size=entry.size, content_hash=entry.sha256,
                doc_type=classify_doc_type(entry.filename), original_upload_at=entry.first_received_at)
            entry.document, entry.result_id, entry.state = doc, doc.pk, 'published'
            entry.save(update_fields=['document', 'result_id', 'state'])
            attempt.state = 'published'
            attempt.save(update_fields=['state'])
        # Match get_or_extract: keep current caches, and first encounter owns the
        # provenance for new/stale hash facts, without touching other applications.
        documents = Document.objects.live().filter(workspace=workspace, application=app).order_by('pk')
        installed = set()
        for doc in documents:
            if not prepared_hash_key(doc.content_hash):
                continue  # Hashless facts remain per-document and uncached.
            if doc.content_hash in installed:
                continue
            installed.add(doc.content_hash)
            cache = DocumentExtraction.objects.filter(workspace=workspace, content_hash=doc.content_hash).first()
            if cache is None or cache.extractor_version != EXTRACTOR_VERSION:
                DocumentExtraction.objects.update_or_create(workspace=workspace, content_hash=doc.content_hash,
                    defaults={'document': doc, 'extractor_version': EXTRACTOR_VERSION,
                              'extracted_json': facts[prepared_document_key(doc)], 'extracted_at': timezone.now()})
        app.workspace.refresh_from_db()
        _derive_locked(app, prepared=facts)
        intent = batch.request_intent
        intent.completed = True
        intent.save(update_fields=['completed'])
        _touch(batch, state='succeeded', phase='published', published_at=timezone.now(), prepared_facts={},
               error_code='', lease_owner=None, lease_expires_at=None, next_action_at=None)


def _record_failure(actor, workspace, batch_id, lease, code, receiving=False, automatic=True, uncertain=False):
    # Owning transaction may have rolled back after durable staging. Never log
    # raw parser/provider exceptions or assume the external write rolled back.
    with _gate(actor, workspace, batch_id) as batch:
        if batch.state in TERMINAL or batch.fence != lease[1] or batch.lease_owner != lease[0]:
            return
        count = batch.retry_count + 1
        retry = automatic and count <= 3
        _touch(batch, state='reconciling' if (receiving or uncertain) and retry else 'retry_wait' if retry else 'awaiting_action',
               error_code=code, retry_count=count, prepared_facts={}, lease_owner=None, lease_expires_at=None,
               next_action_at=timezone.now() + timedelta(seconds=[5, 30, 120][min(count - 1, 2)] + random.uniform(0, 1)) if retry else None)


def advance_batch(*, actor, workspace, batch_id, budget_seconds=45):
    batch = _get(actor, workspace, batch_id)
    if batch.state in TERMINAL:
        return read_batch(actor=actor, workspace=workspace, batch_id=batch.pk)
    if batch.phase == 'receiving' and batch.receiving_expires_at <= timezone.now():
        return cancel_batch(actor=actor, workspace=workspace, batch_id=batch.pk, expected_revision=batch.revision, expired=True)
    lease = _claim(actor, workspace, batch_id)
    if lease is None:
        return read_batch(actor=actor, workspace=workspace, batch_id=batch.pk)
    beat = _heartbeat(actor, workspace, batch.pk, lease)
    try:
        storage = upload_storage()
        if batch.phase == 'receiving':
            for entry in batch.entries.order_by('ordinal'):
                _stage_entry(actor, workspace, batch.pk, entry, None, lease, storage, beat)
            if batch.entries.exclude(state='verified').exists():
                _release(actor, workspace, batch.pk, lease, state='awaiting_action', error_code='upload_incomplete', next_action_at=None)
                return read_batch(actor=actor, workspace=workspace, batch_id=batch.pk)
        with _gate(actor, workspace, batch.pk, live=True) as current:
            _check(current, lease)
            _touch(current, state='running', phase='preparing')
        def persist(fingerprint, facts):
            with _gate(actor, workspace, batch.pk, live=True) as current:
                _check(current, lease)
                _touch(current, prepared_facts=facts, source_fingerprint=fingerprint)
        fingerprint, facts = _prepare(batch, storage, beat, time.monotonic() + budget_seconds, persist)
        beat(force=True)
        with _gate(actor, workspace, batch.pk, live=True) as current:
            _check(current, lease)
            _touch(current, phase='publishing', prepared_facts=facts, source_fingerprint=fingerprint)
        _publish(actor, workspace, batch.pk, lease, fingerprint, facts)
    except TimeoutError:
        _release(actor, workspace, batch.pk, lease, state='queued', phase='preparing', next_action_at=timezone.now())
    except InputRequired as error:
        with _gate(actor, workspace, batch.pk, live=True) as current:
            _check(current, lease)
            entry = current.entries.get(pk=error.entry_id)
            if entry.selected_attempt_id:
                UploadAttempt.objects.filter(pk=entry.selected_attempt_id).update(state='retired', cleanup_state='pending')
            entry.state, entry.selected_attempt = 'missing', None
            entry.save(update_fields=['state', 'selected_attempt'])
            _touch(current, state='awaiting_action', phase='receiving', prepared_facts={},
                cleanup_state='pending', error_code='upload_incomplete', lease_owner=None,
                lease_expires_at=None, next_action_at=None)
    except (OSError, StorageUncertain, BotoCoreError, ClientError) as error:
        _record_failure(actor, workspace, batch.pk, lease, 'storage_unavailable',
                        automatic=_automatic_retry(error), uncertain=True)
    except UploadError:
        _record_failure(actor, workspace, batch.pk, lease, 'upload_needs_review', automatic=False)
    except Exception:
        # Derivation/DB errors cannot publish half a batch. Retain evidence for
        # deliberate review rather than automatically replaying arbitrary bugs.
        _record_failure(actor, workspace, batch.pk, lease, 'processing_failed')
        with _gate(actor, workspace, batch.pk) as current:
            if current.fence == lease[1] and current.state not in TERMINAL:
                _touch(current, state='awaiting_action', next_action_at=None)
    return read_batch(actor=actor, workspace=workspace, batch_id=batch.pk)


def read_batch(*, actor, workspace, batch_id):
    batch = _get(actor, workspace, batch_id)
    entries = []
    for entry in batch.entries.select_related('document__application').order_by('ordinal'):
        doc = entry.document
        if doc and (doc.workspace_id != workspace.pk or doc.application.workspace_id != workspace.pk):
            raise NotFound()
        entries.append({'id': str(entry.pk), 'filename': entry.filename, 'size': entry.size, 'state': entry.state,
            'document': {'id': doc.pk, 'filename': doc.filename, 'effective_trashed': doc.effective_trashed} if doc else None,
            'result_state': 'removed' if entry.result_id and not doc else entry.state})
    return {'id': str(batch.pk), 'kind': 'upload', 'state': batch.state, 'phase': batch.phase,
            'revision': batch.revision, 'entries': entries, 'error': batch.error_code or None,
            'cleanup': batch.cleanup_state,
            'allowed_actions': (['cancel'] if batch.state == 'cancelled' and batch.cleanup_state == 'awaiting_action' else [] if batch.state in TERMINAL else
                ['retry', 'cancel'] if batch.state in {'awaiting_action', 'retry_wait', 'reconciling'}
                and (not batch.lease_expires_at or batch.lease_expires_at <= timezone.now()) else ['cancel']),
            'progress': {'total': len(entries), 'verified': sum(e['state'] in {'verified', 'published'} for e in entries)}}


def retry_batch(*, actor, workspace, batch_id, expected_revision):
    with _gate(actor, workspace, batch_id, live=True) as batch:
        if type(expected_revision) is not int or expected_revision != batch.revision:
            raise UploadError('stale_revision', 409)
        if batch.state not in {'awaiting_action', 'retry_wait', 'reconciling'} or (batch.lease_expires_at and batch.lease_expires_at > timezone.now()):
            raise UploadError('upload_state_conflict', 409)
        # No HTTP/storage mutation replay here. Worker can resume retained bytes;
        # missing inputs stay explicit and require the original batch submission.
        _touch(batch, state='reconciling' if batch.phase == 'receiving' else 'queued',
               retry_count=0, next_action_at=timezone.now(), error_code='')
    return read_batch(actor=actor, workspace=workspace, batch_id=batch_id)


def cancel_batch(*, actor, workspace, batch_id, expected_revision, expired=False):
    with _gate(actor, workspace, batch_id) as batch:
        if type(expected_revision) is not int or expected_revision != batch.revision:
            raise UploadError('stale_revision', 409)
        if batch.state == 'succeeded':
            raise UploadError('upload_already_published', 409)
        if batch.state == 'cancelled' and batch.cleanup_state == 'awaiting_action':
            UploadAttempt.objects.filter(entry__batch=batch, state='retired', cleanup_state='awaiting_action').update(cleanup_state='pending', cleanup_count=0)
            _touch(batch, cleanup_state='pending')
        if batch.state not in TERMINAL:
            batch.entries.update(state='cancelled', selected_attempt=None)
            UploadAttempt.objects.filter(entry__batch=batch).exclude(state='published').update(state='retired', cleanup_state='pending')
            _touch(batch, state='cancelled', cancellation_requested=True, fence=batch.fence + 1,
                   error_code='upload_expired' if expired else '', prepared_facts={}, lease_owner=None,
                   lease_expires_at=None, cleanup_state='pending', next_action_at=None)
    return read_batch(actor=actor, workspace=workspace, batch_id=batch_id)


def cleanup_attempt(attempt_id):
    attempt = UploadAttempt.objects.select_related('entry__batch__request_intent').get(pk=attempt_id)
    batch = attempt.entry.batch
    # System cleanup has no authority to publish or read workspace contents.
    # Lock the Workspace even if the original actor has become inactive/changed.
    from accounts.models import Workspace
    from django.db import connection, models
    with transaction.atomic():
        ws = Workspace.objects.filter(pk=batch.request_intent.workspace_id)
        if connection.vendor == 'sqlite':
            ws.update(name=models.F('name'))
        else:
            list(ws.select_for_update())
        current = UploadAttempt.objects.select_for_update().get(pk=attempt_id)
        if (current.state != 'retired' or UploadEntry.objects.filter(selected_attempt=current).exists()
                or Document.objects.filter(file=current.object_key).exists()):
            return False
        # Retirement is irreversible; no future publication may adopt this key.
    try:
        upload_storage().retire(current)
    except Exception:
        state = 'awaiting_action' if current.cleanup_count >= 2 else 'reconciling'
        UploadAttempt.objects.filter(pk=current.pk, state='retired').update(cleanup_state=state, cleanup_count=current.cleanup_count + 1)
        UploadBatch.objects.filter(pk=batch.pk).update(cleanup_state=state)
        return False
    UploadAttempt.objects.filter(pk=current.pk, state='retired').update(cleanup_state='cleaned', cleanup_count=current.cleanup_count + 1)
    if not UploadAttempt.objects.filter(entry__batch=batch, state='retired').exclude(cleanup_state='cleaned').exists():
        UploadBatch.objects.filter(pk=batch.pk).update(cleanup_state='cleaned')
    return True


def _retire_if_unauthorized(batch_id):
    from accounts.models import Workspace
    from django.db import connection, models
    observed = UploadBatch.objects.select_related('request_intent').get(pk=batch_id)
    with transaction.atomic():
        ws = Workspace.objects.filter(pk=observed.request_intent.workspace_id)
        if connection.vendor == 'sqlite':
            ws.update(name=models.F('name'))
        else:
            list(ws.select_for_update())
        batch = UploadBatch.objects.select_for_update().select_related('request_intent').get(pk=batch_id)
        authorized = ws.filter(owner_id=batch.request_intent.actor_id, owner__is_active=True).exists()
        if authorized or batch.state in TERMINAL:
            return False
        batch.entries.update(selected_attempt=None, state='failed')
        UploadAttempt.objects.filter(entry__batch=batch).exclude(state='published').update(state='retired', cleanup_state='pending')
        _touch(batch, state='failed', fence=batch.fence + 1, cancellation_requested=True,
            lease_owner=None, lease_expires_at=None, next_action_at=None, prepared_facts={},
            cleanup_state='pending', error_code='authorization_revoked')
        return True


def reconcile_due_uploads(limit=20):
    now = timezone.now()
    ids = list(UploadBatch.objects.exclude(state__in=TERMINAL).filter(Q(next_action_at__lte=now) | Q(phase='receiving', receiving_expires_at__lte=now)).order_by('next_action_at').values_list('pk', flat=True)[:limit])
    for batch_id in ids:
        batch = UploadBatch.objects.select_related('request_intent__actor', 'request_intent__workspace').get(pk=batch_id)
        intent = batch.request_intent
        if _retire_if_unauthorized(batch_id):
            continue
        try:
            advance_batch(actor=intent.actor, workspace=intent.workspace, batch_id=batch_id)
        except UploadError:
            pass  # another owner/worker holds the active lease
        except Exception:
            # Lost authorization cannot leave an invisible forever-retrying job.
            UploadBatch.objects.filter(pk=batch_id).exclude(state__in=TERMINAL).update(
                state='awaiting_action', error_code='authorization_or_recovery_required', next_action_at=None)
    attempts = UploadAttempt.objects.filter(state='retired', cleanup_state__in=['pending', 'reconciling']).order_by('created_at')[:limit]
    for attempt in attempts:
        cleanup_attempt(attempt.pk)
    # Compact only completed old descriptors, never delete replay/fence identities.
    old = UploadBatch.objects.filter(state__in=TERMINAL, created_at__lt=now - timedelta(days=30)).filter(entries__filename__gt='').distinct()
    for batch in old.order_by('created_at')[:limit]:
        batch.entries.update(filename='')
        UploadBatch.objects.filter(pk=batch.pk).update(prepared_facts={})
    return len(ids)
