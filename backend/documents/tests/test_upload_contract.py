"""Disposable upload lifecycle/API fixtures, also reused by recovery tests."""
import io
import json
import tempfile
import uuid
from unittest.mock import patch
from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from rest_framework.test import APIClient
from accounts.models import Workspace
from applications.models import Application
from documents.models import Document, UploadBatch
from documents import upload_service as service
from documents.upload_validation import UploadError


def text_file(name='resume.txt', content=b'Fictional resume'):
    return SimpleUploadedFile(name, content)


def pdf_bytes():
    from pypdf import PdfWriter
    stream = io.BytesIO()
    writer = PdfWriter()
    writer.add_blank_page(width=72, height=72)
    writer.write(stream)
    return stream.getvalue()


class UploadFixture(TestCase):
    def setUp(self):
        self.media = tempfile.TemporaryDirectory(prefix='jth-upload-test-')
        self.addCleanup(self.media.cleanup)
        self.settings = override_settings(MEDIA_ROOT=self.media.name)
        self.settings.enable()
        self.addCleanup(self.settings.disable)
        self.user = get_user_model().objects.create_user(username='upload-owner', password='fixture-only')
        self.foreign = get_user_model().objects.create_user(username='foreign-upload')
        self.workspace = Workspace.objects.create(owner=self.user, name='Fictional upload')
        self.other = Workspace.objects.create(owner=self.foreign, name='Foreign')
        self.app = Application.objects.create(workspace=self.workspace, section='applications', company='Fictional')
        self.key = uuid.uuid4().hex
        self.client = APIClient()
        self.client.force_authenticate(self.user)

    def accept(self, files=None, key=None):
        return service.accept_upload(actor=self.user, workspace=self.workspace, application_id=self.app.pk,
            key=key or self.key, files=files or [text_file()])

    def advance(self, receipt):
        return service.advance_batch(actor=self.user, workspace=self.workspace, batch_id=receipt['id'])

    def url(self, native=True):
        return f'/api/workspaces/{self.workspace.pk}/applications/{self.app.pk}/'+('uploads/' if native else 'documents/')


