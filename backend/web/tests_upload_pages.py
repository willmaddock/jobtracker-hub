"""Native upload read adapters plus authoritative committed API integration."""
import json
import tempfile
import uuid
from unittest.mock import patch

from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.serializers.json import DjangoJSONEncoder
from django.db.models.fields.files import FileDescriptor
from django.test import Client, RequestFactory, TestCase, override_settings
from django.http import Http404
from django.urls import reverse
from django.utils import timezone
from accounts.models import User, Workspace, MfaDevice
from applications.models import Application, Override, StatusHistory
from core.models import ApplicationRequestIntent
from documents.models import Document, DocumentExtraction, UploadBatch, UploadEntry, UploadAttempt
from documents import upload_service


@override_settings(JTH_GATEWAY=False, MFA_REQUIRED=False)
class UploadPageTests(TestCase):
    def setUp(self):
        self.media = tempfile.TemporaryDirectory(prefix='jth-native-upload-test-')
        self.addCleanup(self.media.cleanup)
        setting = override_settings(MEDIA_ROOT=self.media.name)
        setting.enable()
        self.addCleanup(setting.disable)
        self.owner = User.objects.create_user('upload-page-owner', password='disposable-test-only')
        self.other = User.objects.create_user('upload-page-other')
        self.workspace = Workspace.objects.create(owner=self.owner, name='Fictional workspace')
        self.second = Workspace.objects.create(owner=self.owner, name='Second workspace')
        self.foreign = Workspace.objects.create(owner=self.other, name='FOREIGN WORKSPACE')
        self.app = Application.objects.create(workspace=self.workspace, company='<Fictional & Co>', role_label='Research', section='applications')
        self.personal = Application.objects.create(workspace=self.workspace, company='PERSONAL FIXTURE', section='personal')
        self.archived = Application.objects.create(workspace=self.workspace, company='ARCHIVED FIXTURE', section='applications')
        Override.objects.create(application=self.archived, archived=True)
        self.trashed = Application.objects.create(workspace=self.workspace, company='TRASH FIXTURE', trashed_at=timezone.now())
        self.foreign_app = Application.objects.create(workspace=self.foreign, company='FOREIGN FIXTURE')
        self.second_app = Application.objects.create(workspace=self.second, company='SECOND FIXTURE')
        self.client.force_login(self.owner)

    def page(self, app=None, workspace=None):
        return reverse('web:document-upload', args=[(workspace or self.workspace).pk, (app or self.app).pk])

    def chooser(self):
        return reverse('web:document-upload-choose', args=[self.workspace.pk])

    def snapshot(self):
        models = [Application, Override, StatusHistory, Document, DocumentExtraction,
                  ApplicationRequestIntent, UploadBatch, UploadEntry, UploadAttempt]
        return json.dumps({m._meta.label: list(m.objects.order_by('pk').values()) for m in models}, cls=DjangoJSONEncoder, sort_keys=True)

    def csrf_client(self):
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.owner)
        client.get(self.page())
        return client

    def send(self, client, files, key, app=None):
        return client.post(reverse('document-upload', args=[self.workspace.pk, (app or self.app).pk]), {'files': files}, HTTP_IDEMPOTENCY_KEY=key, HTTP_X_CSRFTOKEN=client.cookies['csrftoken'].value)

    def test_shell_controls_policy_config_and_escaping(self):
        result = self.client.get(self.page(), {'next': 'https://evil.invalid', 'return_to': '//evil.invalid'})
        self.assertEqual(result.status_code, 200)
        self.assertContains(result, '&lt;Fictional &amp; Co&gt;')
        self.assertContains(result, 'id="upload-files"')
        self.assertContains(result, 'multiple accept=".pdf,.txt,.md,.markdown,.tex,.docx"')
        self.assertContains(result, 'id="upload-retry"')
        self.assertContains(result, 'aria-live="polite"')
        self.assertContains(result, '70 MiB')
        self.assertNotContains(result, 'evil.invalid')
        config = result.context['upload_config']
        self.assertEqual(config['application'], str(self.app.pk))
        self.assertEqual(config['workspace'], str(self.workspace.pk))
        self.assertEqual(config['actor'], str(self.owner.pk))
        self.assertIn('no-store', result['Cache-Control'])
        self.assertEqual(self.client.head(self.page()).content, b'')

    def test_discovery_inclusion_and_known_owned_parent_are_separate(self):
        result = self.client.get(self.chooser())
        self.assertEqual([x['id'] for x in result.context['choices']], [self.app.pk])
        result = self.client.get(self.chooser(), {'personal': '1', 'archived': '1'})
        self.assertEqual({x['id'] for x in result.context['choices']}, {self.app.pk, self.personal.pk, self.archived.pk})
        for app in [self.personal, self.archived]:
            self.assertEqual(self.client.get(self.page(app)).status_code, 200)
            selected = self.client.get(self.chooser(), {'application_id': app.pk})
            self.assertEqual(selected.status_code, 302)
            self.assertEqual(selected['Location'], self.page(app))

    def test_chooser_empty_and_filter_update_do_not_mutate(self):
        before = self.snapshot()
        result = self.client.get(self.chooser(), {'application_id': '', 'personal': '1'})
        self.assertEqual(result.status_code, 200)
        empty = Workspace.objects.create(owner=self.owner, name='Empty')
        self.assertContains(self.client.get(reverse('web:document-upload-choose', args=[empty.pk])), 'No live records')
        self.assertEqual(before, self.snapshot())

    def test_unknown_foreign_trashed_and_mismatched_parents_are_denied(self):
        for app in [self.foreign_app, self.second_app, self.trashed]:
            result = self.client.get(self.page(app))
            self.assertContains(result, 'Upload unavailable', status_code=404)
            self.assertNotContains(result, 'FOREIGN FIXTURE', status_code=404)
            self.assertEqual(self.client.get(self.page(app), HTTP_ACCEPT='application/json').status_code, 404)
        self.assertEqual(self.client.get(self.page(workspace=self.foreign)).status_code, 404)
        self.assertEqual(self.client.get(self.chooser(), {'application_id': self.foreign_app.pk}).status_code, 404)
        for value in ['0', '-1', 'abc', str(2**80), '1&next=bad']:
            self.assertEqual(self.client.get(self.chooser(), {'application_id': value}).status_code, 404)

    def test_projection_is_read_only_metadata_without_file_access(self):
        Document.objects.create(workspace=self.workspace, application=self.app, file='NEVER EXPOSE PRIVATE KEY', filename='<Fictional>.txt', ext='.txt', size=4)
        before = self.snapshot()
        with patch.object(FileDescriptor, '__get__', side_effect=AssertionError('No file field')), patch('documents.serializers.DocumentSerializer.to_representation', side_effect=AssertionError('No delivery serializer')), patch('applications.derivation.derive_application', side_effect=AssertionError('No read derivation')):
            result = self.client.get(self.page(), HTTP_ACCEPT='application/json')
            self.assertEqual(result.status_code, 200)
            data = result.json()
            self.assertEqual(set(data), {'actor', 'workspace', 'application', 'status', 'date_applied', 'documents'})
            self.assertEqual(set(data['documents'][0]), {'id', 'filename', 'size', 'type_label', 'detail_href'})
            self.assertNotIn('NEVER EXPOSE', result.content.decode())
            self.assertEqual(self.client.get(self.page()).status_code, 200)
        self.assertEqual(before, self.snapshot())

    def test_library_and_application_entry_links_preserve_normalized_context(self):
        result = self.client.get(reverse('web:documents', args=[self.workspace.pk]), {'archived': '1', 'personal': '1', 'next': '//evil.invalid'})
        self.assertEqual(result.context['upload_href'], self.chooser() + '?archived=1&personal=1')
        detail = reverse('web:application-detail', args=[self.workspace.pk, self.app.pk])
        result = self.client.get(detail, {'origin': 'browse', 'section': 'personal', 'personal': '1', 'archived': '1'})
        self.assertContains(result, 'Upload documents')
        page = self.client.get(result.context['upload_href'])
        self.assertTrue(page.context['review_href'].startswith(detail + '?origin=browse'))
        self.assertNotIn('return_to', page.context['review_href'])

    def test_new_pages_reject_mutations_even_with_real_csrf(self):
        client = self.csrf_client()
        before = self.snapshot()
        for path in [self.page(), self.chooser()]:
            self.assertEqual(client.post(path, {}).status_code, 403)
            for method in ['post', 'put', 'patch', 'delete']:
                self.assertEqual(getattr(client, method)(path, HTTP_X_CSRFTOKEN=client.cookies['csrftoken'].value).status_code, 405)
        self.assertEqual(before, self.snapshot())

    def test_real_native_upload_batch_equal_bytes_replay_and_projection(self):
        client = self.csrf_client()
        key = uuid.uuid4().hex
        def files():
            return [SimpleUploadedFile('resume.txt', b'Fictional text'), SimpleUploadedFile('second.txt', b'Fictional text')]
        response = self.send(client, files(), key)
        self.assertEqual(response.status_code, 202)
        self.assertEqual(Document.objects.count(), 0)
        self.assertNotIn('file', response.json())
        batch = response.json()
        self.assertEqual(upload_service.advance_batch(actor=self.owner, workspace=self.workspace, batch_id=batch['id'])['state'], 'succeeded')
        self.assertEqual(self.send(client, files(), key).status_code, 200)
        self.assertEqual(Document.objects.count(), 2)
        self.assertEqual(len(set(Document.objects.values_list('pk', flat=True))), 2)
        data = client.get(self.page(), HTTP_ACCEPT='application/json').json()
        self.assertEqual(len(data['documents']), 2)
        self.assertEqual(data['status'], 'drafted')
        self.assertNotIn('content_hash', json.dumps(data))
        self.assertContains(client.get(reverse('web:application-detail', args=[self.workspace.pk, self.app.pk])), 'second.txt')

    def test_malformed_docx_and_mixed_batch_reject_before_staging(self):
        from documents.tests.test_upload_storage import docx_fixture
        client = self.csrf_client()
        before = self.snapshot()
        for part in ['word/document.xml', '_rels/.rels']:
            with patch.object(upload_service, '_reserve', side_effect=AssertionError('No allocation')):
                response = self.send(client, [SimpleUploadedFile('safe.txt', b'Safe fictional text'), SimpleUploadedFile('invalid.docx', docx_fixture(overrides={part: b''}))], uuid.uuid4().hex)
                self.assertEqual(response.status_code, 400)
                self.assertEqual(response.json()['code'], 'invalid_docx')
        self.assertEqual(before, self.snapshot())

    def test_csrf_and_cross_workspace_native_posts_denied(self):
        client = self.csrf_client()
        path = reverse('document-upload', args=[self.workspace.pk, self.app.pk])
        self.assertEqual(client.post(path, {'files': SimpleUploadedFile('resume.txt', b'fictional')}, HTTP_IDEMPOTENCY_KEY=uuid.uuid4().hex).status_code, 403)
        self.assertEqual(self.send(client, [SimpleUploadedFile('resume.txt', b'fictional')], uuid.uuid4().hex, self.foreign_app).status_code, 404)
        self.assertEqual(self.send(client, [SimpleUploadedFile('resume.txt', b'fictional')], uuid.uuid4().hex, self.trashed).status_code, 409)
        self.assertFalse(UploadBatch.objects.exists())

    @override_settings(MFA_REQUIRED=True)
    def test_pending_mfa_denied_before_page_queries_and_uploads(self):
        MfaDevice.objects.create(user=self.owner, secret_encrypted='fictional-not-read', confirmed_at=timezone.now())
        self.client.logout()
        self.client.post('/api/auth/login', {'username': self.owner.username, 'password': 'disposable-test-only'})
        with patch('web.upload_views._documents', side_effect=AssertionError('MFA first')):
            self.assertEqual(self.client.get(self.page()).status_code, 302)
            self.assertEqual(self.client.get(self.chooser()).status_code, 302)
        self.assertFalse(UploadBatch.objects.exists())

    @override_settings(JTH_GATEWAY=True)
    def test_gateway_uploader_is_not_replaced(self):
        # Gateway lineage middleware redirects an unbound browser before views.
        self.assertEqual(self.client.get(self.page()).status_code, 302)
        from web.upload_views import upload
        request = RequestFactory().get(self.page())
        request.user = self.owner
        with self.assertRaises(Http404):
            upload(request, self.workspace.pk, self.app.pk)

    def test_anonymous_and_independent_workspace_views(self):
        self.client.logout()
        self.assertEqual(self.client.get(self.page()).status_code, 302)
        self.client.force_login(self.owner)
        second = self.client.get(self.page(self.second_app, self.second))
        self.assertEqual(second.context['upload_config']['workspace'], str(self.second.pk))
        self.assertNotContains(second, '&lt;Fictional &amp; Co&gt;')
        self.assertEqual(self.client.get(self.page()).context['upload_config']['workspace'], str(self.workspace.pk))
