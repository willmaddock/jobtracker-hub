"""UI-06C normalized Browse return context, never a return URL or access grant."""
from itertools import product
from urllib.parse import parse_qs, urlencode, urlsplit

from django.http import QueryDict
from django.test import Client, SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from accounts.models import MfaDevice, User, Workspace
from applications.derivation import apply_overrides
from applications.models import Application, Override, StatusHistory

from .query_state import PipelineQuery
from .tests_application_pages import Links


class BrowseNavigationQueryTests(SimpleTestCase):
    def test_browse_origin_uses_only_normalized_browse_values(self):
        state = PipelineQuery.parse(QueryDict(
            'origin=browse&section=personal&archived=1&personal=1&selected=99&view=kanban'
            '&q=ignored&status=applied&sort=priority&attention=due&workspace=99&next=https://evil.invalid/'), allow_browse=True)
        self.assertEqual(parse_qs(state.url()[1:]),
                         {'origin': ['browse'], 'section': ['personal'], 'archived': ['1'], 'personal': ['1']})
        self.assertIsNone(state.selected)
        self.assertEqual(state.q, '')
        self.assertEqual(state.attention, '')
        self.assertEqual(state.for_browse().url(), '?section=personal&archived=1&personal=1')

    def test_invalid_values_do_not_opt_in_or_become_urls(self):
        for section, archived, personal in [('//evil.invalid/', 'true', 'yes'), ('<script>', '0', '0')]:
            state = PipelineQuery.parse(QueryDict(urlencode(dict(
                origin='browse', section=section, archived=archived, personal=personal))), allow_browse=True)
            self.assertEqual(state.url(), '?origin=browse&section=applications')
        state = PipelineQuery.parse(QueryDict('origin=browse&section=personal'), allow_browse=True)
        self.assertFalse(state.personal)
        self.assertNotIn('personal=1', state.url())

    def test_unknown_origin_and_pipeline_exit_do_not_carry_browse_flags(self):
        state = PipelineQuery.parse(QueryDict('origin=https://evil.invalid/&section=personal&personal=1'))
        self.assertEqual(state.origin, '')
        self.assertNotIn('personal', state.url())
        browse = PipelineQuery.parse(QueryDict('origin=browse&section=personal&personal=1&archived=1'), allow_browse=True)
        self.assertEqual(browse.for_pipeline().url(), '?view=list&sort=recent&archived=1')

    def test_browse_origin_is_opt_in_for_detail_navigation_only(self):
        state = PipelineQuery.parse(QueryDict('origin=browse&section=personal&personal=1&q=kept&view=kanban'))
        self.assertEqual((state.origin, state.q, state.view, state.personal), ('', 'kept', 'kanban', False))


