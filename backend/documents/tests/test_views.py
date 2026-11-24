import tempfile
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APITestCase

from accounts.models import MfaDevice, Workspace
from applications.models import Application, Override, StatusHistory
from django.utils import timezone
from rest_framework.test import APIClient

from ..models import Document, DocumentExtraction, DocumentOverride
from ..serializers import DocumentSerializer
from ..services import correct_document_classification, rename_document


@override_settings(MEDIA_ROOT=tempfile.mkdtemp())
class DocumentAPITestCase(APITestCase):
    def setUp(self):
        User = get_user_model()
        self.user = User.objects.create_user(username="alice", password="pw123456")
        self.other_user = User.objects.create_user(username="bob", password="pw123456")

        self.workspace = Workspace.objects.create(owner=self.user, name="Alice's workspace")
        self.other_workspace = Workspace.objects.create(owner=self.other_user, name="Bob's workspace")

        self.application = Application.objects.create(
            workspace=self.workspace, section="applications",
            company="Acme Robotics", role_label="Backend Engineer", source_relpath="",
        )
        self.other_application = Application.objects.create(
            workspace=self.other_workspace, section="applications",
            company="Bob's Co", role_label="Frontend Engineer", source_relpath="",
        )

        self.document = Document.objects.create(
            workspace=self.workspace, application=self.application,
            file=SimpleUploadedFile("resume.pdf", b"fake pdf bytes"),
            filename="resume.pdf", doc_type="resume", ext=".pdf",
            content_hash="hash-a", size=14,
        )
        self.other_document = Document.objects.create(
            workspace=self.other_workspace, application=self.other_application,
            file=SimpleUploadedFile("resume.pdf", b"fake pdf bytes"),
            filename="resume.pdf", doc_type="resume", ext=".pdf",
            content_hash="hash-b", size=14,
        )