class UploadContractTests(UploadFixture):
    def test_all_or_none_publication_and_replay_no_urls(self):
        receipt = self.accept([text_file(), text_file('same.txt')])
        self.assertEqual(receipt['state'], 'queued')
        self.assertEqual(Document.objects.count(), 0)
        with patch('django.core.files.storage.filesystem.FileSystemStorage.url', side_effect=AssertionError('URL forbidden')):
            result = self.advance(receipt)
            self.assertEqual(result['state'], 'succeeded', result)
            replay = self.accept([text_file(), text_file('same.txt')])
            self.assertEqual(replay['id'], result['id'])
            self.assertEqual(Document.objects.count(), 2)
            self.assertNotIn('\"file\"', json.dumps(result))
        self.assertEqual(len(set(Document.objects.values_list('file', flat=True))), 2)
        self.app.refresh_from_db()
        self.assertEqual(self.app.status, 'drafted')

    def test_different_intents_same_bytes_never_deduplicate(self):
        self.advance(self.accept())
        self.advance(self.accept(key=uuid.uuid4().hex))
        self.assertEqual(Document.objects.count(), 2)

    def test_manifest_mismatch_and_shared_registry_conflict(self):
        self.accept()
        with self.assertRaises(UploadError) as error:
            self.accept([text_file(content=b'Changed')])
        self.assertEqual(error.exception.status_code, 409)
        from core.models import ApplicationRequestIntent
        ApplicationRequestIntent.objects.create(actor=self.user, workspace=self.workspace,
            key='manual-conflict-key', kind='manual', digest='0'*64)
        with self.assertRaises(UploadError):
            self.accept(key='manual-conflict-key')

    def test_native_api_and_status_are_metadata_only(self):
        with patch('documents.upload_views.DocumentSerializer', side_effect=AssertionError('legacy serializer forbidden')):
            response = self.client.post(self.url(), {'files': [text_file()]}, format='multipart', HTTP_IDEMPOTENCY_KEY=self.key)
            self.assertEqual(response.status_code, 202, response.data)
            before = list(UploadBatch.objects.values())
            self.assertEqual(self.client.get(response['Location']).status_code, 200)
            self.assertEqual(list(UploadBatch.objects.values()), before)
            self.assertEqual(self.client.get(f'/api/workspaces/{self.workspace.pk}/operations/uploads/', HTTP_IDEMPOTENCY_KEY=self.key).data['id'], response.data['id'])

    def test_existing_keyed_api_retains_success_shape_and_duplicates(self):
        response = self.client.post(self.url(False), {'files': [text_file(), text_file('same.txt')]}, format='multipart', HTTP_IDEMPOTENCY_KEY=self.key)
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(set(response.data), {'ok', 'documents'})
        self.assertEqual([d['duplicate_count'] for d in response.data['documents']], [1, 1])
        replay = self.client.post(self.url(False), {'files': [text_file(), text_file('same.txt')]}, format='multipart', HTTP_IDEMPOTENCY_KEY=self.key)
        self.assertEqual(replay.status_code, 201)
        self.assertEqual(Document.objects.count(), 2)

    def test_keyless_is_explicit_without_allocation(self):
        response = self.client.post(self.url(False), {'files': [text_file()]}, format='multipart')
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data['code'], 'upload_identity_required')
        self.assertEqual(UploadBatch.objects.count(), 0)

    def test_ownership_parent_trash_and_non_disclosure(self):
        foreign_app = Application.objects.create(workspace=self.other, section='personal', company='Foreign')
        response = self.client.post(self.url().replace(str(self.app.pk)+'/uploads', str(foreign_app.pk)+'/uploads'), {'files': [text_file()]}, format='multipart', HTTP_IDEMPOTENCY_KEY=self.key)
        self.assertEqual(response.status_code, 404)
        receipt = self.accept()
        self.client.force_authenticate(self.foreign)
        self.assertEqual(self.client.get(f'/api/workspaces/{self.workspace.pk}/operations/uploads/{receipt["id"]}/').status_code, 404)
        from django.utils import timezone
        self.app.trashed_at = timezone.now()
        self.app.save(update_fields=['trashed_at'])
        with self.assertRaises(Exception):
            self.accept(key=uuid.uuid4().hex)
        self.assertEqual(Document.objects.count(), 0)

    def test_authentication_mfa_and_real_csrf(self):
        client = APIClient(enforce_csrf_checks=True)
        self.assertEqual(client.post(self.url(), {'files': [text_file()]}, format='multipart').status_code, 401)
        client.force_login(self.user)
        with override_settings(MFA_REQUIRED=True):
            response = client.post(self.url(), {'files': [text_file()]}, format='multipart', HTTP_IDEMPOTENCY_KEY=self.key)
            self.assertEqual(response.status_code, 403)
            self.assertIn(response.json()['code'], {'mfa_required', 'mfa_enrollment_required'})
        response = client.post(self.url(), {'files': [text_file()]}, format='multipart', HTTP_IDEMPOTENCY_KEY=self.key)
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json()['code'], 'csrf_failed')
        self.assertEqual(UploadBatch.objects.count(), 0)

    def test_archive_and_personal_are_not_upload_authorization_filters(self):
        from applications.models import Override
        self.app.section = 'personal'
        self.app.save(update_fields=['section'])
        Override.objects.create(application=self.app, archived=True)
        result = self.advance(self.accept())
        self.assertEqual(result['state'], 'succeeded')
        self.app.refresh_from_db()
        self.assertEqual(self.app.status, 'n/a')

    def test_legacy_pending_and_serialization_failure_do_not_reallocate(self):
        with patch.object(service, 'advance_batch', side_effect=lambda **kw: service.read_batch(**{k: v for k, v in kw.items() if k != 'budget_seconds'})):
            response = self.client.post(self.url(False), {'files': [text_file()]}, format='multipart', HTTP_IDEMPOTENCY_KEY=self.key)
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.data['code'], 'upload_pending')
        self.advance(response.data['operation'])
        with patch('documents.upload_views.DocumentSerializer', side_effect=RuntimeError('private provider detail')):
            response = self.client.post(self.url(False), {'files': [text_file()]}, format='multipart', HTTP_IDEMPOTENCY_KEY=self.key)
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.data['code'], 'upload_result_unavailable')
        self.assertNotIn('private provider', str(response.data))
        self.assertEqual(Document.objects.count(), 1)

    def test_capacity_and_request_field_limits_do_not_allocate_extra_intents(self):
        for _ in range(4):
            self.accept(key=uuid.uuid4().hex)
        with self.assertRaises(UploadError) as exc:
            self.accept(key=uuid.uuid4().hex)
        self.assertEqual(exc.exception.status_code, 429)
        self.assertEqual(UploadBatch.objects.count(), 4)
        response = self.client.post(self.url(), {'files': [text_file()], 'extra': 'x'*65537},
            format='multipart', HTTP_IDEMPOTENCY_KEY=uuid.uuid4().hex)
        self.assertEqual(response.status_code, 413)
        self.assertEqual(UploadBatch.objects.count(), 4)

    def test_outer_transaction_is_rejected_before_durable_allocation(self):
        from django.db import transaction
        with transaction.atomic(), self.assertRaises(RuntimeError):
            self.accept()
        self.assertEqual(UploadBatch.objects.count(), 0)