@override_settings(JTH_GATEWAY=False, MFA_REQUIRED=False)
class BrowseReturnNavigationTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.owner = User.objects.create_user('return-owner', password='disposable-password')
        cls.outsider = User.objects.create_user('return-outsider')
        cls.workspace = Workspace.objects.create(owner=cls.owner, name='Browse workspace')
        cls.second = Workspace.objects.create(owner=cls.owner, name='Separate workspace')
        cls.foreign = Workspace.objects.create(owner=cls.outsider, name='FOREIGN WORKSPACE')
        cls.app = Application.objects.create(workspace=cls.workspace, section='applications', company='Owned application')
        Override.objects.create(application=cls.app, notes='Original notes', archived=True)
        cls.second_app = Application.objects.create(workspace=cls.second, section='applications', company='SECOND ONLY')
        cls.foreign_app = Application.objects.create(workspace=cls.foreign, section='applications', company='FOREIGN ONLY')
        cls.personal = Application.objects.create(workspace=cls.workspace, section='personal', company='PERSONAL ONLY')

    def setUp(self):
        self.client.force_login(self.owner)
        self.detail = reverse('web:application-detail', args=[self.workspace.pk, self.app.pk])
        self.edit = reverse('web:application-edit', args=[self.workspace.pk, self.app.pk])
        self.browse = reverse('web:browse', args=[self.workspace.pk])

    def snapshot(self):
        return {model._meta.label: list(model.objects.order_by('pk').values())
                for model in (Application, Override, StatusHistory, MfaDevice)}

    def state(self, section='applications', archived=True, personal=False):
        return PipelineQuery.parse(QueryDict(urlencode({
            'origin': 'browse', 'section': section, 'archived': '1' if archived else '0',
            'personal': '1' if personal else '0'})), allow_browse=True)

    def assert_return(self, response, state):
        self.assertEqual(response.context['return_href'], self.browse + state.for_browse().url())
        self.assertEqual(next(item['key'] for item in response.context['nav'] if item['active']), 'browse')
        self.assertEqual(response.context['return_context_label'], 'Browse by Section')
        self.assertNotIn('origin', parse_qs(urlsplit(response.context['return_href']).query))

    def test_detail_edit_cancel_and_breadcrumb_preserve_every_normalized_section_and_visibility_choice(self):
        before = self.snapshot()
        for section, archived, personal in product(dict(Application.SECTION_CHOICES), (False, True), (False, True)):
            with self.subTest(section=section, archived=archived, personal=personal):
                state = self.state(section, archived, personal)
                detail = self.client.get(self.detail + state.url())
                self.assert_return(detail, state)
                edit_href = Links(detail).by_class('application-edit-link')
                self.assertEqual(edit_href, self.edit + state.url())
                edit = self.client.get(edit_href)
                self.assert_return(edit, state)
                self.assertEqual(Links(edit).by_class('edit-detail-back'), self.detail + state.url())
                self.assertEqual(Links(edit).by_class('edit-browse-back'), self.browse + state.for_browse().url())
                self.assertContains(edit, f'href="{self.detail + state.url()}"'.replace('&', '&amp;'))
        self.assertEqual(before, self.snapshot())

    def test_successful_revision_guarded_save_redirects_to_detail_then_browse(self):
        state = self.state(personal=True)
        self.app.refresh_from_db()
        revision = self.app.edit_revision
        response = self.client.post(self.edit + state.url(), {
            'expected_revision': self.app.edit_revision, 'notes': 'Explicitly saved'})
        self.assertEqual(response.status_code, 303)
        self.assertEqual(response['Location'], self.detail + state.url())
        self.assert_return(self.client.get(response['Location']), state)
        self.app.refresh_from_db()
        self.assertEqual(self.app.edit_revision, revision + 1)
        self.assertEqual(Override.objects.get(application=self.app).notes, 'Explicitly saved')

    def test_validation_stale_review_and_prepare_keep_return_context_without_replaying(self):
        state = self.state(personal=True)
        url = self.edit + state.url()
        self.app.refresh_from_db()
        revision = self.app.edit_revision
        response = self.client.post(url, {'expected_revision': revision, 'next_action_date': 'malformed'})
        self.assertEqual(response.status_code, 400)
        self.assert_return(response, state)
        apply_overrides(actor=self.owner, workspace=self.workspace, application_id=self.app.pk,
                        fields={'notes': 'Saved in another tab'})
        before = self.snapshot()
        fields = {'expected_revision': revision, 'notes': 'My unsaved draft'}
        response = self.client.post(url, fields)
        self.assertEqual((response.status_code, response['X-JTH-Error-Code']), (409, 'stale_revision'))
        self.assert_return(response, state)
        self.assertEqual(response.context['form']['expected_revision'].value(), str(revision))
        self.assertEqual(response.context['form']['notes'].value(), fields['notes'])
        self.assertEqual(before, self.snapshot())
        response = self.client.post(url, dict(fields, action='review'))
        self.assertEqual(response.status_code, 409)
        self.assert_return(response, state)
        response = self.client.post(url, dict(fields, action='prepare', review_confirmed='on'))
        self.assertEqual(response.status_code, 200)
        self.assert_return(response, state)
        self.assertEqual(before, self.snapshot())
        self.assertEqual(response.context['detail_href'], self.detail + state.url())

    def test_read_return_to_personal_does_not_implicitly_enable_it(self):
        before = self.snapshot()
        response = self.client.get(self.detail + self.state(section='personal', personal=False).url())
        returned = self.client.get(response.context['return_href'])
        self.assertContains(returned, 'Personal content is not included')
        self.assertNotContains(returned, self.personal.company)
        self.assertEqual(before, self.snapshot())

    def test_injected_scope_and_return_urls_never_reach_navigation(self):
        query = '?origin=browse&section=%3Cscript%3E&archived=true&personal=yes&next=//evil.invalid/&workspace=999&selected=999&q=discard'
        for path in (self.detail, self.edit):
            response = self.client.get(path + query)
            self.assert_return(response, self.state(archived=False))
            self.assertNotContains(response, 'evil.invalid')
            self.assertNotContains(response, '<script>')
            self.assertNotIn('selected', response.context['query_state'].url())

    def test_missing_application_keeps_safe_browse_return(self):
        state = self.state(personal=True)
        response = self.client.get(reverse('web:application-detail', args=[self.workspace.pk, 999999]) + state.url())
        self.assertEqual(response.status_code, 404)
        self.assert_return(response, state)
        self.assertContains(response, 'Application unavailable', status_code=404)
        self.assertNotContains(response, 'Edit application', status_code=404)

    def test_independent_clients_and_owned_workspaces_do_not_share_return_context(self):
        other = Client(); other.force_login(self.owner)
        second_detail = reverse('web:application-detail', args=[self.second.pk, self.second_app.pk])
        response = other.get(second_detail + self.state(section='network').url())
        self.assertEqual(urlsplit(response.context['return_href']).path, reverse('web:browse', args=[self.second.pk]))
        first = self.client.get(self.detail + self.state(personal=True).url())
        self.assert_return(first, self.state(personal=True))
        self.assertNotContains(first, 'SECOND ONLY')

    def test_navigation_context_never_authorizes_another_workspace_or_section(self):
        state = self.state(section='personal', personal=True)
        before = self.snapshot()
        for route in ('web:application-detail', 'web:application-edit'):
            for workspace, app in ((self.workspace, self.foreign_app), (self.foreign, self.foreign_app),
                                   (self.workspace, self.second_app), (self.workspace, self.personal)):
                path = reverse(route, args=[workspace.pk, app.pk]) + state.url()
                response = self.client.get(path)
                self.assertEqual(response.status_code, 404)
                self.assertNotContains(response, 'FOREIGN ONLY', status_code=404)
                if route == 'web:application-edit':
                    self.assertEqual(self.client.post(path, {'expected_revision': 0, 'notes': 'Denied'}).status_code, 404)
        self.assertEqual(before, self.snapshot())

    def test_csrf_and_anonymous_guards_apply_to_browse_origin(self):
        browser = Client(enforce_csrf_checks=True); browser.force_login(self.owner)
        state = self.state(personal=True)
        before = self.snapshot()
        self.assertEqual(browser.post(self.edit + state.url(), {'expected_revision': 0, 'notes': 'Denied'}).status_code, 403)
        self.client.logout()
        self.assertEqual(self.client.get(self.detail + state.url()).status_code, 302)
        self.assertEqual(self.client.get(self.edit + state.url()).status_code, 302)
        self.assertEqual(before, self.snapshot())

    @override_settings(MFA_REQUIRED=True)
    def test_pending_mfa_cannot_use_browse_origin_as_an_access_grant(self):
        MfaDevice.objects.create(user=self.owner, secret_encrypted='fictional-not-read', confirmed_at=timezone.now())
        self.client.logout()
        self.client.post('/api/auth/login', {'username': self.owner.username, 'password': 'disposable-password'})
        before = self.snapshot()
        state = self.state(personal=True)
        for path in (self.detail, self.edit):
            response = self.client.get(path + state.url())
            self.assertEqual(response.status_code, 302)
            self.assertNotContains(response, self.app.company, status_code=302)
        self.assertEqual(self.client.post(self.edit + state.url(), {'expected_revision': 0, 'notes': 'Denied'}).status_code, 302)
        self.assertEqual(before, self.snapshot())
