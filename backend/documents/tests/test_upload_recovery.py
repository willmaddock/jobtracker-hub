from datetime import timedelta
import uuid
from unittest.mock import patch
from django.db import IntegrityError
from django.utils import timezone
from documents import upload_service as service
from documents.models import Document, DocumentExtraction, UploadAttempt, UploadBatch
from documents.upload_storage import LocalUploadStorage, StorageUncertain
from documents.upload_validation import UploadError
from .test_upload_contract import UploadFixture, text_file


class UploadRecoveryTests(UploadFixture):
    def test_second_file_failure_no_partial_publication_and_explicit_resend(self):
        write = LocalUploadStorage.write
        calls = []
        def fail_second(storage, attempt, source, heartbeat):
            calls.append(attempt.pk)
            if len(calls) == 2:
                raise OSError('private filesystem failure')
            return write(storage, attempt, source, heartbeat)
        with patch.object(LocalUploadStorage, 'write', fail_second):
            receipt = self.accept([text_file(), text_file('second.txt')])
        self.assertEqual(receipt['state'], 'reconciling')
        self.assertEqual(Document.objects.count(), 0)
        self.assertNotIn('private filesystem', str(receipt))
        UploadBatch.objects.filter(pk=receipt['id']).update(next_action_at=timezone.now()-timedelta(seconds=1))
        result = self.advance(self.accept([text_file(), text_file('second.txt')]))
        self.assertEqual(result['state'], 'succeeded', result)
        self.assertEqual(Document.objects.count(), 2)
        self.assertEqual(UploadAttempt.objects.filter(state='published').count(), 2)
        self.assertTrue(UploadAttempt.objects.filter(state='retired').exists())

    def test_write_succeeds_receipt_commit_fails_reconciles_without_new_object(self):
        write = LocalUploadStorage.write
        def uncertain(storage, attempt, source, heartbeat):
            write(storage, attempt, source, heartbeat)
            raise StorageUncertain('lost receipt')
        with patch.object(LocalUploadStorage, 'write', uncertain):
            receipt = self.accept()
        self.assertEqual(Document.objects.count(), 0)
        self.assertEqual(UploadAttempt.objects.count(), 1)
        UploadBatch.objects.filter(pk=receipt['id']).update(next_action_at=timezone.now()-timedelta(seconds=1))
        self.assertEqual(self.advance(receipt)['state'], 'succeeded')
        self.assertEqual(UploadAttempt.objects.count(), 1)

    def test_derivation_rollback_then_explicit_retry_reuses_staged_objects(self):
        receipt = self.accept()
        with patch('applications.derivation._derive_locked', side_effect=IntegrityError('fixture rollback')):
            result = self.advance(receipt)
        self.assertEqual(result['state'], 'awaiting_action')
        self.assertEqual(Document.objects.count(), 0)
        self.assertEqual(DocumentExtraction.objects.count(), 0)
        self.assertEqual(self.app.status_history.count(), 0)
        service.retry_batch(actor=self.user, workspace=self.workspace, batch_id=result['id'], expected_revision=result['revision'])
        result = self.advance(result)
        self.assertEqual(result['state'], 'succeeded', result)
        self.assertEqual(Document.objects.count(), 1)
        self.assertEqual(UploadAttempt.objects.count(), 1)

    def test_cancel_fences_old_writer_and_cleanup_is_repeatable(self):
        receipt = self.accept()
        lease = service._claim(self.user, self.workspace, receipt['id'])
        current = service.read_batch(actor=self.user, workspace=self.workspace, batch_id=receipt['id'])
        result = service.cancel_batch(actor=self.user, workspace=self.workspace, batch_id=receipt['id'], expected_revision=current['revision'])
        self.assertEqual(result['state'], 'cancelled')
        with self.assertRaises(UploadError):
            service._heartbeat(self.user, self.workspace, receipt['id'], lease)(force=True)
        attempt = UploadAttempt.objects.get()
        self.assertTrue(service.cleanup_attempt(attempt.pk))
        self.assertTrue(service.cleanup_attempt(attempt.pk))
        with self.assertRaises(StorageUncertain):
            LocalUploadStorage.write(service.upload_storage(), attempt, text_file(), lambda: None)
        self.assertEqual(Document.objects.count(), 0)

    def test_published_and_active_objects_are_never_cleanup_targets(self):
        receipt = self.accept()
        attempt = UploadAttempt.objects.get()
        self.assertFalse(service.cleanup_attempt(attempt.pk))
        self.advance(receipt)
        self.assertFalse(service.cleanup_attempt(attempt.pk))
        self.assertTrue(Document.objects.get().file.storage.exists(attempt.object_key))

    def test_unexpected_reference_blocks_cleanup_even_in_foreign_workspace(self):
        receipt = self.accept()
        result = service.cancel_batch(actor=self.user, workspace=self.workspace, batch_id=receipt['id'], expected_revision=receipt['revision'])
        attempt = UploadAttempt.objects.get()
        foreign_app = type(self.app).objects.create(workspace=self.other, company='Foreign')
        Document.objects.create(workspace=self.other, application=foreign_app, file=attempt.object_key, filename='historical.txt', size=16, ext='.txt')
        self.assertFalse(service.cleanup_attempt(attempt.pk))
        self.assertEqual(result['state'], 'cancelled')

    def test_cleanup_failures_are_bounded_and_visible(self):
        receipt = self.accept()
        service.cancel_batch(actor=self.user, workspace=self.workspace, batch_id=receipt['id'], expected_revision=receipt['revision'])
        with patch.object(LocalUploadStorage, 'retire', side_effect=OSError('fixture')):
            for _ in range(4):
                service.reconcile_due_uploads()
        attempt = UploadAttempt.objects.get()
        self.assertEqual(attempt.cleanup_count, 3)
        self.assertEqual(attempt.cleanup_state, 'awaiting_action')

    def test_worker_crash_lease_takeover_and_late_fence_rejection(self):
        receipt = self.accept()
        old = service._claim(self.user, self.workspace, receipt['id'])
        UploadBatch.objects.filter(pk=receipt['id']).update(lease_expires_at=timezone.now()-timedelta(seconds=1))
        result = self.advance(receipt)
        self.assertEqual(result['state'], 'succeeded')
        with self.assertRaises(UploadError):
            service._heartbeat(self.user, self.workspace, receipt['id'], old)(force=True)
        self.assertEqual(Document.objects.count(), 1)

    def test_expiry_cancels_only_staging_not_published_documents(self):
        with patch.object(LocalUploadStorage, 'write', side_effect=OSError('fixture')):
            receipt = self.accept()
        UploadBatch.objects.filter(pk=receipt['id']).update(receiving_expires_at=timezone.now()-timedelta(days=1), next_action_at=None)
        service.reconcile_due_uploads()
        self.assertEqual(UploadBatch.objects.get().state, 'cancelled')
        self.assertEqual(Document.objects.count(), 0)
        receipt = self.advance(self.accept(key=uuid.uuid4().hex))
        service.reconcile_due_uploads()
        self.assertEqual(receipt['state'], 'succeeded')
        self.assertEqual(Document.objects.count(), 1)

    def test_evidence_change_reprepares_and_manual_override_survives(self):
        from applications.models import Override
        receipt = self.accept()
        prepare = service._prepare
        def changed(batch, storage, beat, *args):
            fingerprint, facts = prepare(batch, storage, beat, *args)
            Document.objects.create(workspace=self.workspace, application=self.app,
                file=text_file('evidence.txt'), filename='evidence.txt', ext='.txt', size=16, content_hash='other')
            return fingerprint, facts
        with patch.object(service, '_prepare', changed):
            result = self.advance(receipt)
        self.assertEqual(result['state'], 'queued')
        self.assertEqual(Document.objects.count(), 1)
        Override.objects.create(application=self.app, manual_status='rejected')
        result = self.advance(result)
        self.assertEqual(result['state'], 'succeeded', result)
        self.app.refresh_from_db()
        self.assertEqual(self.app.override.manual_status, 'rejected')

    def test_database_publication_never_reads_or_writes_storage(self):
        receipt = self.accept()
        publish = service._publish
        def no_io(*args, **kwargs):
            with patch.object(LocalUploadStorage, 'read', side_effect=AssertionError('storage read')), \
                 patch.object(LocalUploadStorage, 'write', side_effect=AssertionError('storage write')), \
                 patch('applications.derivation.get_or_extract', side_effect=AssertionError('fallback')), \
                 patch('django.core.files.storage.filesystem.FileSystemStorage.open', side_effect=AssertionError('storage open')), \
                 patch('django.core.files.storage.filesystem.FileSystemStorage.save', side_effect=AssertionError('storage save')):
                return publish(*args, **kwargs)
        with patch.object(service, '_publish', no_io):
            self.assertEqual(self.advance(receipt)['state'], 'succeeded')

    def test_killed_receiving_request_reconciles_expired_lease_without_http_replay(self):
        from documents.upload_validation import validate_files
        receipt = service._reserve(self.user, self.workspace, self.app.pk, self.key, validate_files([text_file()]))
        lease = service._claim(self.user, self.workspace, receipt.pk, receiving=True)
        entry = receipt.entries.get()
        # External write completed, but the process died before its receipt save.
        from documents.models import UploadAttempt
        attempt = UploadAttempt.objects.create(entry=entry, generation=1, object_key=f'u/{self.workspace.pk}/{self.app.pk}/'+uuid.uuid4().hex+'.txt',
            temporary_key='unused', size=entry.size, sha256=entry.sha256, fence=lease[1])
        attempt.temporary_key = attempt.object_key+'.part'
        attempt.save(update_fields=['temporary_key'])
        service.upload_storage().write(attempt, text_file())
        past = timezone.now()-timedelta(seconds=1)
        UploadBatch.objects.filter(pk=receipt.pk).update(lease_expires_at=past, next_action_at=past)
        service.reconcile_due_uploads()
        self.assertEqual(UploadBatch.objects.get().state, 'succeeded')
        self.assertEqual(Document.objects.count(), 1)
        self.assertEqual(UploadAttempt.objects.count(), 1)

    def test_lost_staged_object_requires_explicit_original_input(self):
        receipt = self.accept()
        attempt = UploadAttempt.objects.get()
        service.upload_storage().path(attempt.object_key).unlink()  # disposable fault injection
        result = self.advance(receipt)
        self.assertEqual((result['state'], result['phase']), ('awaiting_action', 'receiving'))
        self.assertEqual(Document.objects.count(), 0)
        self.assertEqual(self.advance(self.accept())['state'], 'succeeded')
        self.assertEqual(Document.objects.count(), 1)

    def test_replaying_prepared_failure_cannot_restart_processing_automatically(self):
        receipt = self.accept()
        with patch('applications.derivation._derive_locked', side_effect=ValueError('fixture bug')):
            result = self.advance(receipt)
        before = list(UploadBatch.objects.values())
        self.assertEqual(self.accept()['state'], 'awaiting_action')
        self.assertEqual(list(UploadBatch.objects.values()), before)
        self.assertEqual(result['error'], 'processing_failed')

    def test_source_receipt_time_and_current_cache_are_preserved(self):
        from documents.extraction import EXTRACTOR_VERSION
        from documents.content_extract import extraction_facts
        receipt = self.accept()
        entry = UploadBatch.objects.get().entries.get()
        frozen = entry.first_received_at
        cache = DocumentExtraction.objects.create(workspace=self.workspace, content_hash=entry.sha256,
            extractor_version=EXTRACTOR_VERSION, extracted_json=extraction_facts('', False, 'fixture cache'),
            extracted_at=timezone.now()-timedelta(days=3))
        previous = (cache.extracted_at, cache.document_id, cache.extracted_json)
        with patch('documents.content_extract.bounded_extract', side_effect=AssertionError('cache replaced')):
            result = self.advance(receipt)
        self.assertEqual(result['state'], 'succeeded')
        cache.refresh_from_db()
        self.assertEqual((cache.extracted_at, cache.document_id, cache.extracted_json), previous)
        self.assertEqual(Document.objects.get().original_upload_at, frozen)

    def test_worker_budget_retains_prepared_progress_for_next_bounded_unit(self):
        receipt = self.accept()
        result = service.advance_batch(actor=self.user, workspace=self.workspace, batch_id=receipt['id'], budget_seconds=0)
        self.assertEqual(result['state'], 'queued')
        self.assertEqual(Document.objects.count(), 0)
        self.assertEqual(self.advance(result)['state'], 'succeeded')

    def test_revoked_actor_cannot_publish_and_system_retires_only_unpublished_bytes(self):
        receipt = self.accept()
        self.user.is_active = False
        self.user.save(update_fields=['is_active'])
        # Even a stale in-memory actor object cannot bypass the current owner check.
        self.user.is_active = True
        with self.assertRaises(Exception):
            self.advance(receipt)
        service.reconcile_due_uploads()
        batch = UploadBatch.objects.get()
        self.assertEqual(batch.state, 'failed')
        self.assertEqual(batch.error_code, 'authorization_revoked')
        self.assertEqual(batch.cleanup_state, 'cleaned')
        self.assertEqual(Document.objects.count(), 0)

    def test_repeated_expired_worker_leases_stop_at_bounded_recovery_limit(self):
        receipt = self.accept()
        for _ in range(4):
            lease = service._claim(self.user, self.workspace, receipt['id'])
            self.assertIsNotNone(lease)
            UploadBatch.objects.filter(pk=receipt['id']).update(lease_expires_at=timezone.now()-timedelta(seconds=1))
        result = self.advance(receipt)
        self.assertEqual(result['state'], 'awaiting_action')
        self.assertEqual(result['error'], 'recovery_exhausted')
        self.assertEqual(Document.objects.count(), 0)

    def test_sqlite_commit_boundary_failure_after_staging_retains_recoverable_objects(self):
        receipt = self.accept()
        with patch.object(service, '_publish', side_effect=IntegrityError('commit boundary fault')):
            result = self.advance(receipt)
        self.assertEqual(result['state'], 'awaiting_action')
        self.assertEqual(Document.objects.count(), 0)
        attempt = UploadAttempt.objects.get()
        self.assertIsNotNone(service.upload_storage().inspect(attempt))
        service.retry_batch(actor=self.user, workspace=self.workspace, batch_id=result['id'], expected_revision=result['revision'])
        self.assertEqual(self.advance(result)['state'], 'succeeded')