class RenameDocumentTests(DocumentAPITestCase):
    def test_renames_and_reclassifies(self):
        self.client.login(username="alice", password="pw123456")
        response = self.client.post(
            reverse("document-rename", args=[self.workspace.pk, self.document.id]),
            {"new_filename": "cover-letter.pdf"},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.document.refresh_from_db()
        self.assertEqual(self.document.filename, "cover-letter.pdf")
        self.assertEqual(self.document.doc_type, "cover_letter")

    def test_unchanged_name_is_a_noop(self):
        self.client.login(username="alice", password="pw123456")
        response = self.client.post(
            reverse("document-rename", args=[self.workspace.pk, self.document.id]),
            {"new_filename": "resume.pdf"},
        )
        self.assertTrue(response.data["unchanged"])

    def test_rejects_path_separators(self):
        self.client.login(username="alice", password="pw123456")
        response = self.client.post(
            reverse("document-rename", args=[self.workspace.pk, self.document.id]),
            {"new_filename": "sub/resume.pdf"},
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_cannot_rename_another_users_document(self):
        self.client.login(username="alice", password="pw123456")
        response = self.client.post(
            reverse("document-rename", args=[self.workspace.pk, self.other_document.id]),
            {"new_filename": "x.pdf"},
        )
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)


class OverrideDocumentTests(DocumentAPITestCase):
    def test_sets_doc_type_override(self):
        self.client.login(username="alice", password="pw123456")
        response = self.client.post(
            reverse("document-override", args=[self.workspace.pk, self.document.id]),
            {"doc_type_override": "cover_letter"},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            DocumentOverride.objects.get(document=self.document).doc_type_override, "cover_letter"
        )
        self.assertEqual(response.data["effective_doc_type"], "cover_letter")

    def test_blank_clears_override(self):
        DocumentOverride.objects.create(document=self.document, doc_type_override="cover_letter")
        self.client.login(username="alice", password="pw123456")
        response = self.client.post(
            reverse("document-override", args=[self.workspace.pk, self.document.id]), {"doc_type_override": ""}
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertFalse(DocumentOverride.objects.filter(document=self.document).exists())

    def test_cannot_override_another_users_document(self):
        self.client.login(username="alice", password="pw123456")
        response = self.client.post(
            reverse("document-override", args=[self.workspace.pk, self.other_document.id]),
            {"doc_type_override": "resume"},
        )
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)


class DeleteDocumentTests(DocumentAPITestCase):
    def test_retired_delete_preserves_document_and_file(self):
        self.client.login(username="alice", password="pw123456")
        response = self.client.post(reverse("document-delete", args=[self.document.id]))
        self.assertEqual(response.status_code, status.HTTP_410_GONE)
        self.assertTrue(Document.objects.filter(id=self.document.id).exists())
        self.assertTrue(self.document.file.storage.exists(self.document.file.name))

    def test_cannot_delete_another_users_document(self):
        self.client.login(username="alice", password="pw123456")
        response = self.client.post(reverse("document-delete", args=[self.other_document.id]))
        self.assertEqual(response.status_code, status.HTTP_410_GONE)
        self.assertTrue(Document.objects.filter(id=self.other_document.id).exists())


@override_settings(JTH_GATEWAY=False, MFA_REQUIRED=False)
class SharedDocumentMutationAPITests(DocumentAPITestCase):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.user)
        self.rename_url=reverse('document-rename',args=[self.workspace.pk,self.document.pk])
        self.correction_url=reverse('document-override',args=[self.workspace.pk,self.document.pk])

    def snapshot(self):
        return {m._meta.label:list(m.objects.order_by('pk').values())
                for m in (Workspace,Application,Override,StatusHistory,Document,DocumentOverride,DocumentExtraction)}

    def test_rename_api_delegates_and_keeps_existing_full_response_including_file(self):
        storage=Document._meta.get_field('file').storage
        with patch('documents.views.rename_document',wraps=rename_document) as service, \
             patch.object(storage,'url',return_value='https://storage.invalid/synthetic-reference') as url:
            response=self.client.post(self.rename_url,{'new_filename':'cover-letter.pdf'})
        self.assertEqual(response.status_code,200)
        service.assert_called_once()
        self.assertEqual(service.call_args.kwargs['actor'],self.user)
        self.assertEqual(service.call_args.kwargs['workspace'],self.workspace)
        self.assertEqual(service.call_args.kwargs['document_id'],self.document.pk)
        self.assertEqual(set(response.data),set(DocumentSerializer().fields))
        self.assertEqual(response.data['file'],'https://storage.invalid/synthetic-reference')
        url.assert_called_once_with(self.document.file.name)
        self.assertEqual((response.data['filename'],response.data['ext'],response.data['doc_type']),
                         ('cover-letter.pdf','.pdf','cover_letter'))

    def test_noop_rename_retains_the_legacy_small_response_without_url_resolution(self):
        before=self.snapshot()
        storage=Document._meta.get_field('file').storage
        with patch.object(storage,'url',side_effect=AssertionError('No no-op URL')), \
             patch('applications.derivation.derive_application') as derive:
            response=self.client.post(self.rename_url,{'new_filename':'resume.pdf'})
        self.assertEqual(response.status_code,200)
        self.assertEqual(response.data,{'ok':True,'id':self.document.pk,'unchanged':True})
        derive.assert_not_called()
        self.assertEqual(before,self.snapshot())

    def test_correction_api_delegates_and_noop_still_returns_legacy_full_response(self):
        with patch('documents.views.correct_document_classification',wraps=correct_document_classification) as service:
            response=self.client.post(self.correction_url,{'doc_type_override':'cover_letter'})
        self.assertEqual(response.status_code,200)
        service.assert_called_once()
        self.assertEqual(response.data['effective_doc_type'],'cover_letter')
        self.assertEqual(response.data['doc_type'],'resume')
        self.assertEqual(set(response.data),set(DocumentSerializer().fields))
        before=self.snapshot()
        storage=Document._meta.get_field('file').storage
        with patch.object(storage,'url',return_value='https://storage.invalid/noop-reference') as url, \
             patch('applications.derivation.derive_application') as derive:
            noop=self.client.post(self.correction_url,{'doc_type_override':'cover_letter'})
        self.assertEqual(noop.status_code,200)
        self.assertEqual(set(noop.data),set(DocumentSerializer().fields))
        self.assertNotIn('unchanged',noop.data)
        self.assertEqual(noop.data['file'],'https://storage.invalid/noop-reference')
        url.assert_called_once();derive.assert_not_called()
        self.assertEqual(before,self.snapshot())

    def test_api_validation_and_scope_error_contracts_remain_unchanged(self):
        before=self.snapshot()
        for data in ({},{'new_filename':'bad/name'},{'new_filename':'bad\\name'},{'new_filename':None}):
            response=self.client.post(self.rename_url,data,format='json')
            self.assertEqual(response.status_code,400)
            self.assertIn('new_filename',response.data)
        self.assertEqual(self.client.post(self.correction_url,{'doc_type_override':{}},format='json').status_code,400)
        self.assertEqual(self.client.post(self.rename_url,{'new_filename':'x.pdf','workspace':self.other_workspace.pk}).status_code,400)
        self.assertEqual(before,self.snapshot())

    def test_mismatched_document_and_parent_ownership_is_denied_before_validation(self):
        inconsistent=Document.objects.create(workspace=self.workspace,application=self.other_application,
            file='never-open',filename='inconsistent.txt',size=1)
        before=self.snapshot()
        for route in ('document-rename','document-override'):
            for workspace,key in ((self.workspace,self.other_document.pk),(self.workspace,inconsistent.pk),
                                  (self.other_workspace,self.document.pk),(self.workspace,999999)):
                response=self.client.post(reverse(route,args=[workspace.pk,key]),{})
                self.assertEqual(response.status_code,404)
        self.assertEqual(before,self.snapshot())

    def test_existing_trash_conflict_applies_to_both_api_actions(self):
        for target in (self.document,self.application):
            target.trashed_at=timezone.now();target.save(update_fields=['trashed_at'])
            before=self.snapshot()
            for url in (self.rename_url,self.correction_url):
                response=self.client.post(url,{})
                self.assertEqual(response.status_code,409)
                self.assertEqual(response.data['code'],'resource_trashed')
            self.assertEqual(before,self.snapshot())
            target.trashed_at=None;target.save(update_fields=['trashed_at'])

    def test_serialization_failure_still_rolls_back_successful_service_changes(self):
        storage=Document._meta.get_field('file').storage
        for url,data in ((self.rename_url,{'new_filename':'cover-letter.pdf'}),
                         (self.correction_url,{'doc_type_override':'rejection_notice'})):
            before=self.snapshot()
            with patch.object(storage,'url',side_effect=RuntimeError('Synthetic response serialization failure')), \
                 self.assertRaises(RuntimeError):
                self.client.post(url,data)
            self.assertEqual(before,self.snapshot())

    def test_api_session_and_csrf_boundary_still_precedes_shared_service(self):
        browser=APIClient(enforce_csrf_checks=True)
        browser.force_login(self.user)
        before=self.snapshot()
        with patch('documents.views.rename_document') as service:
            denied=browser.post(self.rename_url,{'new_filename':'x.pdf'})
            self.assertEqual(denied.status_code,403)
            self.assertEqual(denied.data['code'],'csrf_failed')
            service.assert_not_called()
        csrf=browser.get('/api/auth/csrf').json()['csrfToken']
        self.assertEqual(browser.post(self.rename_url,{'new_filename':'resume.pdf'},HTTP_X_CSRFTOKEN=csrf).status_code,200)
        self.assertEqual(before,self.snapshot())
        anonymous=APIClient()
        with patch('documents.views.rename_document') as service:
            self.assertEqual(anonymous.post(self.rename_url,{'new_filename':'x.pdf'}).status_code,401)
            service.assert_not_called()

    @override_settings(MFA_REQUIRED=True)
    def test_pending_mfa_blocks_api_mutations_without_calling_the_services(self):
        MfaDevice.objects.create(user=self.user,secret_encrypted='synthetic-not-read',confirmed_at=timezone.now())
        self.client.logout()
        login=self.client.post('/api/auth/login',{'username':'alice','password':'pw123456'})
        self.assertEqual(login.status_code,200)
        self.assertTrue(login.data['mfa_required'])
        before=self.snapshot()
        with patch('documents.views.rename_document') as rename, patch('documents.views.correct_document_classification') as correct:
            for url in (self.rename_url,self.correction_url):
                # Pending primary authentication has not established a Django
                # authenticated session, so the existing API returns 401.
                self.assertEqual(self.client.post(url,{}).status_code,401)
            self.client.force_login(self.user)
            for url in (self.rename_url,self.correction_url):
                # An authenticated but unverified session is separately blocked
                # by the existing MFA middleware before DRF/service execution.
                response=self.client.post(url,{})
                self.assertEqual(response.status_code,403)
                self.assertEqual(response.json()['code'],'mfa_required')
            rename.assert_not_called();correct.assert_not_called()
        self.assertEqual(before,self.snapshot())
