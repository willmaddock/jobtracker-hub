"""Native forms preserve service ownership, lifecycle, derivation and metadata boundaries."""
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from django.db import OperationalError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db.models.fields.files import FileDescriptor
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework.exceptions import NotFound, ValidationError

from accounts.models import MfaDevice
from applications.derivation import derive_application
from applications.models import Application, Override, StatusHistory
from core.lifecycle import LifecycleConflict
from documents import services
from documents.models import Document, DocumentExtraction, DocumentOverride
from documents.tests.test_services import DocumentMutationFixture


@override_settings(JTH_GATEWAY=False, MFA_REQUIRED=False)
class DocumentMutationPageTests(DocumentMutationFixture, TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.create_data()

    def setUp(self):
        self.client.force_login(self.owner)
        self.storage = Document._meta.get_field('file').storage
        guard = patch.object(self.storage, 'url', side_effect=AssertionError('Native responses never request a URL'))
        guard.start()
        self.addCleanup(guard.stop)
        guard = patch('documents.serializers.DocumentSerializer.to_representation',
                      side_effect=AssertionError('Native responses never serialize files'))
        guard.start()
        self.addCleanup(guard.stop)

    def route(self, kind='rename', document=None, workspace=None):
        return reverse('web:document-' + kind, args=[(workspace or self.workspace).pk, (document or self.document).pk])

    def detail(self):
        return reverse('web:document-detail', args=[self.workspace.pk, self.document.pk])

    def test_get_head_are_metadata_only_with_safe_actions_and_cache_policy(self):
        before = self.snapshot()
        with patch.object(FileDescriptor, '__get__', side_effect=AssertionError('No file access on GET/HEAD')), \
             patch('applications.derivation.derive_application') as derive:
            for kind in ('rename', 'classification'):
                response = self.client.get(self.route(kind))
                self.assertContains(response, 'This form does not detect stale edits')
                self.assertContains(response, 'resume.txt')
                self.assertContains(response, 'Latest saved metadata')
                self.assertContains(response, 'csrfmiddlewaretoken')
                self.assertContains(response, 'data-private-actor=')
                self.assertIn('no-store', response['Cache-Control'])
                self.assertEqual(self.client.head(self.route(kind)).content, b'')
            detail = self.client.get(self.detail())
            self.assertContains(detail, self.route())
            self.assertContains(detail, self.route('classification'))
            derive.assert_not_called()
        self.assertEqual(before, self.snapshot())

    def test_rename_uses_service_once_and_preserves_file_and_source_facts(self):
        before = Document.objects.values().get(pk=self.document.pk)
        with patch('web.document_mutation_views.services.rename_document', wraps=services.rename_document) as service, \
             patch('applications.derivation.derive_application', wraps=derive_application) as derive:
            response = self.client.post(self.route(), {'new_filename': '  cover-letter.TXT  '})
        self.assertEqual(response.status_code, 303)
        self.assertEqual(response['Location'], self.detail())
        service.assert_called_once()
        derive.assert_called_once_with(actor=self.owner, workspace=self.workspace, application_id=self.application.pk)
        after = Document.objects.values().get(pk=self.document.pk)
        self.assertEqual((after['filename'], after['ext'], after['doc_type']), ('cover-letter.TXT', '.txt', 'cover_letter'))
        self.assertEqual({k:v for k,v in before.items() if k not in {'filename', 'ext', 'doc_type'}},
                         {k:v for k,v in after.items() if k not in {'filename', 'ext', 'doc_type'}})
        with self.document.file.open('rb') as stream:
            self.assertEqual(stream.read(), self.content)
        self.assertTrue(DocumentExtraction.objects.filter(workspace=self.workspace, content_hash=self.document.content_hash).exists())
        self.assertTrue(StatusHistory.objects.filter(application=self.application).exists())
        self.assertContains(self.client.get(response['Location']), 'Document renamed.')

    def test_correction_then_clear_preserve_detected_classification_and_derive_once_each(self):
        with patch('applications.derivation.derive_application', wraps=derive_application) as derive:
            response = self.client.post(self.route('classification'), {'doc_type_override': 'rejection_notice'})
            self.assertEqual(response.status_code, 303)
            self.assertContains(self.client.get(response['Location']), 'Rejection notice')
            self.assertEqual(DocumentOverride.objects.get(document=self.document).doc_type_override, 'rejection_notice')
            self.assertEqual(Document.objects.get(pk=self.document.pk).doc_type, 'resume')
            self.assertEqual(derive.call_count, 1)
            response = self.client.post(self.route('classification'), {'doc_type_override': '__automatic__'})
            self.assertEqual(response.status_code, 303)
            self.assertFalse(DocumentOverride.objects.filter(document=self.document).exists())
            self.assertEqual(derive.call_count, 2)
            self.assertContains(self.client.get(response['Location']), 'Automatic classification')

    def test_true_noops_and_repeated_submissions_never_repeat_derivation(self):
        with patch('applications.derivation.derive_application', wraps=derive_application) as derive:
            for kind, payload in [('rename', {'new_filename': 'resume.txt'}),
                                  ('classification', {'doc_type_override': '__automatic__'})]:
                before = self.snapshot()
                response = self.client.post(self.route(kind), payload)
                self.assertEqual(response.status_code, 303)
                self.assertEqual(before, self.snapshot())
                self.assertContains(self.client.get(response['Location']), 'No changes were needed.')
            derive.assert_not_called()
            for _ in range(2):
                self.assertEqual(self.client.post(self.route(), {'new_filename': 'cover-letter.txt'}).status_code, 303)
            self.assertEqual(derive.call_count, 1)

    def test_existing_filename_errors_retain_input_escape_and_accessible_field_errors(self):
        before = self.snapshot()
        for value in ('', '   ', '../resume.txt', 'folder\\name.txt', '<script>alert(1)</script>.txt'):
            with self.subTest(value=value):
                response = self.client.post(self.route(), {'new_filename': value})
                self.assertEqual(response.status_code, 400)
                self.assertEqual(response.context['form']['new_filename'].value(), value)
                self.assertContains(response, 'role="alert"', status_code=400)
                self.assertContains(response, 'aria-invalid="true"', status_code=400)
                self.assertContains(response, 'aria-describedby="id_new_filename_help id_new_filename_errors"', status_code=400)
                self.assertNotContains(response, '<script>alert(1)</script>', status_code=400)
        self.assertEqual(before, self.snapshot())

    def test_filename_html_is_safe_metadata_not_new_filename_policy(self):
        value = '<b>resume & notes.txt'
        response = self.client.post(self.route(), {'new_filename': value})
        self.assertEqual(response.status_code, 303)
        self.assertContains(self.client.get(response['Location']), '&lt;b&gt;resume &amp; notes.txt')
        self.assertNotContains(self.client.get(response['Location']), '<b>resume')

    def test_invalid_classification_is_rejected_before_service(self):
        before = self.snapshot()
        with patch('web.document_mutation_views.services.correct_document_classification') as service:
            for data in ({}, {'doc_type_override': ''}, {'doc_type_override': 'invented'}, {'doc_type_override': '<script>'}):
                response = self.client.post(self.route('classification'), data)
                self.assertEqual(response.status_code, 400)
                self.assertIn('doc_type_override', response.context['form'].errors)
            service.assert_not_called()
        self.assertEqual(before, self.snapshot())

    def test_unknown_legacy_correction_does_not_silently_clear(self):
        DocumentOverride.objects.create(document=self.document, doc_type_override='legacy-private-value')
        response = self.client.get(self.route('classification'))
        self.assertEqual(response.context['form']['doc_type_override'].value(), '')
        self.assertContains(response, 'explicitly clear')
        self.assertNotContains(response, 'legacy-private-value')
        self.assertEqual(self.client.post(self.route('classification'), {}).status_code, 400)
        self.assertEqual(DocumentOverride.objects.get(document=self.document).doc_type_override, 'legacy-private-value')

    def test_unauthenticated_and_pending_mfa_cannot_read_or_write(self):
        before = self.snapshot()
        anonymous = Client()
        with override_settings(MFA_REQUIRED=True):
            MfaDevice.objects.create(user=self.owner, secret_encrypted='unread-test-fixture', confirmed_at=timezone.now())
            for kind in ('rename', 'classification'):
                for client in (anonymous, self.client):
                    self.assertEqual(client.get(self.route(kind)).status_code, 302)
                    self.assertEqual(client.post(self.route(kind), {'new_filename': 'never.txt'}).status_code, 302)
        self.assertEqual(before, self.snapshot())

    def test_csrf_required_for_both_mutations(self):
        browser = Client(enforce_csrf_checks=True)
        browser.force_login(self.owner)
        before = self.snapshot()
        for kind in ('rename', 'classification'):
            self.assertEqual(browser.post(self.route(kind), {}).status_code, 403)
        self.assertEqual(before, self.snapshot())
        page = browser.get(self.route())
        token = browser.cookies['csrftoken'].value
        self.assertContains(page, 'csrfmiddlewaretoken')
        self.assertEqual(browser.post(self.route(), {'new_filename': 'resume.txt', 'csrfmiddlewaretoken': token}).status_code, 303)

    def test_workspace_parent_and_lifecycle_denial_are_non_disclosing(self):
        inconsistent = Document.objects.create(workspace=self.workspace, application=self.foreign_app,
            file='secret', filename='SECRET FOREIGN PARENT.txt', size=1)
        second = Document.objects.create(workspace=self.second, application=self.second_app,
            file='secret', filename='SECRET SECOND WORKSPACE.txt', size=1)
        denied = [self.foreign_document, inconsistent, second]
        for doc in denied:
            for kind in ('rename', 'classification'):
                for method in ('get', 'post'):
                    response = getattr(self.client, method)(self.route(kind, doc), {'new_filename': 'never.txt'})
                    self.assertContains(response, 'Document unavailable', status_code=404)
                    self.assertNotContains(response, doc.filename, status_code=404)
        for target in (self.document, self.application):
            target.trashed_at = timezone.now()
            target.save(update_fields=['trashed_at'])
            for kind in ('rename', 'classification'):
                self.assertEqual(self.client.get(self.route(kind)).status_code, 404)
                self.assertEqual(self.client.post(self.route(kind), {}).status_code, 404)
            target.trashed_at = None
            target.save(update_fields=['trashed_at'])
        self.assertEqual(self.client.get(self.route(workspace=self.foreign)).status_code, 404)

    def test_archive_is_not_permission_and_personal_requires_explicit_opt_in(self):
        Override.objects.create(application=self.application, archived=True)
        self.assertEqual(self.client.get(self.route()).status_code, 200)
        self.assertEqual(self.client.post(self.route(), {'new_filename': 'resume.txt'}).status_code, 303)
        self.application.section = 'personal'
        self.application.save(update_fields=['section'])
        for kind, data in [('rename', {'new_filename': 'resume.txt'}), ('classification', {'doc_type_override': '__automatic__'})]:
            self.assertEqual(self.client.get(self.route(kind)).status_code, 404)
            self.assertEqual(self.client.post(self.route(kind), data).status_code, 404)
            self.assertEqual(self.client.get(self.route(kind) + '?personal=1').status_code, 200)
            self.assertEqual(self.client.post(self.route(kind) + '?personal=1', data).status_code, 303)

    def test_only_allowlisted_navigation_survives_success_error_and_cancel(self):
        query = '?q=resume+%26+notes&doc_type=resume&archived=1&personal=1&next=https://evil.test&workspace=999'
        response = self.client.get(self.route() + query)
        form_action = response.context['form_action']
        expected = {'q': ['resume & notes'], 'doc_type': ['resume'], 'archived': ['1'], 'personal': ['1']}
        self.assertEqual(parse_qs(urlsplit(form_action).query), expected)
        self.assertEqual(urlsplit(form_action).path, self.route())
        response = self.client.post(self.route() + query, {'new_filename': 'resume.txt'})
        self.assertEqual(urlsplit(response['Location']).path, self.detail())
        self.assertEqual(parse_qs(urlsplit(response['Location']).query), expected)
        response = self.client.post(self.route() + query, {'new_filename': '../invalid'})
        self.assertEqual(parse_qs(urlsplit(response.context['document']['detail_href']).query), expected)
        self.assertNotContains(response, 'evil.test', status_code=400)

    def test_unsupported_repeated_and_file_fields_never_mutate(self):
        before = self.snapshot()
        with patch('web.document_mutation_views.services.rename_document') as mutation:
            for body in ('new_filename=a&new_filename=b', 'new_filename=a&workspace=999', 'new_filename=a&expected_revision=1'):
                response = self.client.post(self.route(), body, content_type='application/x-www-form-urlencoded')
                self.assertEqual(response.status_code, 400)
            self.assertEqual(self.client.post(self.route(), {'new_filename': 'a',
                'file': SimpleUploadedFile('unapproved.txt', b'not a document upload')}).status_code, 400)
            mutation.assert_not_called()
        self.assertEqual(before, self.snapshot())

    def test_service_validation_and_disappearing_authorization_do_not_leak(self):
        with patch('web.document_mutation_views.services.rename_document', side_effect=ValidationError({'new_filename': ['Invalid filename.']})):
            response = self.client.post(self.route(), {'new_filename': 'retained.txt'})
            self.assertEqual(response.status_code, 400)
            self.assertEqual(response.context['form']['new_filename'].value(), 'retained.txt')
        for error in (NotFound(), LifecycleConflict()):
            with patch('web.document_mutation_views.services.rename_document', side_effect=error):
                response = self.client.post(self.route(), {'new_filename': 'SECRET ATTEMPT.txt'})
                self.assertContains(response, 'Document unavailable', status_code=404)
                self.assertNotContains(response, 'SECRET ATTEMPT', status_code=404)

    def test_uncertain_outcome_retains_input_disables_save_and_never_replays(self):
        for kind, payload in [('rename', {'new_filename': 'retained.txt'}), ('classification', {'doc_type_override': 'resume'})]:
            name = 'correct_document_classification' if kind == 'classification' else 'rename_document'
            with patch('web.document_mutation_views.services.' + name, side_effect=OperationalError('PRIVATE DATABASE PATH')) as service:
                response = self.client.post(self.route(kind), payload)
            self.assertEqual(response.status_code, 503)
            self.assertTrue(response.context['uncertain'])
            self.assertEqual(response.context['form'][next(iter(payload))].value(), next(iter(payload.values())))
            self.assertContains(response, 'disabled', status_code=503)
            form_html = response.content.decode().split('<form class="card creation-form document-form"', 1)[1].split('</form>', 1)[0]
            self.assertNotIn('type="submit"', form_html)
            self.assertContains(response, 'Review saved metadata', status_code=503)
            self.assertNotContains(response, 'PRIVATE DATABASE PATH', status_code=503)
            service.assert_called_once()

    def test_stale_forms_disclose_existing_last_serialized_write_behavior(self):
        stale = self.client.get(self.route())
        self.assertNotIn('expected_revision', stale.context['form'].fields)
        services.rename_document(actor=self.owner, workspace=self.workspace, document_id=self.document.pk, data={'new_filename': 'other-session.txt'})
        response = self.client.post(self.route(), {'new_filename': 'deliberate-stale-save.txt'})
        self.assertEqual(response.status_code, 303)
        self.assertEqual(Document.objects.get(pk=self.document.pk).filename, 'deliberate-stale-save.txt')
        self.assertContains(self.client.get(self.route()), 'deliberate-stale-save.txt')