class HashlessUploadRegressionTests(UploadFixture):
    """Retained evidence without a usable digest must remain document-specific."""
    def retained(self, date, content_hash='', filename='confirmation.txt'):
        raw = (f'From: noreply@example.invalid\nSubject: Thank you for applying\n'
               f'Date: {date} at 10:56 AM\nTo: fictional@example.invalid\n').encode()
        return Document.objects.create(workspace=self.workspace, application=self.app,
            file=text_file(filename, raw), filename=filename, ext='.txt', size=len(raw),
            doc_type='application_confirmation', content_hash=content_hash)

    def test_conflicting_hashless_dates_survive_unrelated_upload(self):
        from applications.derivation import derive_application
        docs = [self.retained('July 10, 2025'), self.retained('August 12, 2025', filename='second.txt')]
        before = list(Document.objects.filter(pk__in=[d.pk for d in docs]).values())
        derive_application(actor=self.user, workspace=self.workspace, application_id=self.app.pk)
        self.app.refresh_from_db()
        self.assertEqual(self.app.date_candidate['state'], 'conflicted')
        self.assertIsNone(self.app.automatic_date_applied)
        result = self.advance(self.accept())
        self.assertEqual(result['state'], 'succeeded', result)
        self.app.refresh_from_db()
        self.assertEqual(self.app.date_candidate['state'], 'conflicted')
        self.assertIsNone(self.app.automatic_date_applied)
        self.assertFalse(DocumentExtraction.objects.filter(content_hash='').exists())
        self.assertEqual(list(Document.objects.filter(pk__in=[d.pk for d in docs]).values()), before)
        support = self.app.date_candidate['support']
        self.assertEqual({row['date'] for row in support}, {'2025-07-10', '2025-08-12'})
        self.assertEqual({row['document_id'] for row in support}, {d.pk for d in docs})

    def test_invalid_existing_caches_cannot_contaminate_or_block_evidence(self):
        from documents.content_extract import extraction_facts
        from documents.extraction import EXTRACTOR_VERSION
        from applications.models import Application
        foreign_app = Application.objects.create(workspace=self.other, company='Foreign fixture')
        foreign = Document.objects.create(workspace=self.other, application=foreign_app,
            file='fixture-only-not-read', filename='foreign.txt', ext='.txt', size=1)
        for bad_hash in ['', '   ', 'not-a-digest']:
            self.retained('July 10, 2025', bad_hash, filename='first.txt')
            self.retained('August 12, 2025', bad_hash, filename='second.txt')
            DocumentExtraction.objects.create(workspace=self.workspace, document=foreign, content_hash=bad_hash,
                extractor_version=EXTRACTOR_VERSION, extracted_json=extraction_facts('', False, 'Untrusted fixture cache'), extracted_at=timezone.now())
        before = list(DocumentExtraction.objects.order_by('pk').values())
        result = self.advance(self.accept())
        self.assertEqual(result['state'], 'succeeded', result)
        self.app.refresh_from_db()
        self.assertEqual(self.app.date_candidate['state'], 'conflicted')
        self.assertEqual(list(DocumentExtraction.objects.filter(content_hash__in=['', '   ', 'not-a-digest']).order_by('pk').values()), before)
        self.assertEqual(Document.objects.filter(application=self.app).count(), 7)

    def test_hashless_matching_facts_keep_independent_support(self):
        docs = [self.retained('July 10, 2025', filename=f'confirmation-{n}.txt') for n in range(3)]
        result = self.advance(self.accept())
        self.assertEqual(result['state'], 'succeeded', result)
        self.app.refresh_from_db()
        self.assertEqual(str(self.app.automatic_date_applied), '2025-07-10')
        self.assertEqual({row['document_id'] for row in self.app.date_candidate['support']}, {d.pk for d in docs})
        self.assertFalse(DocumentExtraction.objects.filter(content_hash='').exists())

    def test_mixed_usable_hash_cache_and_uncached_evidence_preserve_conflict(self):
        import hashlib
        from documents.extraction import get_or_extract
        first = self.retained('July 10, 2025')
        with first.file.open('rb') as source:
            first.content_hash = hashlib.sha256(source.read()).hexdigest()
        first.save(update_fields=['content_hash'])
        known = get_or_extract(first)
        cache = DocumentExtraction.objects.get(content_hash=first.content_hash)
        cache_before = (cache.document_id, cache.extracted_at, cache.extracted_json)
        second = self.retained('August 12, 2025')
        result = self.advance(self.accept())
        self.assertEqual(result['state'], 'succeeded', result)
        cache.refresh_from_db()
        self.assertEqual((cache.document_id, cache.extracted_at, cache.extracted_json), cache_before)
        self.app.refresh_from_db()
        self.assertEqual(self.app.date_candidate['state'], 'conflicted')
        self.assertEqual({row['document_id'] for row in self.app.date_candidate['support']}, {first.pk, second.pk})
        self.assertEqual(known['date_evidence']['date'], '2025-07-10')
        self.assertFalse(DocumentExtraction.objects.filter(content_hash='').exists())

    def test_unusable_prepared_keys_never_share_or_mutate_retained_hashes(self):
        from documents.extraction import prepared_document_key, prepared_hash_key
        from types import SimpleNamespace
        for value in [None, '', ' ', 'not-a-digest', 'g'*64, 'a'*63, 'a'*65]:
            with self.subTest(hash=value):
                first = SimpleNamespace(pk=1, content_hash=value)
                second = SimpleNamespace(pk=2, content_hash=value)
                self.assertIsNone(prepared_hash_key(value))
                self.assertNotEqual(prepared_document_key(first), prepared_document_key(second))
                self.assertEqual(first.content_hash, value)
        self.assertEqual(prepared_hash_key('A'*64), 'hash:'+'A'*64)

    def test_hashless_facts_do_not_escape_a_failed_publication_transaction(self):
        docs = [self.retained('July 10, 2025'), self.retained('August 12, 2025', filename='second.txt')]
        before = list(Document.objects.filter(pk__in=[d.pk for d in docs]).values())
        receipt = self.accept()
        with patch('applications.derivation._derive_locked', side_effect=IntegrityError('Fixture publication rollback')):
            result = self.advance(receipt)
        self.assertEqual(result['state'], 'awaiting_action')
        self.assertEqual(Document.objects.count(), 2)
        self.assertEqual(list(Document.objects.order_by('pk').values()), before)
        self.assertFalse(DocumentExtraction.objects.exists())
        self.assertFalse(self.app.status_history.exists())
        self.assertIsNone(UploadBatch.objects.get().entries.get().document_id)