class UploadAdmissionRegressionTests(UploadFixture):
    def held(self):
        receipt = self.accept()
        with patch('applications.derivation._derive_locked', side_effect=ValueError('Fixture processing failure')):
            receipt = self.advance(receipt)
        self.assertEqual(receipt['state'], 'awaiting_action')
        self.assertEqual(receipt['error'], 'processing_failed')
        return receipt

    def post_same(self, native=False):
        return self.client.post(self.url(native), {'files': [text_file()]}, format='multipart', HTTP_IDEMPOTENCY_KEY=self.key)

    def test_legacy_replay_cannot_admit_held_batch(self):
        from documents.models import UploadAttempt
        receipt = self.held()
        before = list(UploadBatch.objects.values())
        attempts = list(UploadAttempt.objects.values())
        response = self.post_same()
        self.assertEqual(response.status_code, 503, response.data)
        self.assertEqual(response.data['code'], 'upload_pending')
        self.assertEqual(response.data['operation']['state'], 'awaiting_action')
        self.assertEqual(response['Location'], f'/api/workspaces/{self.workspace.pk}/operations/uploads/{receipt["id"]}/')
        self.assertEqual(list(UploadBatch.objects.values()), before)
        self.assertEqual(list(UploadAttempt.objects.values()), attempts)
        self.assertEqual(Document.objects.count(), 0)

    def test_shared_authority_and_native_replay_cannot_resume_held_work(self):
        receipt = self.held()
        before = list(UploadBatch.objects.values())
        self.assertEqual(self.advance(receipt)['state'], 'awaiting_action')
        response = self.post_same(native=True)
        self.assertEqual(response.data['state'], 'awaiting_action')
        self.assertEqual(list(UploadBatch.objects.values()), before)
        self.assertEqual(Document.objects.count(), 0)

    def test_explicit_retry_requires_current_revision_and_owner(self):
        receipt = self.held()
        url = f'/api/workspaces/{self.workspace.pk}/operations/uploads/{receipt["id"]}/retry/'
        self.assertEqual(self.client.post(url, {'expected_revision': receipt['revision']-1}, format='json').status_code, 409)
        self.client.force_authenticate(self.foreign)
        self.assertEqual(self.client.post(url, {'expected_revision': receipt['revision']}, format='json').status_code, 404)
        self.client.force_authenticate(self.user)
        admitted = self.client.post(url, {'expected_revision': receipt['revision']}, format='json')
        self.assertEqual(admitted.status_code, 202, admitted.data)
        self.assertEqual(admitted.data['state'], 'queued')
        response = self.post_same()
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(Document.objects.count(), 1)
        self.assertEqual(self.post_same().status_code, 201)
        self.assertEqual(Document.objects.count(), 1)

    def test_not_yet_due_recovery_cannot_be_accelerated_by_replay(self):
        from django.utils import timezone
        from datetime import timedelta
        receipt = self.accept()
        UploadBatch.objects.filter(pk=receipt['id']).update(state='retry_wait', retry_count=2,
            error_code='storage_unavailable', next_action_at=timezone.now()+timedelta(minutes=5))
        before = list(UploadBatch.objects.values())
        self.assertEqual(self.advance(receipt)['state'], 'retry_wait')
        response = self.post_same()
        self.assertEqual(response.status_code, 503)
        self.assertEqual(list(UploadBatch.objects.values()), before)
        self.assertEqual(Document.objects.count(), 0)

    def test_exhausted_receiving_replay_does_not_allocate_attempts(self):
        from documents.models import UploadAttempt
        from unittest.mock import patch
        from documents.upload_storage import LocalUploadStorage
        with patch.object(LocalUploadStorage, 'write', side_effect=OSError('Fixture')):
            receipt = self.accept()
        UploadBatch.objects.filter(pk=receipt['id']).update(state='awaiting_action', retry_count=4,
            next_action_at=None, error_code='upload_incomplete')
        before = list(UploadBatch.objects.values())
        attempts = list(UploadAttempt.objects.values())
        response = self.post_same()
        self.assertEqual(response.status_code, 503)
        self.assertEqual(list(UploadBatch.objects.values()), before)
        self.assertEqual(list(UploadAttempt.objects.values()), attempts)
        self.assertEqual(Document.objects.count(), 0)

    def test_receiving_reconciliation_respects_backoff_on_post_replay(self):
        from documents.upload_storage import LocalUploadStorage
        from documents.models import UploadAttempt
        with patch.object(LocalUploadStorage, 'write', side_effect=OSError('Fixture uncertainty')):
            receipt = self.accept()
        self.assertEqual(receipt['state'], 'reconciling')
        before = list(UploadBatch.objects.values())
        attempts = list(UploadAttempt.objects.values())
        with patch.object(service, 'upload_storage', side_effect=AssertionError('Not due')):
            self.assertEqual(self.post_same().status_code, 503)
            self.assertEqual(self.advance(receipt)['state'], 'reconciling')
        self.assertEqual(list(UploadBatch.objects.values()), before)
        self.assertEqual(list(UploadAttempt.objects.values()), attempts)

    def test_due_automatic_recovery_and_explicit_retry_after_exhaustion(self):
        from documents.upload_storage import LocalUploadStorage
        from django.utils import timezone
        from datetime import timedelta
        receipt = self.accept()
        with patch.object(LocalUploadStorage, 'inspect', side_effect=OSError('Transient fixture read failure')):
            result = self.advance(receipt)
            self.assertEqual(result['state'], 'reconciling')
            for count in [2, 3, 4]:
                UploadBatch.objects.filter(pk=receipt['id']).update(next_action_at=timezone.now()-timedelta(seconds=1))
                result = self.advance(receipt)
                self.assertEqual(UploadBatch.objects.get().retry_count, count)
        self.assertEqual(result['state'], 'awaiting_action')
        before = list(UploadBatch.objects.values())
        self.assertEqual(self.post_same().status_code, 503)
        self.assertEqual(list(UploadBatch.objects.values()), before)
        self.assertEqual(Document.objects.count(), 0)
        service.retry_batch(actor=self.user, workspace=self.workspace, batch_id=result['id'], expected_revision=result['revision'])
        self.assertEqual(self.advance(result)['state'], 'succeeded')
        self.assertEqual(Document.objects.count(), 1)

    def test_changed_manifest_stays_a_conflict_even_for_held_work(self):
        self.held()
        before = list(UploadBatch.objects.values())
        response = self.client.post(self.url(False), {'files': [text_file(content=b'Changed fixture')]},
            format='multipart', HTTP_IDEMPOTENCY_KEY=self.key)
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.data['code'], 'idempotency_key_reused')
        self.assertEqual(list(UploadBatch.objects.values()), before)
        self.assertEqual(Document.objects.count(), 0)


