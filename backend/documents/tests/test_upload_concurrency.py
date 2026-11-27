"""Real concurrent connections; PostgreSQL claims are not inferred from SQLite."""
import threading
from unittest import skipUnless
from django.db import connection, connections, close_old_connections, OperationalError
from django.test import TransactionTestCase
from documents import upload_service as service
from documents.models import Document, UploadBatch, UploadAttempt
from documents.upload_validation import UploadError
from .test_upload_contract import UploadFixture, text_file


@skipUnless(connection.vendor == 'postgresql', 'Real PostgreSQL row-lock validation required')
class UploadPostgresConcurrencyTests(TransactionTestCase):
    setUp = UploadFixture.setUp
    accept = UploadFixture.accept
    advance = UploadFixture.advance

    def race(self, functions):
        barrier = threading.Barrier(len(functions))
        results, errors, unexpected = [], [], []
        def execute(fn):
            close_old_connections()
            try:
                barrier.wait(timeout=10)
                results.append(fn())
            except UploadError as exc:
                errors.append(exc.upload_code)
            except Exception as exc:
                unexpected.append(type(exc).__name__)
            finally:
                connections.close_all()
        threads = [threading.Thread(target=execute, args=(fn,)) for fn in functions]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=40)
            self.assertFalse(thread.is_alive(), 'Concurrency fixture did not finish')
        self.assertFalse(unexpected, f'Unexpected worker errors: {unexpected}')
        self.assertEqual(len(results) + len(errors), len(functions))
        return results, errors

    def test_same_key_requests_reserve_once_and_publish_once(self):
        results, errors = self.race([self.accept, self.accept])
        self.assertTrue(results, errors)
        self.assertTrue(all(e == 'upload_busy' for e in errors), errors)
        self.assertEqual(UploadBatch.objects.count(), 1)
        receipt = service.read_batch(actor=self.user, workspace=self.workspace, batch_id=UploadBatch.objects.get().pk)
        self.assertEqual(self.advance(receipt)['state'], 'succeeded')
        self.assertEqual(Document.objects.count(), 1)

    def test_two_workers_cannot_publish_twice(self):
        receipt = self.accept()
        results, errors = self.race([lambda: self.advance(receipt), lambda: self.advance(receipt)])
        self.assertTrue(results)
        self.assertTrue(all(e == 'upload_busy' for e in errors), errors)
        self.assertEqual(UploadBatch.objects.get().state, 'succeeded')
        self.assertEqual(Document.objects.count(), 1)

    def test_cancellation_race_has_one_authoritative_outcome(self):
        receipt = self.accept()
        results, errors = self.race([lambda: self.advance(receipt),
            lambda: service.cancel_batch(actor=self.user, workspace=self.workspace, batch_id=receipt['id'], expected_revision=receipt['revision'])])
        self.assertTrue(results)
        self.assertTrue(set(errors) <= {'stale_revision', 'stale_upload_attempt', 'upload_already_published'})
        batch = UploadBatch.objects.get()
        self.assertIn(batch.state, {'cancelled', 'succeeded'})
        self.assertEqual(Document.objects.count(), 1 if batch.state == 'succeeded' else 0)

    def test_retry_and_cancellation_require_the_same_current_revision(self):
        from unittest.mock import patch
        receipt = self.accept()
        with patch('applications.derivation._derive_locked', side_effect=ValueError('Fixture held processing')):
            held = self.advance(receipt)
        self.assertEqual(held['state'], 'awaiting_action')
        results, errors = self.race([
            lambda: service.retry_batch(actor=self.user, workspace=self.workspace, batch_id=held['id'], expected_revision=held['revision']),
            lambda: service.cancel_batch(actor=self.user, workspace=self.workspace, batch_id=held['id'], expected_revision=held['revision']),
        ])
        self.assertEqual(len(results), 1)
        self.assertEqual(errors, ['stale_revision'])
        self.assertIn(UploadBatch.objects.get().state, {'queued', 'cancelled'})
        result = self.advance(held)
        self.assertEqual(Document.objects.count(), 0 if result['state'] == 'cancelled' else 1)

    def test_http_replay_holds_no_processing_lease_while_retry_waits_for_admission(self):
        from unittest.mock import patch
        from rest_framework.test import APIClient
        receipt = self.accept()
        with patch('applications.derivation._derive_locked', side_effect=ValueError('Fixture held processing')):
            held = self.advance(receipt)
        held_fence = UploadBatch.objects.get().fence
        checked, retry_started, release = threading.Event(), threading.Event(), threading.Event()
        original = service._admitted
        def pause_admission(batch, **kwargs):
            if batch.state == 'awaiting_action':
                checked.set()
                if not release.wait(10):
                    raise RuntimeError('Fixture admission synchronization timed out')
            return original(batch, **kwargs)
        def replay():
            client = APIClient()
            client.force_authenticate(self.user)
            return client.post(f'/api/workspaces/{self.workspace.pk}/applications/{self.app.pk}/documents/',
                {'files': [text_file()]}, format='multipart', HTTP_IDEMPOTENCY_KEY=self.key)
        outcomes, errors = [], []
        def run(fn):
            close_old_connections()
            try:
                outcomes.append(fn())
            except Exception as error:
                errors.append(type(error).__name__)
            finally:
                connections.close_all()
        def retry():
            retry_started.set()
            return service.retry_batch(actor=self.user, workspace=self.workspace, batch_id=held['id'], expected_revision=held['revision'])
        first = threading.Thread(target=run, args=(replay,))
        second = threading.Thread(target=run, args=(retry,))
        with patch.object(service, '_admitted', pause_admission):
            first.start()
            try:
                self.assertTrue(checked.wait(10))
                second.start()
                self.assertTrue(retry_started.wait(10))
            finally:
                release.set()
                first.join(20)
                if second.ident:
                    second.join(20)
        self.assertFalse(first.is_alive())
        self.assertFalse(second.is_alive())
        self.assertFalse(errors, errors)
        self.assertEqual(len(outcomes), 2)
        response = next(value for value in outcomes if hasattr(value, 'status_code'))
        self.assertEqual(response.status_code, 503)
        batch = UploadBatch.objects.get()
        self.assertEqual(batch.state, 'queued')
        self.assertIsNone(batch.lease_owner)
        self.assertEqual(batch.fence, held_fence)
        self.assertEqual(Document.objects.count(), 0)
        self.assertEqual(self.advance(held)['state'], 'succeeded')
        self.assertEqual(Document.objects.count(), 1)

    def test_cleanup_gap_cannot_be_referenced_by_supported_writers(self):
        import uuid
        from unittest.mock import patch
        from documents.upload_storage import LocalUploadStorage
        receipt = self.accept()
        old_lease = service._claim(self.user, self.workspace, receipt['id'])
        current = service.read_batch(actor=self.user, workspace=self.workspace, batch_id=receipt['id'])
        service.cancel_batch(actor=self.user, workspace=self.workspace, batch_id=receipt['id'], expected_revision=current['revision'])
        retired = UploadAttempt.objects.get()
        eligible, release = threading.Event(), threading.Event()
        retire = LocalUploadStorage.retire
        outcomes, errors = [], []
        def paused(storage, attempt):
            eligible.set()  # cleanup already committed its eligibility transaction
            if not release.wait(10):
                raise RuntimeError('Fixture cleanup synchronization timed out')
            return retire(storage, attempt)
        def cleanup():
            close_old_connections()
            try:
                outcomes.append(service.cleanup_attempt(retired.pk))
            except Exception as error:
                errors.append(type(error).__name__)
            finally:
                connections.close_all()
        worker = threading.Thread(target=cleanup)
        with patch.object(LocalUploadStorage, 'retire', paused):
            worker.start()
            try:
                self.assertTrue(eligible.wait(10))
                self.assertEqual(self.accept()['state'], 'cancelled')
                self.assertEqual(UploadAttempt.objects.count(), 1)
                with self.assertRaises(UploadError):
                    service._publish(self.user, self.workspace, receipt['id'], old_lease, 'stale', {})
                other = self.advance(self.accept(key=uuid.uuid4().hex))
                self.assertEqual(other['state'], 'succeeded')
                document = Document.objects.get()
                self.assertNotEqual(document.file.name, retired.object_key)
                live_hash = document.content_hash
            finally:
                release.set()
                worker.join(20)
        self.assertFalse(worker.is_alive())
        self.assertFalse(errors, errors)
        self.assertEqual(outcomes, [True])
        self.assertEqual(service.upload_storage().path(retired.object_key).read_bytes(), b'')
        with document.file.open('rb') as source:
            import hashlib
            self.assertEqual(hashlib.sha256(source.read()).hexdigest(), live_hash)
        self.assertTrue(service.cleanup_attempt(retired.pk))
        self.assertEqual(Document.objects.count(), 1)

    def test_inflight_retired_write_stays_unpublished_and_cleanup_removes_its_effect(self):
        import uuid
        from unittest.mock import patch
        from documents.upload_storage import LocalUploadStorage, StorageUncertain
        from documents.upload_validation import validate_files
        batch = service._reserve(self.user, self.workspace, self.app.pk, self.key, validate_files([text_file()]))
        old_lease = service._claim(self.user, self.workspace, batch.pk, receiving=True)
        entry = batch.entries.get()
        attempt_id = uuid.uuid4()
        key = f'u/{self.workspace.pk}/{self.app.pk}/{attempt_id.hex}.txt'
        attempt = UploadAttempt.objects.create(id=attempt_id, entry=entry, generation=1,
            object_key=key, temporary_key=key+'.part', size=entry.size, sha256=entry.sha256, fence=old_lease[1])
        # Model a writer paused after its last forced admission heartbeat, before
        # external I/O. A lease revocation cannot retract an already-started write.
        beat = service._heartbeat(self.user, self.workspace, batch.pk, old_lease)
        beat(force=True)
        current = service.read_batch(actor=self.user, workspace=self.workspace, batch_id=batch.pk)
        service.cancel_batch(actor=self.user, workspace=self.workspace, batch_id=batch.pk, expected_revision=current['revision'])
        eligible, release = threading.Event(), threading.Event()
        retire = LocalUploadStorage.retire
        outcomes, errors = [], []
        def paused(storage, candidate):
            eligible.set()
            if not release.wait(10):
                raise RuntimeError('Fixture retirement synchronization timed out')
            return retire(storage, candidate)
        def cleanup():
            close_old_connections()
            try:
                outcomes.append(service.cleanup_attempt(attempt.pk))
            except Exception as error:
                errors.append(type(error).__name__)
            finally:
                connections.close_all()
        worker = threading.Thread(target=cleanup)
        with patch.object(LocalUploadStorage, 'retire', paused):
            worker.start()
            try:
                self.assertTrue(eligible.wait(10))
                service.upload_storage().write(attempt, text_file(), beat)
                self.assertEqual(service.upload_storage().path(key).read_bytes(), b'Fictional resume')
                with self.assertRaises(UploadError):
                    service._publish(self.user, self.workspace, batch.pk, old_lease, 'stale', {})
                self.assertEqual(Document.objects.count(), 0)
            finally:
                release.set()
                worker.join(20)
        self.assertFalse(worker.is_alive())
        self.assertFalse(errors, errors)
        self.assertEqual(outcomes, [True])
        self.assertEqual(service.upload_storage().path(key).read_bytes(), b'')
        with self.assertRaises(StorageUncertain):
            service.upload_storage().write(attempt, text_file())
        self.assertEqual(Document.objects.count(), 0)


