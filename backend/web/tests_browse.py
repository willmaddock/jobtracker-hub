"""Read-only system Browse: scoped metadata, lifecycle and document non-access."""
import hashlib
import json
import re
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from django.core.serializers.json import DjangoJSONEncoder
from django.db import connection
from django.http import QueryDict
from django.test import Client, TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from accounts.models import MfaDevice, User, Workspace
from applications.models import Application, CompanyAlias, Override, StatusHistory
from documents.models import Category, CategoryMembership, Document, DocumentExtraction, DocumentOverride, FolderOverride
from .browse_query import BrowseQuery


@override_settings(JTH_GATEWAY=False, MFA_REQUIRED=False)
class BrowsePageTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.owner = User.objects.create_user('browse-owner', password='disposable-password')
        cls.other = User.objects.create_user('browse-other')
        cls.ws = Workspace.objects.create(owner=cls.owner, name='Browse & research')
        cls.second = Workspace.objects.create(owner=cls.owner, name='Second owned workspace')
        cls.foreign = Workspace.objects.create(owner=cls.other, name='FOREIGN WORKSPACE')
        cls.records = {}
        for key, label in Application.SECTION_CHOICES:
            cls.records[key] = Application.objects.create(workspace=cls.ws, section=key,
                company=f'{label} fixture', role_label=f'{label} role')
        cls.archived = Application.objects.create(workspace=cls.ws, section='applications', company='Archived record')
        Override.objects.create(application=cls.archived, archived=True)
        cls.trashed = Application.objects.create(workspace=cls.ws, section='applications',
            company='TRASHED EXCLUDED', trashed_at=timezone.now())
        cls.unknown = Application.objects.create(workspace=cls.ws, section='custom-secret', company='UNKNOWN EXCLUDED')
        cls.second_app = Application.objects.create(workspace=cls.second, section='applications', company='SECOND ONLY')
        cls.foreign_app = Application.objects.create(workspace=cls.foreign, section='applications', company='FOREIGN ONLY')
        cls.document = Document.objects.create(workspace=cls.ws, application=cls.records['applications'],
            file='never-resolve/private-storage-reference.pdf', filename='PRIVATE FILENAME.pdf',
            doc_type='resume', content_hash='f'*64, size=9)
        cls.category = Category.objects.create(workspace=cls.ws, section='network', name='PRIVATE CATEGORY', archived=True)
        CategoryMembership.objects.create(application=cls.records['credentials'], category=cls.category)

    def setUp(self):
        self.client.force_login(self.owner)

    def url(self, workspace=None):
        return reverse('web:browse', args=[(workspace or self.ws).pk])

    def page(self, data=None, workspace=None):
        return self.client.get(self.url(workspace), data or {})

    def ids(self, response):
        return [r['id'] for r in response.context['rows']]

    def snapshot(self):
        models = [Application, Override, StatusHistory, Workspace, MfaDevice, CompanyAlias,
                  Category, CategoryMembership, Document, DocumentOverride, DocumentExtraction, FolderOverride]
        return {m._meta.label: hashlib.sha256(json.dumps(list(m.objects.order_by('pk').values()),
                cls=DjangoJSONEncoder, sort_keys=True).encode()).hexdigest() for m in models}

    def test_route_shell_navigation_and_labels(self):
        response = self.page()
        self.assertEqual(self.url(), f'/app/w/{self.ws.pk}/browse/')
        self.assertTemplateUsed(response, 'web/base.html')
        self.assertContains(response, 'Browse by Section')
        self.assertContains(response, 'aria-label="Record sections"')
        self.assertEqual([(s['key'], s['label']) for s in response.context['sections']], Application.SECTION_CHOICES)
        self.assertEqual(next(n for n in response.context['nav'] if n['active'])['key'], 'browse')
        self.assertNotContains(response, 'Case Management')
        self.assertNotContains(response, 'Recommendations &amp; Network')

    def test_each_section_has_only_its_own_records_and_consistent_counts(self):
        for section, record in self.records.items():
            with self.subTest(section=section):
                response = self.page({'section': section, 'personal': '1'})
                self.assertEqual(self.ids(response), [record.pk])
                selected = next(s for s in response.context['sections'] if s['active'])
                self.assertEqual(selected['count'], len(response.context['rows']))
                self.assertEqual(response.context['shown_count'], selected['count'])

    def test_personal_is_not_loaded_and_count_is_withheld_before_opt_in(self):
        with CaptureQueriesContext(connection) as queries:
            response = self.page({'section': 'personal'})
        self.assertEqual(self.ids(response), [])
        self.assertIsNone(response.context['shown_count'])
        self.assertIsNone(next(s['count'] for s in response.context['sections'] if s['key'] == 'personal'))
        self.assertNotContains(response, self.records['personal'].company)
        self.assertContains(response, 'Personal content is not included')
        self.assertContains(response, 'Not included')
        app_queries = [q['sql'] for q in queries if 'FROM "applications_application"' in q['sql']]
        self.assertTrue(app_queries)
        self.assertTrue(all('personal' in q and 'NOT' in q for q in app_queries))

    def test_opt_out_does_not_implicitly_enable_personal_from_section_selection(self):
        included = self.page({'section': 'personal', 'personal': '1'})
        self.assertEqual(self.ids(included), [self.records['personal'].pk])
        self.assertEqual(self.page({'section': 'personal'}).context['empty_state'], 'personal')
        for section in self.page().context['sections']:
            self.assertNotIn('personal=1', section['href'])

    def test_archive_counts_and_own_record_state(self):
        normal = self.page(); included = self.page({'archived': '1'})
        self.assertNotIn(self.archived.pk, self.ids(normal))
        self.assertIn(self.archived.pk, self.ids(included))
        self.assertEqual(normal.context['sections'][0]['count'], 1)
        self.assertEqual(included.context['sections'][0]['count'], 2)
        self.assertContains(included, 'Archived')

    def test_trash_is_excluded_even_when_archived_is_included(self):
        response = self.page({'archived': '1', 'personal': '1'})
        self.assertNotIn(self.trashed.pk, self.ids(response))
        self.assertNotContains(response, self.trashed.company)

    def test_archived_category_and_section_mismatch_do_not_hide_or_reclassify_record(self):
        FolderOverride.objects.create(workspace=self.ws, folder='credentials', archived=True)
        response = self.page({'section': 'credentials'})
        self.assertIn(self.records['credentials'].pk, self.ids(response))
        self.assertNotContains(response, self.category.name)
        self.assertEqual(self.ids(self.page({'section': 'network'})), [self.records['network'].pk])
        self.records['credentials'].refresh_from_db()
        self.assertEqual(self.records['credentials'].section, 'credentials')

    def test_trashed_and_removed_category_leave_live_system_records_visible(self):
        self.category.trashed_at = timezone.now(); self.category.save(update_fields=['trashed_at'])
        self.assertEqual(self.ids(self.page({'section': 'credentials'})), [self.records['credentials'].pk])
        self.category.delete()
        self.assertEqual(self.ids(self.page({'section': 'credentials'})), [self.records['credentials'].pk])

    def test_unknown_classification_is_neither_shown_nor_remapped(self):
        response = self.page({'section': 'custom-secret', 'personal': '1'})
        self.assertEqual(response.context['query_state'].section, 'applications')
        self.assertNotContains(response, self.unknown.company)
        self.assertNotContains(response, self.unknown.section)
        self.assertEqual(self.ids(self.page({'section': 'misc'})), [self.records['misc'].pk])
        self.unknown.refresh_from_db(); self.assertEqual(self.unknown.section, 'custom-secret')

    def test_company_then_role_order_and_no_truncation(self):
        expected = [Application.objects.create(workspace=self.ws, section='leads', company='Alpha', role_label=role)
                    for role in ['Z role', 'A role']]
        response = self.page({'section': 'leads'})
        self.assertEqual(self.ids(response), [expected[1].pk, expected[0].pk, self.records['leads'].pk])
        Application.objects.bulk_create([Application(workspace=self.ws, section='leads', company=f'Row {i:03}') for i in range(125)])
        response = self.page({'section': 'leads'})
        self.assertEqual(len(response.context['rows']), 128)
        self.assertEqual(next(s['count'] for s in response.context['sections'] if s['key'] == 'leads'), 128)

    def test_distinct_empty_workspace_empty_section_and_archived_only_states(self):
        empty = Workspace.objects.create(owner=self.owner, name='Empty')
        self.assertEqual(self.page(workspace=empty).context['empty_state'], 'workspace')
        Application.objects.create(workspace=empty, section='leads', company='One lead')
        self.assertEqual(self.page(workspace=empty).context['empty_state'], 'section')
        item = Application.objects.create(workspace=empty, section='applications', company='Archived only')
        Override.objects.create(application=item, archived=True)
        response = self.page(workspace=empty)
        self.assertEqual(response.context['empty_state'], 'archived')
        self.assertContains(response, 'Only archived records in this section')
        self.assertEqual(self.ids(self.client.get(self.url(empty)+response.context['include_archived_href'])), [item.pk])

    def test_personal_only_workspace_does_not_reveal_hidden_presence(self):
        empty = Workspace.objects.create(owner=self.owner, name='Private choice')
        before = self.page(workspace=empty).context['empty_state']
        Application.objects.create(workspace=empty, section='personal', company='PERSONAL PRESENCE')
        response = self.page(workspace=empty)
        self.assertEqual(response.context['empty_state'], before)
        self.assertNotContains(response, 'PERSONAL PRESENCE')

    def test_query_normalization_discards_scope_search_return_and_other_workflow_state(self):
        state = BrowseQuery.parse(QueryDict('section=bad&archived=true&personal=yes&q=private&origin=attention&next=https://evil.invalid&selected=55'))
        self.assertEqual(state, BrowseQuery())
        self.assertEqual(state.url(), '?section=applications')
        response = self.page({'section': '<script>bad</script>', 'owner': self.other.pk,
                              'workspace_id': self.foreign.pk, 'next': 'https://evil.invalid/'})
        self.assertEqual(self.ids(response), [self.records['applications'].pk])
        self.assertNotContains(response, 'evil.invalid')
        self.assertNotContains(response, '<script>bad</script>')

    def test_section_and_workspace_links_preserve_only_normalized_browse_state(self):
        response = self.page({'section': 'credentials', 'archived': '1', 'personal': '1', 'q': 'discard'})
        for s in response.context['sections']:
            self.assertEqual(parse_qs(urlsplit(s['href']).query),
                             {'section': [s['key']], 'archived': ['1'], 'personal': ['1']})
        for w in response.context['browse_workspaces']:
            self.assertNotEqual(w['pk'], self.foreign.pk)
            self.assertEqual(parse_qs(urlsplit(w['href']).query),
                             {'section': ['credentials'], 'archived': ['1'], 'personal': ['1']})

    def test_independent_clients_keep_workspaces_and_filters_separate(self):
        second = Client(); second.force_login(self.owner)
        response = second.get(self.url(self.second), {'section': 'applications'})
        self.assertEqual(self.ids(response), [self.second_app.pk])
        self.assertEqual(self.ids(self.page({'section': 'credentials'})), [self.records['credentials'].pk])
        self.assertEqual(self.ids(second.get(self.url(self.second))), [self.second_app.pk])

    def test_application_links_keep_owned_detail_route_and_normalized_browse_return(self):
        response = self.page({'archived': '1', 'personal': '1'}); row = response.context['rows'][0]
        self.assertEqual(urlsplit(row['detail_href']).path, reverse('web:application-detail', args=[self.ws.pk, row['id']]))
        self.assertEqual(parse_qs(urlsplit(row['detail_href']).query),
                         {'origin': ['browse'], 'section': ['applications'], 'archived': ['1'], 'personal': ['1']})
        detail = self.client.get(row['detail_href'])
        self.assertEqual(urlsplit(detail.context['return_href']).path, self.url())
        self.assertEqual(parse_qs(urlsplit(detail.context['return_href']).query),
                         {'section': ['applications'], 'archived': ['1'], 'personal': ['1']})
        self.assertContains(detail, 'Back to Browse')

    def test_other_sections_have_no_record_detail_or_edit_links(self):
        for key in self.records:
            if key == 'applications':continue
            response = self.page({'section': key, 'personal': '1'})
            self.assertIsNone(response.context['rows'][0]['detail_href'])
            self.assertContains(response, 'Record detail unavailable')
            self.assertNotContains(response, f'/applications/{self.records[key].pk}/')

    def test_user_controlled_names_roles_and_workspace_names_are_escaped(self):
        item = self.records['applications']; item.company='<script>window.browseInjected=true</script>'
        item.role_label='<img src=x onerror=alert(1)>'; item.save()
        response = self.page()
        self.assertNotContains(response, item.company);self.assertNotContains(response, item.role_label)
        self.assertContains(response, '&lt;script&gt;');self.assertContains(response, '&lt;img')

    def test_storage_serializers_and_document_tables_are_never_accessed(self):
        storage = Document._meta.get_field('file').storage
        with patch.object(storage, 'url', side_effect=AssertionError('No storage URL')), \
             patch.object(storage, 'open', side_effect=AssertionError('No file bytes')), \
             patch('documents.serializers.DocumentSerializer.to_representation', side_effect=AssertionError('No document serialization')), \
             CaptureQueriesContext(connection) as queries:
            for key in self.records:
                response = self.page({'section': key, 'personal': '1', 'archived': '1'})
                self.assertEqual(response.status_code, 200)
                self.assertNotContains(response, self.document.filename)
                self.assertNotContains(response, self.document.file.name)
                for row in response.context['rows']:
                    self.assertEqual(set(row), {'id','section','company','role_label','archived','detail_href'})
        self.assertFalse(any('documents_document' in q['sql'] for q in queries))

    def test_get_head_are_read_only_and_privately_cached(self):
        before = self.snapshot()
        with patch('applications.derivation.derive_application', side_effect=AssertionError('No derivation')), \
             CaptureQueriesContext(connection) as queries:
            response = self.page({'personal': '1', 'archived': '1'})
            head = self.client.head(self.url())
        self.assertEqual(head.status_code, 200);self.assertEqual(head.content, b'')
        self.assertEqual(before, self.snapshot())
        self.assertFalse(any(q['sql'].lstrip().upper().startswith(('INSERT','UPDATE','DELETE')) for q in queries))
        self.assertIn('no-store', response['Cache-Control']);self.assertContains(response, 'data-private-actor=')

    def test_csrf_and_method_guards_do_not_add_mutation_authority(self):
        browser = Client(enforce_csrf_checks=True);browser.force_login(self.owner);browser.get(self.url())
        before = self.snapshot()
        self.assertEqual(browser.post(self.url(), {}).status_code, 403)
        token = browser.cookies['csrftoken'].value
        for method in ['post','put','patch','delete']:
            self.assertEqual(getattr(browser, method)(self.url(), HTTP_X_CSRFTOKEN=token).status_code, 405)
        self.assertEqual(before, self.snapshot())

    def test_anonymous_foreign_and_missing_workspace_denied_before_enrichment(self):
        with patch('web.browse_views.load_applications') as service:
            self.assertEqual(self.page(workspace=self.foreign).status_code, 404)
            self.assertEqual(self.client.get('/app/w/999999/browse/').status_code, 404)
            self.client.logout();self.assertEqual(self.page().status_code, 302)
            service.assert_not_called()

    @override_settings(MFA_REQUIRED=True)
    def test_pending_mfa_and_enrollment_required_are_denied(self):
        for enrolled in [False, True]:
            if enrolled:MfaDevice.objects.create(user=self.owner, secret_encrypted='fictional-not-read', confirmed_at=timezone.now())
            self.client.logout();self.client.post('/api/auth/login', {'username':self.owner.username,'password':'disposable-password'})
            with patch('web.browse_views.load_applications') as service:
                response = self.page();self.assertEqual(response.status_code, 302);service.assert_not_called()
            self.assertNotContains(response, self.records['applications'].company, status_code=302)

    @override_settings(MFA_REQUIRED=True)
    def test_existing_verified_session_is_admitted(self):
        MfaDevice.objects.create(user=self.owner, secret_encrypted='fictional-not-read', confirmed_at=timezone.now())
        self.client.force_login(self.owner)
        session = self.client.session
        session.pop('mfa_pending', None)
        session['mfa_verified'] = True
        session.save()
        self.assertEqual(self.ids(self.page()), [self.records['applications'].pk])

    @override_settings(JTH_GATEWAY=True, ROOT_URLCONF='gateway.tests_forms')
    def test_gateway_bootstrap_login_and_owned_browse_keep_existing_lineage(self):
        from gateway.models import GatewaySessionLineage
        from gateway.session_context import HEADER
        browser = Client(enforce_csrf_checks=True)
        root = browser.get('/')
        binding = json.loads(re.search(r'window.JTH_GATEWAY_PAGE = (\{.*?\});', root.content.decode()).group(1))['binding']
        csrf = browser.get('/api/auth/csrf').json()['csrfToken']
        login = browser.post('/api/auth/login', json.dumps({'username': self.owner.username,
            'password': 'disposable-password'}), content_type='application/json',
            HTTP_X_CSRFTOKEN=csrf, **{'HTTP_X_JTH_CONTEXT': binding})
        self.assertEqual(login.status_code, 200)
        self.assertIn(HEADER, login)
        before = list(GatewaySessionLineage.objects.values('id', 'generation', 'session_key'))
        response = browser.get(self.url())
        self.assertContains(response, self.records['applications'].company)
        self.assertNotContains(response, self.foreign_app.company)
        self.assertEqual(browser.get(self.url(self.foreign)).status_code, 404)
        self.assertEqual(before, list(GatewaySessionLineage.objects.values('id', 'generation', 'session_key')))
