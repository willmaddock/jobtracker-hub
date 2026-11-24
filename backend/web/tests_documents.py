"""Native metadata pages: redundant ownership, live parents and zero file access."""
import json
from datetime import date
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from django.core.serializers.json import DjangoJSONEncoder
from django.db import connection
from django.db.models.fields.files import FileDescriptor
from django.http import QueryDict
from django.test import Client, TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import resolve, reverse
from django.utils import timezone

from accounts.models import MfaDevice, User, Workspace
from applications.models import Application, Override, StatusHistory
from documents.models import Category, CategoryMembership, Document, DocumentExtraction, DocumentOverride

from .document_query import DocumentQuery


@override_settings(JTH_GATEWAY=False, MFA_REQUIRED=False)
class DocumentPageTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.owner = User.objects.create_user('documents-owner', password='disposable-password')
        cls.other = User.objects.create_user('documents-other')
        cls.workspace = Workspace.objects.create(owner=cls.owner, name='Documents & research')
        cls.second = Workspace.objects.create(owner=cls.owner, name='Second workspace')
        cls.foreign = Workspace.objects.create(owner=cls.other, name='FOREIGN WORKSPACE')
        cls.app = Application.objects.create(workspace=cls.workspace, section='applications',
                                            company='Research & Co', role_label='Analyst')
        cls.archived_app = Application.objects.create(workspace=cls.workspace, section='applications', company='Archived app')
        Override.objects.create(application=cls.archived_app, archived=True)
        cls.trashed_app = Application.objects.create(workspace=cls.workspace, company='TRASHED PARENT', trashed_at=timezone.now())
        cls.personal_app = Application.objects.create(workspace=cls.workspace, section='personal', company='PERSONAL RECORD')
        cls.other_section = Application.objects.create(workspace=cls.workspace, section='credentials', company='Credential record')
        cls.second_app = Application.objects.create(workspace=cls.second, section='applications', company='SECOND ONLY')
        cls.foreign_app = Application.objects.create(workspace=cls.foreign, section='applications', company='FOREIGN ONLY')
        def document(app, name, **fields):
            return Document.objects.create(workspace=app.workspace, application=app,
                file='private-bucket/internal-object-key', filename=name, doc_type='resume',
                ext='.pdf', content_hash='f'*64, size=2048, **fields)
        cls.doc = document(cls.app, 'Resume & references.pdf', evidence_event_date=date(2025, 3, 2))
        DocumentOverride.objects.create(document=cls.doc, doc_type_override='cover_letter')
        cls.archived_doc = document(cls.archived_app, 'ARCHIVED DOCUMENT.pdf')
        cls.parent_trashed_doc = document(cls.trashed_app, 'PARENT TRASH DOCUMENT.pdf')
        cls.trashed_doc = document(cls.app, 'DIRECT TRASH DOCUMENT.pdf', trashed_at=timezone.now())
        cls.personal_doc = document(cls.personal_app, 'PERSONAL DOCUMENT.pdf')
        cls.section_doc = document(cls.other_section, 'Certificate.pdf')
        cls.second_doc = document(cls.second_app, 'SECOND DOCUMENT.pdf')
        cls.foreign_doc = document(cls.foreign_app, 'FOREIGN DOCUMENT.pdf')
        cls.inconsistent_doc = Document.objects.create(workspace=cls.workspace, application=cls.foreign_app,
            file='private-key', filename='INCONSISTENT FOREIGN PARENT.pdf', doc_type='other', size=2)
        cls.inconsistent_second = Document.objects.create(workspace=cls.workspace, application=cls.second_app,
            file='private-key', filename='INCONSISTENT SAME OWNER PARENT.pdf', doc_type='other', size=2)
        cls.reverse_inconsistent = Document.objects.create(workspace=cls.foreign, application=cls.app,
            file='private-key', filename='INCONSISTENT DOCUMENT WORKSPACE.pdf', doc_type='other', size=2)
        cls.category = Category.objects.create(workspace=cls.workspace, section='network', name='PRIVATE CATEGORY', archived=True)
        CategoryMembership.objects.create(application=cls.app, category=cls.category)

    def setUp(self):
        self.client.force_login(self.owner)

    def library(self, workspace=None):
        return reverse('web:documents', args=[(workspace or self.workspace).pk])

    def detail(self, document=None, workspace=None):
        return reverse('web:document-detail', args=[(workspace or self.workspace).pk, (document or self.doc).pk])

    def ids(self, response):
        return [d['id'] for d in response.context['documents']]

    def snapshot(self):
        models = [Document, DocumentOverride, DocumentExtraction, Application, Override, StatusHistory,
                  Category, CategoryMembership, Workspace, MfaDevice]
        return json.dumps({m._meta.label:list(m.objects.order_by('pk').values()) for m in models},
                          cls=DjangoJSONEncoder, sort_keys=True)

    def test_route_compatibility_shell_and_metadata_detail(self):
        self.assertEqual(self.library(), f'/app/w/{self.workspace.pk}/documents/')
        self.assertEqual(self.detail(), f'/app/w/{self.workspace.pk}/documents/{self.doc.pk}/')
        self.assertEqual(resolve(self.detail()).view_name, 'web:document-detail')
        self.assertEqual(resolve(reverse('document-detail', args=[self.workspace.pk,self.doc.pk])).view_name, 'document-detail')
        response = self.client.get(self.library())
        self.assertTemplateUsed(response, 'web/base.html')
        self.assertContains(response, 'Document Library')
        self.assertEqual(next(n['key'] for n in response.context['nav'] if n['active']), 'documents')
        row = next(d for d in response.context['documents'] if d['id']==self.doc.pk)
        self.assertEqual(row['type_label'], 'Cover letter')
        self.assertEqual(row['classification_origin'], 'Manual correction')
        response = self.client.get(row['detail_href'])
        self.assertContains(response, 'Resume &amp; references.pdf')
        self.assertContains(response, 'Automatic classification')
        self.assertContains(response, '2048 bytes')
        self.assertContains(response, 'Evidence event recorded')
        self.assertNotContains(response, 'PRIVATE CATEGORY')

    def test_exact_projection_never_contains_storage_hash_provenance_or_extraction(self):
        response = self.client.get(self.detail())
        row = response.context['document']
        self.assertEqual(set(row), {'id','filename','type_key','type_label','detected_type_label',
            'classification_origin','size','uploaded_at','original_upload_at','evidence_event_at','evidence_event_date',
            'application_label','section_label','application_href','archived','detail_href'})
        self.assertNotContains(response, self.doc.content_hash)
        self.assertNotContains(response, 'private-bucket')
        self.assertNotContains(response, 'internal-object-key')

    def test_document_and_parent_workspaces_must_both_agree(self):
        denied = [self.foreign_doc, self.second_doc, self.inconsistent_doc, self.inconsistent_second, self.reverse_inconsistent]
        response = self.client.get(self.library())
        for document in denied:
            self.assertNotIn(document.pk, self.ids(response))
            result = self.client.get(self.detail(document))
            self.assertContains(result, 'Document unavailable', status_code=404)
            self.assertNotContains(result, document.filename, status_code=404)
        self.assertEqual(self.client.get(self.library(self.foreign)).status_code, 404)
        self.assertEqual(self.client.get(self.detail(self.foreign_doc,self.foreign)).status_code, 404)
        self.assertContains(self.client.get(self.library(self.second)), 'SECOND DOCUMENT.pdf')

    def test_direct_and_parent_trash_are_unavailable_even_with_visibility_flags(self):
        response = self.client.get(self.library(), {'archived':'1','personal':'1'})
        for doc in (self.trashed_doc,self.parent_trashed_doc):
            self.assertNotIn(doc.pk,self.ids(response))
            unavailable = self.client.get(self.detail(doc), {'archived':'1','personal':'1'})
            self.assertContains(unavailable,'Document unavailable',status_code=404)
            self.assertNotContains(unavailable,doc.filename,status_code=404)

    def test_archive_is_parent_visibility_not_document_deletion(self):
        self.assertNotIn(self.archived_doc.pk,self.ids(self.client.get(self.library())))
        self.assertIn(self.archived_doc.pk,self.ids(self.client.get(self.library(),{'archived':'1'})))
        self.assertContains(self.client.get(self.detail(self.archived_doc)), 'Archived application')

    def test_category_archive_trash_and_removal_do_not_hide_owned_live_documents(self):
        for step in ('archived','trashed','removed'):
            if step=='trashed':
                self.category.trashed_at=timezone.now();self.category.save(update_fields=['trashed_at'])
            elif step=='removed':
                self.category.delete()
            self.assertIn(self.doc.pk,self.ids(self.client.get(self.library())))

    def test_personal_needs_explicit_inclusion_and_has_no_hidden_presence_signal(self):
        self.assertNotIn(self.personal_doc.pk,self.ids(self.client.get(self.library())))
        self.assertEqual(self.client.get(self.detail(self.personal_doc)).status_code,404)
        self.assertIn(self.personal_doc.pk,self.ids(self.client.get(self.library(),{'personal':'1'})))
        self.assertContains(self.client.get(self.detail(self.personal_doc),{'personal':'1'}),self.personal_doc.filename)
        self.assertNotIn(self.personal_doc.pk,self.ids(self.client.get(self.library(),{'personal':'yes'})))
        empty=Workspace.objects.create(owner=self.owner,name='No visible documents')
        personal=Application.objects.create(workspace=empty,section='personal',company='Private')
        before=self.client.get(self.library(empty))
        Document.objects.create(workspace=empty,application=personal,file='never-open',filename='Hidden.pdf',size=1)
        after=self.client.get(self.library(empty))
        self.assertEqual(before.context['empty_state'],after.context['empty_state'])
        self.assertEqual(self.ids(before),self.ids(after))

    def test_metadata_search_effective_type_filter_and_stable_existing_order(self):
        self.assertEqual(self.ids(self.client.get(self.library(),{'q':'REFERENCES','doc_type':'cover_letter'})),[self.doc.pk])
        self.assertEqual(self.ids(self.client.get(self.library(),{'doc_type':'resume'})),[self.section_doc.pk])
        self.assertEqual(set(self.ids(self.client.get(self.library(),{'q':'Research & Co'}))),{self.doc.pk})
        self.assertEqual(self.client.get(self.library(),{'q':'not present'}).context['empty_state'],'filters')
        unknown=Document.objects.create(workspace=self.workspace,application=self.app,file='never-open',
            filename='Unknown.txt',doc_type='unsupported',size=1)
        DocumentOverride.objects.create(document=unknown,doc_type_override='private/internal/location')
        result=self.client.get(self.detail(unknown))
        self.assertContains(result,'Unrecognized classification')
        self.assertNotContains(result,'private/internal/location')
        ordered=self.client.get(self.library())
        self.assertEqual(self.ids(ordered),[self.section_doc.pk,self.doc.pk,unknown.pk])

    def test_names_are_escaped_and_legacy_directories_are_never_displayed(self):
        self.doc.filename='<img src=x onerror=window.documentInjected=true>';self.doc.save(update_fields=['filename'])
        response=self.client.get(self.library())
        self.assertNotContains(response,self.doc.filename)
        self.assertContains(response,'&lt;img')
        for name,expected in [('/private/source/directory/Resume.pdf','Resume.pdf'),
                              ('C:\\private\\source\\Resume.pdf','Resume.pdf'),('..','Unnamed document')]:
            self.doc.filename=name;self.doc.save(update_fields=['filename'])
            response=self.client.get(self.detail())
            self.assertEqual(response.context['document']['filename'],expected)
            self.assertNotContains(response,'private/source')
            self.assertNotContains(response,'private\\source')
        self.doc.filename='/private/undisclosed/name.pdf';self.doc.save(update_fields=['filename'])
        self.assertEqual(self.ids(self.client.get(self.library(),{'q':'undisclosed'})),[])

    def test_document_links_use_only_known_application_detail_destinations(self):
        response=self.client.get(self.detail())
        href=response.context['document']['application_href']
        self.assertEqual(href,reverse('web:application-detail',args=[self.workspace.pk,self.app.pk]))
        self.assertContains(self.client.get(href),'Research &amp; Co')
        response=self.client.get(self.detail(self.section_doc))
        self.assertIsNone(response.context['document']['application_href'])
        self.assertContains(response,'Record detail unavailable for this section')

    def test_allowlisted_queries_keep_detail_breadcrumb_and_workspace_navigation_scoped(self):
        params={'q':'R&D + C# 東京','doc_type':'cover_letter','archived':'1','personal':'1',
                'next':'https://evil.invalid/','workspace':self.foreign.pk,'selected':999}
        response=self.client.get(self.detail(),params)
        state=DocumentQuery.parse(QueryDict('q=R%26D+%2B+C%23+%E6%9D%B1%E4%BA%AC&doc_type=cover_letter&archived=1&personal=1'))
        self.assertEqual(response.context['library_href'],self.library()+state.url())
        for ws in response.context['document_workspaces']:
            self.assertNotEqual(ws['pk'],self.foreign.pk)
            self.assertEqual(parse_qs(urlsplit(ws['href']).query),parse_qs(state.url()[1:]))
            self.assertEqual(urlsplit(ws['href']).path,reverse('web:documents',args=[ws['pk']]))
        self.assertNotContains(response,'evil.invalid')
        invalid=DocumentQuery.parse(QueryDict('doc_type=<script>&archived=true&personal=yes&next=//evil.invalid/'))
        self.assertEqual(invalid,DocumentQuery())

    def test_missing_or_unavailable_ids_have_non_disclosing_metadata_error(self):
        for key in (0,999999,2**80,self.foreign_doc.pk,self.trashed_doc.pk,self.inconsistent_doc.pk):
            response=self.client.get(reverse('web:document-detail',args=[self.workspace.pk,key]))
            self.assertContains(response,'Document unavailable',status_code=404)
            self.assertIsNone(response.context['document'])
            self.assertNotContains(response,'FOREIGN DOCUMENT',status_code=404)
            self.assertNotContains(response,'View application',status_code=404)

    def test_empty_workspace_archived_only_and_filtered_empty_states(self):
        empty=Workspace.objects.create(owner=self.owner,name='Empty')
        self.assertEqual(self.client.get(self.library(empty)).context['empty_state'],'workspace')
        Override.objects.create(application=self.app,archived=True)
        Override.objects.create(application=self.other_section,archived=True)
        result=self.client.get(self.library())
        self.assertEqual(result.context['empty_state'],'archived')
        self.assertContains(result,'Documents are in archived applications')
        self.assertGreater(len(self.ids(self.client.get(result.context['include_archived_href']))),0)

    def test_no_file_descriptor_storage_serialization_or_sensitive_column_reads(self):
        storage=Document._meta.get_field('file').storage
        before=self.snapshot()
        with patch.object(FileDescriptor,'__get__',side_effect=AssertionError('No FileField access')), \
             patch.object(storage,'url',side_effect=AssertionError('No URL')), \
             patch.object(storage,'open',side_effect=AssertionError('No bytes')), \
             patch.object(storage,'exists',side_effect=AssertionError('No storage probing')), \
             patch.object(storage,'path',side_effect=AssertionError('No storage path')), \
             patch('documents.serializers.DocumentSerializer.to_representation',side_effect=AssertionError('No file serializer')), \
             CaptureQueriesContext(connection) as queries:
            for path in (self.library(),self.detail()):
                response=self.client.get(path,{'archived':'1','personal':'1'})
                self.assertEqual(response.status_code,200)
                self.assertIn('no-store',response['Cache-Control'])
                self.assertContains(response,'data-private-actor=')
                self.assertEqual(self.client.head(path).content,b'')
        self.assertEqual(before,self.snapshot())
        for query in queries:
            sql=query['sql']
            self.assertNotIn('"documents_document"."file"',sql)
            self.assertNotIn('"documents_document"."content_hash"',sql)
            self.assertNotIn('documents_documentextraction',sql)
            self.assertNotIn('documents_category',sql)
            self.assertFalse(sql.lstrip().upper().startswith(('INSERT','UPDATE','DELETE')))

    def test_unsafe_methods_and_csrf_cannot_mutate_metadata(self):
        client=Client(enforce_csrf_checks=True);client.force_login(self.owner);client.get(self.library())
        before=self.snapshot()
        for path in (self.library(),self.detail()):
            self.assertEqual(client.post(path,{}).status_code,403)
            for method in ('post','put','patch','delete'):
                self.assertEqual(getattr(client,method)(path,HTTP_X_CSRFTOKEN=client.cookies['csrftoken'].value).status_code,405)
        self.assertEqual(before,self.snapshot())

    def test_anonymous_access_and_missing_workspaces_denied(self):
        self.client.logout()
        self.assertEqual(self.client.get(self.library()).status_code,302)
        self.assertEqual(self.client.get(self.detail()).status_code,302)
        self.client.force_login(self.owner)
        self.assertEqual(self.client.get('/app/w/999999/documents/').status_code,404)

    @override_settings(MFA_REQUIRED=True)
    def test_pending_mfa_and_unenrolled_users_denied_before_document_query(self):
        for enrolled in (False,True):
            if enrolled:
                MfaDevice.objects.create(user=self.owner,secret_encrypted='fictional-not-read',confirmed_at=timezone.now())
            self.client.logout()
            self.client.post('/api/auth/login',{'username':self.owner.username,'password':'disposable-password'})
            with patch('web.document_views._documents',side_effect=AssertionError('MFA must deny first')):
                self.assertEqual(self.client.get(self.library()).status_code,302)
                self.assertEqual(self.client.get(self.detail()).status_code,302)

    def test_independent_clients_retain_separate_workspace_and_visibility_state(self):
        other=Client();other.force_login(self.owner)
        second=other.get(self.library(self.second),{'archived':'1'})
        self.assertEqual(self.ids(second),[self.second_doc.pk])
        first=self.client.get(self.library(),{'personal':'1'})
        self.assertIn(self.personal_doc.pk,self.ids(first))
        self.assertNotIn(self.personal_doc.pk,self.ids(self.client.get(self.library())))
        self.assertEqual(self.ids(other.get(self.library(self.second))),[self.second_doc.pk])