class UploadSQLiteAdmissionTests(TransactionTestCase):
    setUp = UploadFixture.setUp
    accept = UploadFixture.accept

    def test_transaction_contention_does_not_allocate_an_extra_batch(self):
        # Database exceptions are propagated; the service does not replay a
        # mutation after an uncertain SQLite admission result.
        from unittest.mock import patch
        with patch.object(service, 'lock_workspace', side_effect=OperationalError('database locked')):
            with self.assertRaises(OperationalError):
                self.accept()
        self.assertEqual(UploadBatch.objects.count(), 0)


class UploadMigrationPreservationTests(TransactionTestCase):
    setUp = UploadFixture.setUp

    def test_additive_migration_preserves_legacy_document_metadata_without_storage_io(self):
        from django.db.migrations.executor import MigrationExecutor
        from unittest.mock import patch
        from django.core.files.storage import FileSystemStorage
        doc = Document.objects.create(workspace=self.workspace, application=self.app,
            filename='retained.xyz', file='existing/retained-key.xyz', ext='.xyz', content_hash='retained', size=44)
        before = Document.objects.filter(pk=doc.pk).values().get()
        executor = MigrationExecutor(connection)
        latest = executor.loader.graph.leaf_nodes()
        try:
            with patch.object(FileSystemStorage, 'open', side_effect=AssertionError('storage read')), \
                 patch.object(FileSystemStorage, 'save', side_effect=AssertionError('storage write')):
                executor.migrate([('documents', '0006_deterministic_derivation')])
                executor = MigrationExecutor(connection)
                executor.migrate(latest)
            self.assertEqual(Document.objects.filter(pk=doc.pk).values().get(), before)
            self.assertEqual(UploadBatch.objects.count(), 0)
        finally:
            MigrationExecutor(connection).migrate(latest)