class DocxRejectionPublicationTests(UploadFixture):
    def setUp(self):
        super().setUp()
        import hashlib
        from applications.derivation import derive_application
        raw = b'From: fixture@example.invalid\nSubject: Thank you for applying\nDate: July 10, 2025 at 10:56 AM\n'
        Document.objects.create(workspace=self.workspace, application=self.app,
            file=text_file('retained.txt', raw), filename='retained.txt', ext='.txt',
            size=len(raw), content_hash=hashlib.sha256(raw).hexdigest(), doc_type='application_confirmation')
        derive_application(actor=self.user, workspace=self.workspace, application_id=self.app.pk)

    def snapshot(self):
        import hashlib
        from pathlib import Path
        from applications.models import StatusHistory
        from core.models import ApplicationRequestIntent
        from documents.models import DocumentExtraction, UploadAttempt, UploadEntry
        models = [Application, Document, DocumentExtraction, StatusHistory,
                  ApplicationRequestIntent, UploadBatch, UploadEntry, UploadAttempt]
        return ([list(model.objects.order_by('pk').values()) for model in models],
                {str(p.relative_to(self.media.name)): hashlib.sha256(p.read_bytes()).hexdigest()
                 for p in Path(self.media.name).rglob('*') if p.is_file()})

    def assert_rejected(self, raw, *, native, mixed=False, invalid_first=False):
        before = self.snapshot()
        files = [text_file('malformed.docx', raw)]
        if mixed:
            files.insert(len(files) if invalid_first else 0, text_file())
        response = self.client.post(self.url(native), {'files': files}, format='multipart',
            HTTP_IDEMPOTENCY_KEY=uuid.uuid4().hex)
        self.assertEqual(response.status_code, 400, response.data)
        self.assertEqual(response.data['code'], 'invalid_docx')
        self.assertEqual(self.snapshot(), before)
        self.assertFalse(UploadBatch.objects.exists())

    def test_legacy_zero_byte_required_parts_cannot_publish(self):
        from .test_upload_storage import docx_fixture
        for part in ['word/document.xml', '_rels/.rels']:
            with self.subTest(part=part):
                self.assert_rejected(docx_fixture(overrides={part: b''}), native=False)

    def test_native_zero_byte_required_parts_cannot_allocate(self):
        from .test_upload_storage import docx_fixture
        for part in ['word/document.xml', '_rels/.rels']:
            with self.subTest(part=part):
                self.assert_rejected(docx_fixture(overrides={part: b''}), native=True)

    def test_malformed_xml_cases_reject_both_routes_without_effects(self):
        from .test_upload_storage import malformed_docx_xml_cases
        for part, label, raw in malformed_docx_xml_cases():
            for native in [False, True]:
                with self.subTest(part=part, case=label, native=native):
                    self.assert_rejected(raw, native=native)

    def test_mixed_valid_invalid_batch_never_publishes_partially(self):
        from .test_upload_storage import docx_fixture
        for part in ['word/document.xml', '_rels/.rels']:
            for native in [False, True]:
                for invalid_first in [False, True]:
                    with self.subTest(part=part, native=native, invalid_first=invalid_first):
                        self.assert_rejected(docx_fixture(overrides={part: b''}),
                            native=native, mixed=True, invalid_first=invalid_first)

    def test_valid_docx_and_empty_elements_keep_keyed_success_compatibility(self):
        from .test_upload_storage import docx_fixture
        empty_element = b'<document xmlns="http://schemas.openxmlformats.org/wordprocessingml/2006/main"/>'
        for raw in [docx_fixture(), docx_fixture(overrides={'word/document.xml': empty_element})]:
            for native in [False, True]:
                with self.subTest(native=native, empty_element=empty_element in raw):
                    key = uuid.uuid4().hex
                    count = Document.objects.count()
                    def submit():
                        return self.client.post(self.url(native), {'files': [text_file('valid.docx', raw)]},
                            format='multipart', HTTP_IDEMPOTENCY_KEY=key)
                    response = submit()
                    if native:
                        self.assertEqual(response.status_code, 202, response.data)
                        self.assertEqual(self.advance(response.data)['state'], 'succeeded')
                        result = self.client.get(response['Location'])
                        self.assertEqual(result.status_code, 200)
                        self.assertEqual(result.data['state'], 'succeeded')
                        self.assertEqual(submit().status_code, 200)
                    else:
                        self.assertEqual(response.status_code, 201, response.data)
                        self.assertEqual(set(response.data), {'ok', 'documents'})
                        self.assertEqual(response.data['documents'][0]['ext'], '.docx')
                        replay = submit()
                        self.assertEqual(replay.status_code, 201)
                        self.assertEqual(replay.data, response.data)
                    self.assertEqual(Document.objects.count(), count + 1)
