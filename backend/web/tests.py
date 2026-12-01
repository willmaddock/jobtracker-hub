from datetime import timedelta
from html.parser import HTMLParser
from urllib.parse import parse_qs, urlsplit

from django.http import QueryDict
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from accounts.models import User, Workspace
from applications.models import Application, Override

from .query_state import PipelineQuery


@override_settings(JTH_GATEWAY=False, MFA_REQUIRED=False)
class PrivateHistoryTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user('privacy-owner', password='synthetic-password', is_staff=True,
                                             is_superuser=True)
        self.workspace = Workspace.objects.create(owner=self.user, name='PRIVATE HISTORY WORKSPACE')
        Application.objects.create(workspace=self.workspace, section='applications', company='PRIVATE HISTORY COMPANY')
        self.client.force_login(self.user)

    def test_private_html_and_json_have_conservative_cache_policy_without_payload_changes(self):
        for path in ('/app/', f'/app/w/{self.workspace.pk}/pipeline/', '/app/account/profile/',
                     '/app/account/preferences/', '/admin/accounts/user/', '/api/workspaces/',
                     f'/api/workspaces/{self.workspace.pk}/applications/'):
            for accept in ('text/html', 'application/json') if path.startswith('/api/') else ('text/html',):
                with self.subTest(path=path, accept=accept):
                    response = self.client.get(path, HTTP_ACCEPT=accept, follow=True)
                    self.assertEqual(response.status_code, 200)
                    for directive in ('private', 'no-store', 'no-cache', 'max-age=0', 'must-revalidate'):
                        self.assertIn(directive, response.get('Cache-Control', ''))
                    self.assertEqual(response['Pragma'], 'no-cache')
                    self.assertIn('Cookie', response.get('Vary', ''))
                    if path.startswith('/api/'):
                        self.assertIn('Accept', response['Vary'])
                        if accept == 'application/json':
                            self.assertIsInstance(response.json(), list)
                            self.assertNotIn('X-JTH-Private-Actor', response)

    def test_default_concealment_and_early_guard_cover_native_admin_and_browsable_html(self):
        for path in (f'/app/w/{self.workspace.pk}/pipeline/', '/admin/accounts/user/', '/api/workspaces/'):
            response = self.client.get(path, HTTP_ACCEPT='text/html')
            html = response.content.decode()
            self.assertIn('id="private-history-status"', html)
            self.assertIn('private_history.js', html)
            self.assertIn('private_history.css', html)
            self.assertIn('display:none!important', html)
            self.assertLess(html.index('private_history.js'), html.index('</head>'))
            self.assertEqual(response['X-JTH-Private-Actor'], str(self.user.pk))

    def test_clients_cannot_opt_out_and_status_and_ownership_contracts_remain(self):
        response = self.client.get('/api/workspaces/?private_history=off', HTTP_X_JTH_PRIVATE='off')
        self.assertIn('no-store', response['Cache-Control'])
        response = self.client.get('/app/account/profile/?private_history=off', HTTP_X_JTH_PRIVATE_ACTOR='999')
        self.assertEqual(response['X-JTH-Private-Actor'], str(self.user.pk))
        other = User.objects.create_user('privacy-other')
        foreign = Workspace.objects.create(owner=other, name='FOREIGN PRIVATE')
        self.assertEqual(self.client.get(f'/app/w/{foreign.pk}/pipeline/').status_code, 404)
        self.client.logout()
        self.assertEqual(self.client.get('/api/workspaces/').status_code, 401)

    def test_ordinary_legacy_entries_have_their_own_early_guard_without_native_authority(self):
        # 01A deliberately excluded the legacy root. 01B adds its distinct
        # public/private React lifecycle; the native actor/document protocol stays off.
        for authenticated in (True, False):
            if not authenticated:
                self.client.logout()
            for path in ('/', '/auth/existing/'):
                with self.subTest(authenticated=authenticated, path=path):
                    response = self.client.get(path)
                    self.assertEqual(response.status_code, 200)
                    self.assertNotIn('X-JTH-Private-Actor', response)
                    self.assertContains(response, 'data-private-legacy="true"', count=1)
                    self.assertContains(response, 'data-ordinary-private-history="starting"', count=1)
                    self.assertContains(response, 'body>:not(#ordinary-private-status){display:none!important}')
                    self.assertContains(response, 'id="ordinary-private-status"', count=1)
                    self.assertNotContains(response, 'data-private-actor=')
                    self.assertNotContains(response, 'id="private-history-status"')
                    self.assertNotContains(response, 'window.JTH_GATEWAY_PAGE =')
                    html = response.content.decode()
                    self.assertLess(html.index('/static/web/private_history.js'), html.index('id="root"'))
                    self.assertIn('no-store', response['Cache-Control'])
        # Receiving the public React shell never creates an authenticated session.
        self.assertEqual(self.client.get('/api/auth/me').status_code, 401)
        self.assertEqual(self.client.get('/app/').status_code, 302)

    def test_public_native_auth_and_static_responses_do_not_load_private_guards(self):
        self.client.logout()
        for path in ('/auth/sign-in/', '/auth/help/', '/auth/verify/', '/auth/recovery/',
                     '/auth/enrollment-required/', '/auth/email/', '/auth/verify/email/',
                     '/api/health', '/api/auth/options', '/favicon.svg'):
            response = self.client.get(path)
            self.assertNotIn('X-JTH-Private-Actor', response)
            if not response.streaming:
                self.assertNotIn(b'private_history.js', response.content)
                self.assertNotIn(b'data-private-legacy=', response.content)
                self.assertNotIn(b'data-private-actor=', response.content)

    def test_gateway_root_keeps_its_own_bootstrap_and_context_enforcement(self):
        from types import ModuleType
        from django.test import Client
        from django.urls import include, path
        from gateway.views import index
        urls = ModuleType('privacy_gateway_entry_test')
        urls.urlpatterns = [path('', index), path('', include('gateway.urls'))]
        with override_settings(JTH_GATEWAY=True, ROOT_URLCONF=urls):
            gateway_client = Client(enforce_csrf_checks=True)
            response = gateway_client.get('/')
            self.assertEqual(response.status_code, 200)
            self.assertContains(response, 'window.JTH_GATEWAY_LOGIN = true;')
            self.assertContains(response, 'window.JTH_GATEWAY_PAGE =')
            self.assertContains(response, 'src="/gateway-session.js"')
            self.assertNotContains(response, '/static/web/private_history.js')
            self.assertNotContains(response, 'data-private-legacy=')
            self.assertNotContains(response, 'data-ordinary-private-history=')
            self.assertNotIn('X-JTH-Private-Actor', response)
            self.assertIn('no-store', response['Cache-Control'])
            self.assertEqual(gateway_client.get('/api/gateway/context').status_code, 409)

    def test_gateway_middleware_does_not_apply_native_document_policy(self):
        from .private_history import PrivateHistoryMiddleware
        from django.http import HttpResponse
        from django.test import RequestFactory
        request = RequestFactory().get('/app/')
        request.user = self.user
        with override_settings(JTH_GATEWAY=True):
            response = PrivateHistoryMiddleware(lambda req: HttpResponse('gateway document'))(request)
        self.assertEqual(response.content, b'gateway document')
        self.assertNotIn('Cache-Control', response)

    def test_empty_home_also_has_private_policy(self):
        Application.objects.filter(workspace=self.workspace).delete()
        self.workspace.delete()
        response = self.client.get('/app/')
        self.assertContains(response, 'No tracker yet')
        self.assertIn('no-store', response['Cache-Control'])


class FormFields(HTMLParser):
    """Read the actual successful controls without relying on HTML formatting."""
    def __init__(self, html, form_class=None, form_label=None):
        super().__init__()
        self.active = False
        self.fields = []
        self.form_class, self.form_label = form_class, form_label
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "form":
            self.active = (attrs.get("class") == self.form_class if self.form_class else
                           attrs.get("aria-label") == self.form_label)
        if self.active and tag == "input" and "name" in attrs:
            if attrs.get("type") != "checkbox" or "checked" in attrs:
                self.fields.append((attrs["name"], attrs.get("value", "")))

    def handle_endtag(self, tag):
        if tag == "form":
            self.active = False


class PipelinePageTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.owner = User.objects.create_user("owner", password="x")
        cls.other = User.objects.create_user("other", password="x")
        cls.ws = Workspace.objects.create(owner=cls.owner, name="working-db")
        cls.other_ws = Workspace.objects.create(owner=cls.other, name="private")
        Application.objects.create(workspace=cls.ws, section="applications", company="GCA USA",
                                   role_label="Junior Data Analyst", status="applied")
        Application.objects.create(workspace=cls.other_ws, section="applications", company="Secret Co",
                                   role_label="Spy", status="applied")

    def url(self, ws=None):
        return reverse("web:pipeline", args=[(ws or self.ws).pk])

    def test_anonymous_is_sent_to_sign_in(self):
        response = self.client.get(self.url())
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response["Location"].startswith("/"))

    def test_owner_sees_own_applications_and_counts(self):
        self.client.force_login(self.owner)
        response = self.client.get(self.url())
        self.assertContains(response, "GCA USA")
        self.assertNotContains(response, "Secret Co")
        self.assertEqual(response.context["total"], 1)

    def test_manual_status_override_wins_in_counts_and_rows(self):
        app = Application.objects.get(company="GCA USA")
        Override.objects.create(application=app, manual_status="interviewing")
        self.client.force_login(self.owner)
        response = self.client.get(self.url())
        counts = {s["status"]: s["count"] for s in response.context["stats"]}
        self.assertEqual(counts["interviewing"], 1)
        self.assertEqual(counts["applied"], 0)
        self.assertContains(response, "Interviewing")

    def test_automatic_status_is_used_without_an_override(self):
        self.client.force_login(self.owner)
        response = self.client.get(self.url())
        counts = {s["status"]: s["count"] for s in response.context["stats"]}
        self.assertEqual(counts["applied"], 1)

    def test_other_users_workspace_is_404(self):
        self.client.force_login(self.owner)
        self.assertEqual(self.client.get(self.url(self.other_ws)).status_code, 404)

    def test_trashed_application_is_hidden(self):
        from django.utils import timezone
        Application.objects.filter(company="GCA USA").update(trashed_at=timezone.now())
        self.client.force_login(self.owner)
        self.assertNotContains(self.client.get(self.url()), "GCA USA")

    def test_home_redirects_to_first_workspace(self):
        self.client.force_login(self.owner)
        self.assertRedirects(self.client.get(reverse("web:home")), self.url())

    def test_home_without_workspace_shows_empty_state(self):
        user = User.objects.create_user("new", password="x")
        self.client.force_login(user)
        self.assertContains(self.client.get(reverse("web:home")), "No tracker yet")

    def test_sign_out_requires_post_and_ends_session(self):
        self.client.force_login(self.owner)
        self.assertEqual(self.client.get(reverse("web:sign-out")).status_code, 405)
        self.client.post(reverse("web:sign-out"))
        self.assertEqual(self.client.get(self.url()).status_code, 302)

    @override_settings(MFA_REQUIRED=True)
    def test_pages_are_blocked_until_mfa_is_verified(self):
        self.client.force_login(self.owner)
        response = self.client.get(self.url())
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], "/")


class PipelineViewAndActionTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.owner = User.objects.create_user("owner2", password="x")
        cls.other = User.objects.create_user("other2", password="x")
        cls.ws = Workspace.objects.create(owner=cls.owner, name="working-db")
        cls.other_ws = Workspace.objects.create(owner=cls.other, name="private")
        cls.a = Application.objects.create(workspace=cls.ws, section="applications", company="GCA USA",
                                           role_label="Junior Data Analyst", status="applied")
        cls.b = Application.objects.create(workspace=cls.ws, section="applications", company="Summit Utilities",
                                           role_label="Data Engineer I", status="rejected")
        cls.foreign = Application.objects.create(workspace=cls.other_ws, section="applications",
                                                 company="Secret Co", role_label="Spy", status="applied")

    def url(self):
        return reverse("web:pipeline", args=[self.ws.pk])

    def act(self, app, action, data=None, ws=None):
        return self.client.post(
            reverse("web:application-action", args=[(ws or self.ws).pk, app.pk, action]), data or {})

    def test_list_view_shows_selected_detail(self):
        self.client.force_login(self.owner)
        response = self.client.get(self.url(), {"selected": self.b.pk})
        self.assertEqual(response.context["selected"]["id"], self.b.pk)
        self.assertContains(response, "Data Engineer I")

    def test_kanban_groups_cards_by_effective_status(self):
        Override.objects.create(application=self.a, manual_status="ghosted")
        self.client.force_login(self.owner)
        response = self.client.get(self.url(), {"view": "kanban"})
        cols = {c["status"]: [x["id"] for x in c["cards"]] for c in response.context["columns"]}
        self.assertEqual(cols["ghosted"], [self.a.pk])
        self.assertEqual(cols["rejected"], [self.b.pk])

    def test_status_filter_and_search(self):
        self.client.force_login(self.owner)
        response = self.client.get(self.url(), {"status": "rejected"})
        self.assertEqual([r["id"] for r in response.context["rows"]], [self.b.pk])
        response = self.client.get(self.url(), {"q": "gca"})
        self.assertEqual([r["id"] for r in response.context["rows"]], [self.a.pk])

    def test_set_status_writes_manual_status_and_can_reset(self):
        self.client.force_login(self.owner)
        self.assertEqual(self.act(self.a, "status", {"status": "interviewing"}).status_code, 302)
        self.assertEqual(Override.objects.get(application=self.a).manual_status, "interviewing")
        self.act(self.a, "status", {"status": ""})
        self.assertIsNone(Override.objects.get(application=self.a).manual_status)

    def test_invalid_status_is_404(self):
        self.client.force_login(self.owner)
        self.assertEqual(self.act(self.a, "status", {"status": "bogus"}).status_code, 404)

    def test_follow_up_and_reset_clock(self):
        self.client.force_login(self.owner)
        self.act(self.a, "follow-up")
        self.act(self.a, "reset-clock")
        o = Override.objects.get(application=self.a)
        self.assertEqual(o.next_action, "Follow up")
        self.assertIsNotNone(o.next_action_date)
        self.assertIsNotNone(o.activity_override)

    def test_actions_are_post_only_and_workspace_isolated(self):
        self.client.force_login(self.owner)
        url = reverse("web:application-action", args=[self.ws.pk, self.a.pk, "reset-clock"])
        self.assertEqual(self.client.get(url).status_code, 405)
        # another user's application, and another user's workspace, are both 404
        self.assertEqual(self.act(self.foreign, "reset-clock").status_code, 404)
        self.assertEqual(self.act(self.foreign, "reset-clock", ws=self.other_ws).status_code, 404)
        self.assertFalse(Override.objects.filter(application=self.foreign).exists())

    def test_next_redirect_cannot_leave_the_pipeline(self):
        self.client.force_login(self.owner)
        response = self.act(self.a, "reset-clock", {"next": "https://evil.example/"})
        self.assertEqual(response["Location"], self.url())


class SharedShellTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.owner = User.objects.create_user(
            "shell-owner", password="fixture", first_name="Demo", last_name="User", email="demo@example.test")
        cls.other = User.objects.create_user("shell-other", password="fixture")
        cls.first = Workspace.objects.create(owner=cls.owner, name="Search A")
        cls.second = Workspace.objects.create(owner=cls.owner, name="Search B")
        cls.private = Workspace.objects.create(owner=cls.other, name="Private workspace")
        cls.application = Application.objects.create(
            workspace=cls.first, section="applications", company="Shell Example", role_label="Analyst", status="applied")

    def page(self, workspace=None):
        self.client.force_login(self.owner)
        return self.client.get(reverse("web:pipeline", args=[(workspace or self.first).pk]))

    def test_workspace_disclosure_exposes_only_owned_explicit_urls(self):
        response = self.page()
        self.assertContains(response, 'aria-label="Workspaces"')
        self.assertContains(response, reverse("web:pipeline", args=[self.first.pk]))
        self.assertContains(response, reverse("web:pipeline", args=[self.second.pk]))
        self.assertNotContains(response, reverse("web:pipeline", args=[self.private.pk]))
        self.assertNotContains(response, "Private workspace")
        self.assertContains(response, "Current workspace: Search A")
        other_tab = self.client.get(reverse("web:pipeline", args=[self.second.pk]))
        self.assertContains(other_tab, "Current workspace: Search B")
        self.assertContains(self.client.get(reverse("web:pipeline", args=[self.first.pk])), "Current workspace: Search A")

    def test_shell_provides_named_landmarks_and_existing_navigation(self):
        response = self.page()
        for text in ('Skip to content', 'id="main-content"', 'aria-label="Breadcrumb"',
                     'aria-label="Main navigation"', 'aria-label="Applications"',
                     'aria-label="Account menu for Demo User"', 'aria-label="Open navigation"',
                     'aria-label="Collapse sidebar"'):
            self.assertContains(response, text)
        for template in ("sidebar", "header", "workspace_menu", "account_menu", "breadcrumbs", "messages"):
            self.assertTemplateUsed(response, f"web/includes/{template}.html")
        self.assertContains(response, "Shell Example")
        self.assertContains(response, "Follow Up (+7d)")

    def test_account_disclosure_has_no_unsupported_destinations(self):
        response = self.page()
        self.assertContains(response, "demo@example.test")
        self.assertContains(response, 'value="system"')
        self.assertContains(response, 'value="light"')
        self.assertContains(response, 'value="dark"')
        self.assertContains(response, f'action="{reverse("web:sign-out")}"', count=1)
        self.assertContains(response, 'aria-disabled="true" title="Coming soon">+ Start Fresh')
        self.assertContains(response, reverse('web:profile'))
        self.assertContains(response, reverse('web:preferences'))
        for text in ("+ New application", "/app/account/security/", "/app/workspaces/new/"):
            self.assertNotContains(response, text)

    def test_workspace_less_home_still_has_identity_and_safe_shell(self):
        user = User.objects.create_user("empty-shell", password="fixture")
        self.client.force_login(user)
        response = self.client.get(reverse("web:home"))
        self.assertContains(response, "No tracker yet")
        self.assertContains(response, "Account menu for empty-shell")
        self.assertNotContains(response, '/app/w/')
        self.assertFalse(user.workspaces.exists())

    def test_identity_and_workspace_labels_are_escaped(self):
        self.owner.first_name = '<img src=x onerror=alert(1)>'
        self.owner.save(update_fields=["first_name"])
        self.first.name = '<script>not executable</script>'
        self.first.save(update_fields=["name"])
        response = self.page()
        self.assertContains(response, "&lt;script&gt;not executable&lt;/script&gt;")
        self.assertNotContains(response, "<script>not executable</script>")
        self.assertNotContains(response, '<img src=x onerror=alert(1)>')

    def test_feedback_is_escaped_and_announces_error_or_status(self):
        from django.contrib.messages import ERROR, SUCCESS
        from django.contrib.messages.storage.base import Message
        from django.template.loader import render_to_string

        html = render_to_string("web/includes/messages.html", {"messages": [
            Message(SUCCESS, "Saved fixture"), Message(ERROR, "<script>unsafe</script>")]})
        self.assertIn('role="status"', html)
        self.assertIn('role="alert"', html)
        self.assertIn("&lt;script&gt;unsafe&lt;/script&gt;", html)
        self.assertNotIn("<script>unsafe</script>", html)

    def test_account_sign_out_retains_csrf_enforcement(self):
        from django.test import Client

        client = Client(enforce_csrf_checks=True)
        client.force_login(self.owner)
        page = client.get(reverse("web:pipeline", args=[self.first.pk]))
        self.assertContains(page, 'name="csrfmiddlewaretoken"')
        self.assertEqual(client.post(reverse("web:sign-out")).status_code, 403)
        self.assertEqual(client.post(reverse("web:sign-out"), {
            "csrfmiddlewaretoken": client.cookies["csrftoken"].value}).status_code, 302)
        self.assertNotIn("_auth_user_id", client.session)


class PipelineQueryTests(SimpleTestCase):
    def test_reserved_characters_round_trip_without_extra_parameters_or_fragment(self):
        for text in ('R&D', 'C++', 'C#', '50%', 'München 東京', 'x?selected=99&status=rejected',
                     '\"<script>alert(1)</script>', 'R&D + C# 50% München 東京'):
            with self.subTest(text=text):
                state = PipelineQuery(q=text, status=('applied', 'interviewing'), sort='company',
                                      archived=True, view='kanban', selected=42)
                url = state.url()
                self.assertEqual(urlsplit(url).fragment, '')
                self.assertEqual(PipelineQuery.parse(QueryDict(url[1:])), state)
                self.assertEqual(parse_qs(urlsplit(url).query)['status'], ['applied', 'interviewing'])

    def test_invalid_values_are_normalized_and_unknown_parameters_dropped(self):
        state = PipelineQuery.parse(QueryDict(
            'status=applied&status=bogus&status=applied&status=rejected&sort=bogus&view=bogus&archived=yes&evil=1'))
        self.assertEqual(state.status, ('applied', 'rejected'))
        self.assertEqual(state.sort, 'recent')
        self.assertEqual(state.view, 'list')
        self.assertFalse(state.archived)
        self.assertNotIn('evil', state.url())

    def test_invalid_selected_ids_never_raise_or_survive(self):
        for value in ('', '0', '-1', '1.5', 'abc', '１', '9' * 5000, str(2**63)):
            with self.subTest(value=value[:30]):
                query = QueryDict('', mutable=True)
                query['selected'] = value
                self.assertIsNone(PipelineQuery.parse(query).selected)

    def test_template_fields_escape_values_and_preserve_repeated_keys(self):
        from django.template import Context, Template
        state = PipelineQuery(q='\"><script>unsafe</script>&+#%', status=('applied', 'rejected'), selected=7)
        html = Template('{% load web_ui %}<form class="search">{% pipeline_fields exclude="sort" %}</form>').render(
            Context({'query_state': state}))
        self.assertNotIn('<script>', html)
        self.assertEqual(FormFields(html, form_class='search').fields, state.items(exclude=('sort',)))


class PipelineQueryWorkflowTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.owner = User.objects.create_user('query-owner', password='fixture')
        cls.other = User.objects.create_user('query-other', password='fixture')
        cls.ws = Workspace.objects.create(owner=cls.owner, name='Queries')
        cls.second = Workspace.objects.create(owner=cls.owner, name='Same owner, separate workspace')
        cls.private = Workspace.objects.create(owner=cls.other, name='Private')
        cls.empty = Workspace.objects.create(owner=cls.owner, name='Empty')
        cls.archived_ws = Workspace.objects.create(owner=cls.owner, name='Archived only')
        cls.term = 'R&D + C# 50% München 東京'
        cls.a = Application.objects.create(workspace=cls.ws, section='applications', company=cls.term,
                                           role_label='Analyst', status='applied')
        cls.b = Application.objects.create(workspace=cls.ws, section='applications', company=cls.term,
                                           role_label='Engineer', status='interviewing')
        cls.archived = Application.objects.create(workspace=cls.ws, section='applications', company=cls.term,
                                                  role_label='Archived role', status='rejected')
        Override.objects.create(application=cls.archived, archived=True)
        cls.unrelated = Application.objects.create(workspace=cls.ws, section='applications', company='Unrelated',
                                                   role_label='Draft', status='drafted')
        cls.foreign = Application.objects.create(workspace=cls.second, section='applications', company='FOREIGN SECRET',
                                                 role_label='Other workspace', status='applied')
        cls.private_app = Application.objects.create(workspace=cls.private, section='applications', company='PRIVATE SECRET',
                                                     role_label='Other user', status='applied')
        cls.trashed = Application.objects.create(workspace=cls.ws, section='applications', company='TRASH SECRET',
                                                 role_label='Trashed', status='applied', trashed_at=timezone.now())
        cls.outside_pipeline = Application.objects.create(workspace=cls.ws, section='personal', company='SECTION SECRET',
                                                          role_label='Not in Pipeline', status='unknown')
        only = Application.objects.create(workspace=cls.archived_ws, section='applications', company='Archive only',
                                          role_label='Archived', status='applied')
        Override.objects.create(application=only, archived=True)
        today = timezone.localdate()
        Override.objects.create(application=cls.a, date_applied_mode='manual', date_applied=today-timedelta(days=10))
        Override.objects.create(application=cls.b, date_applied_mode='manual', date_applied=today-timedelta(days=3))

    def setUp(self):
        self.client.force_login(self.owner)

    def url(self, ws=None):
        return reverse('web:pipeline', args=[(ws or self.ws).pk])

    def state(self, **changes):
        return PipelineQuery(q=self.term, status=('applied', 'interviewing'), sort='company',
                             archived=True, selected=self.b.pk).updated(**changes)

    def get(self, state=None, ws=None):
        return self.client.get(self.url(ws) + (state.url() if state else ''))

    def test_generated_navigation_preserves_complete_state_and_list_kanban_parity(self):
        state = self.state()
        response = self.get(state)
        self.assertEqual({r['id'] for r in response.context['rows']}, {self.a.pk, self.b.pk})
        self.assertEqual(response.context['total'], 4)
        self.assertEqual(response.context['selected']['id'], self.b.pk)
        for key, view in [('list_href', 'list'), ('kanban_href', 'kanban')]:
            self.assertEqual(PipelineQuery.parse(QueryDict(response.context[key][1:])), state.updated(view=view))
        board = self.client.get(self.url() + response.context['kanban_href'])
        self.assertEqual({r['id'] for c in board.context['columns'] for r in c['cards']}, {self.a.pk, self.b.pk})
        self.assertIsNone(board.context['selected'])
        self.assertEqual(board.context['query_state'].selected, self.b.pk)
        back = self.client.get(self.url() + board.context['list_href'])
        self.assertEqual(back.context['selected']['id'], self.b.pk)
        for row in board.context['rows']:
            opened = self.client.get(self.url() + row['href'])
            self.assertEqual(opened.context['selected']['id'], row['id'])
            self.assertEqual(opened.context['query_state'], state.updated(selected=row['id']))

    def test_search_and_sort_forms_preserve_all_other_query_parameters(self):
        state = self.state(view='kanban')
        response = self.get(state)
        html = response.content.decode()
        self.assertEqual(FormFields(html, form_class='search').fields,
                         [('q', state.q)] + state.items(exclude=('q',)))
        self.assertEqual(FormFields(html, form_label='Sort and archive filters').fields,
                         state.items(exclude=('sort', 'archived')) + [('archived', '1')])
        submitted = QueryDict('', mutable=True)
        for name, value in FormFields(html, form_class='search').fields:
            submitted.appendlist(name, value)
        searched = self.client.get(self.url(), submitted)
        self.assertEqual(searched.context['query_state'], state)

    def test_status_toggles_preserve_other_filters_and_allow_multiple_values(self):
        response = self.get(self.state())
        chips = {c['status']: c for c in response.context['chips']}
        removed = self.client.get(self.url() + chips['applied']['href'])
        self.assertEqual(removed.context['query_state'].status, ('interviewing',))
        self.assertEqual([r['id'] for r in removed.context['rows']], [self.b.pk])
        added = self.client.get(self.url() + chips['rejected']['href'])
        self.assertEqual(added.context['query_state'], self.state(status=('applied', 'interviewing', 'rejected')))
        self.assertEqual({r['id'] for r in added.context['rows']}, {self.a.pk, self.b.pk, self.archived.pk})

    def test_unavailable_selections_never_render_or_propagate(self):
        invalid = [self.foreign.pk, self.private_app.pk, self.trashed.pk, self.outside_pipeline.pk,
                   self.archived.pk, self.unrelated.pk, 99999999]
        for view in ('list', 'kanban'):
            for wanted in invalid:
                with self.subTest(view=view, wanted=wanted):
                    response = self.get(self.state(view=view, archived=False, selected=wanted))
                    state = response.context['query_state']
                    self.assertIn(state.selected, (self.a.pk, self.b.pk, None))
                    for secret in ('FOREIGN SECRET', 'PRIVATE SECRET', 'TRASH SECRET', 'SECTION SECRET'):
                        self.assertNotContains(response, secret)
                    self.assertNotIn(f'selected={wanted}', response.context['back'])
                    if view == 'kanban':
                        self.assertIsNone(state.selected)

    def test_invalid_selection_text_has_safe_default_and_never_raises(self):
        for value in ('abc', '-2', '0', '9' * 5000, str(2**63)):
            with self.subTest(value=value[:20]):
                response = self.client.get(self.url(), {'selected': value, 'sort': 'bogus', 'view': 'bogus'})
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.context['selected']['id'], self.b.pk)
                self.assertEqual(response.context['query_state'].sort, 'recent')

    def test_filter_removing_selection_clears_it_and_empty_actions_have_safe_state(self):
        response = self.get(self.state(q='No such application'))
        self.assertIsNone(response.context['selected'])
        self.assertIsNone(response.context['query_state'].selected)
        self.assertContains(response, 'data-empty-state="filtered"')
        cleared = self.client.get(self.url() + response.context['clear_filters_href'])
        self.assertEqual(cleared.context['query_state'].q, '')
        self.assertEqual(cleared.context['query_state'].status, ())
        self.assertFalse(cleared.context['show_archived'])
        self.assertEqual(cleared.context['sort'], 'company')

    def test_empty_workspace_filtered_and_archived_states_are_distinct(self):
        self.assertContains(self.get(ws=self.empty), 'data-empty-state="workspace"')
        self.assertContains(self.get(PipelineQuery(q='missing')), 'data-empty-state="filtered"')
        archive = self.get(ws=self.archived_ws)
        self.assertContains(archive, 'data-empty-state="archived"')
        included = self.client.get(self.url(self.archived_ws) + archive.context['include_archived_href'])
        self.assertContains(included, 'Archive only')
        self.assertNotContains(included, 'data-empty-state=')
        # A status-only miss is filtered-empty even without a search term.
        self.assertContains(self.get(PipelineQuery(status=('ghosted',))), 'data-empty-state="filtered"')
        archived_match = self.get(PipelineQuery(status=('rejected',)))
        self.assertContains(archived_match, 'Archived applications are excluded.')
        self.assertContains(self.client.get(self.url() + archived_match.context['include_archived_href']), 'Archived role')

    def test_special_character_queries_render_and_round_trip_as_literal_text(self):
        for term in ('&', '+', '#', '%', 'München', '東京', self.term):
            with self.subTest(term=term):
                response = self.get(self.state(q=term))
                self.assertEqual({r['id'] for r in response.context['rows']}, {self.a.pk, self.b.pk})
                next_page = self.client.get(self.url() + response.context['kanban_href'])
                self.assertEqual(next_page.context['q'], term)
        self.assertNotContains(self.get(PipelineQuery(q='\"><script>unsafe</script>')), '<script>unsafe</script>')

    def test_activity_labels_follow_existing_reset_applied_activity_precedence(self):
        override = Override.objects.get(application=self.a)
        override.activity_override = timezone.localdate()
        override.save(update_fields=['activity_override'])
        self.unrelated.last_activity_date = timezone.localdate()-timedelta(days=4)
        self.unrelated.save(update_fields=['last_activity_date'])
        for view in ('list', 'kanban'):
            response = self.get(PipelineQuery(view=view))
            rows = {r['id']: r for r in response.context['rows']}
            self.assertEqual(rows[self.a.pk]['activity_label'], '0d since activity reset')
            self.assertEqual(rows[self.b.pk]['activity_label'], '3d since date applied')
            self.assertEqual(rows[self.unrelated.pk]['activity_label'], '4d since last activity')
            self.assertContains(response, '0d since activity reset')
        override.refresh_from_db()
        self.assertEqual(override.date_applied, timezone.localdate()-timedelta(days=10))

    def test_unknown_activity_remains_unknown_without_manufactured_dates(self):
        response = self.get(PipelineQuery(selected=self.unrelated.pk))
        self.assertEqual(response.context['selected']['activity_label'], '')
        self.assertIsNone(response.context['selected']['days_since_activity'])
        self.assertContains(response, 'Date applied not known')

    def test_sorting_semantics_are_unchanged(self):
        self.assertEqual([r['id'] for r in self.get(PipelineQuery()).context['rows']],
                         [self.b.pk, self.a.pk, self.unrelated.pk])
        self.assertEqual([r['id'] for r in self.get(PipelineQuery(sort='quiet')).context['rows']],
                         [self.a.pk, self.b.pk, self.unrelated.pk])

    def test_existing_actions_keep_query_context_and_workspace_isolation(self):
        state = self.state()
        page = self.get(state)
        for action, data in [('follow-up', {}), ('reset-clock', {}), ('status', {'status': 'applied'})]:
            with self.subTest(action=action):
                response = self.client.post(reverse('web:application-action', args=[self.ws.pk, self.b.pk, action]),
                                            {**data, 'next': page.context['back']})
                self.assertEqual(response['Location'], self.url() + state.url())
                followed = self.client.get(response['Location'])
                self.assertEqual(followed.context['query_state'], state)
        self.assertFalse(Override.objects.filter(application=self.foreign).exists())
        self.assertFalse(Override.objects.filter(application=self.private_app).exists())

    def test_query_state_does_not_bypass_workspace_ownership(self):
        response = self.get(self.state(selected=self.a.pk), ws=self.private)
        self.assertEqual(response.status_code, 404)
        own_tab = self.get(self.state())
        other_tab = self.get(PipelineQuery(selected=self.a.pk), ws=self.second)
        self.assertEqual(other_tab.context['selected']['id'], self.foreign.pk)
        self.assertEqual(own_tab.context['selected']['id'], self.b.pk)


class ReadOnlyAccountPageTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.owner = User.objects.create_user('account-owner', password='fixture', first_name='Demo',
                                            last_name='Person', email='owner@example.test')
        cls.other = User.objects.create_user('account-other', password='fixture', first_name='PRIVATE PERSON',
                                            email='private@example.test')
        cls.ws = Workspace.objects.create(owner=cls.owner, name='Account workspace A')
        cls.second = Workspace.objects.create(owner=cls.owner, name='Account workspace B')
        cls.private = Workspace.objects.create(owner=cls.other, name='PRIVATE WORKSPACE')

    def setUp(self):
        self.client.force_login(self.owner)

    def pages(self):
        return [reverse('web:profile'), reverse('web:preferences')]

    def test_named_routes_and_existing_shell_render(self):
        self.assertEqual(reverse('web:profile'), '/app/account/profile/')
        self.assertEqual(reverse('web:preferences'), '/app/account/preferences/')
        for url, title in zip(self.pages(), ['My profile', 'Preferences']):
            with self.subTest(url=url):
                response = self.client.get(url)
                self.assertContains(response, f'<h1>{title}</h1>')
                self.assertContains(response, 'aria-label="Account pages"')
                self.assertContains(response, 'aria-label="Breadcrumb"')
                self.assertTemplateUsed(response, 'web/base.html')
                self.assertContains(response, 'id="mobile-nav-toggle"')
                self.assertContains(response, 'Skip to content')
                self.assertIn('no-store', response['Cache-Control'])

    def test_profile_displays_only_current_user_existing_fields(self):
        response = self.client.get(reverse('web:profile'), {'user': self.other.pk, 'user_id': self.other.pk})
        for text in ['Demo Person', 'account-owner', 'owner@example.test', 'Member since', 'Account information is read-only.']:
            self.assertContains(response, text)
        for text in ['PRIVATE PERSON', 'private@example.test', 'PRIVATE WORKSPACE', self.owner.password]:
            self.assertNotContains(response, text)
        self.assertNotContains(response, 'name="email"')
        self.assertNotContains(response, 'name="password"')
        self.assertNotContains(response, 'type="text"')

    def test_account_switch_does_not_disclose_previous_identity(self):
        self.client.get(reverse('web:profile'))
        self.client.force_login(self.other)
        response = self.client.get(reverse('web:profile'))
        self.assertContains(response, 'PRIVATE PERSON')
        self.assertNotContains(response, 'owner@example.test')
        self.assertNotContains(response, 'Account workspace A')

    def test_identity_fields_are_escaped(self):
        self.owner.first_name = '<script>never execute</script>'
        self.owner.email = '\"><img src=x onerror=alert(1)>'
        self.owner.save(update_fields=['first_name', 'email'])
        response = self.client.get(reverse('web:profile'))
        self.assertContains(response, '&lt;script&gt;never execute&lt;/script&gt;')
        self.assertNotContains(response, '<script>never execute</script>')
        self.assertNotContains(response, '<img src=x')

    def test_missing_optional_identity_is_honest_and_username_remains_available(self):
        self.owner.first_name = self.owner.last_name = self.owner.email = ''
        self.owner.save(update_fields=['first_name', 'last_name', 'email'])
        response = self.client.get(reverse('web:profile'))
        self.assertContains(response, 'Not provided', count=2)
        self.assertContains(response, 'Account menu for account-owner')

    def test_account_pages_without_workspace_do_not_create_one(self):
        empty = User.objects.create_user('no-workspace-account', password='fixture')
        self.client.force_login(empty)
        for url in self.pages():
            response = self.client.get(url)
            self.assertEqual(response.status_code, 200)
            self.assertNotContains(response, '/app/w/')
            self.assertFalse(empty.workspaces.exists())

    def test_explicit_workspace_context_is_owned_and_independent_across_tabs(self):
        for url in self.pages():
            first = self.client.get(url, {'workspace': self.ws.pk})
            second = self.client.get(url, {'workspace': self.second.pk})
            again = self.client.get(url, {'workspace': self.ws.pk})
            self.assertEqual(first.context['workspace'], self.ws)
            self.assertEqual(second.context['workspace'], self.second)
            self.assertEqual(again.context['workspace'], self.ws)
            self.assertEqual(first.context['profile_href'], reverse('web:profile') + f'?workspace={self.ws.pk}')
            for value in (self.private.pk, 999999, 'invalid', '-1', '0', '', '9' * 5000):
                with self.subTest(url=url, value=str(value)[:20]):
                    self.assertEqual(self.client.get(url, {'workspace': value}).status_code, 404)

    def test_account_disclosure_links_only_supported_pages_once(self):
        response = self.client.get(reverse('web:pipeline', args=[self.ws.pk]))
        for url in self.pages():
            self.assertContains(response, f'href="{url}?workspace={self.ws.pk}"', count=1)
        for url in ('/app/account/security/', '/app/account/password/', '/app/account/devices/', '/app/account/delete/'):
            self.assertNotContains(response, url)
        self.assertContains(response, 'name="csrfmiddlewaretoken"')
        self.assertContains(response, f'action="{reverse("web:sign-out")}"', count=1)

    def test_preferences_reuse_browser_theme_controls_without_write_form(self):
        response = self.client.get(reverse('web:preferences'))
        for theme in ('system', 'light', 'dark'):
            self.assertContains(response, f'name="page-theme" value="{theme}" data-theme-set="{theme}"')
        self.assertContains(response, 'Your choice is saved in this browser')
        self.assertContains(response, 'System follows your device')
        self.assertNotContains(response, 'action="/app/account/preferences/')
        self.assertNotContains(response, 'Save changes')

    def test_get_head_and_rejected_mutations_preserve_stored_data(self):
        before = list(User.objects.values())
        workspace_before = list(Workspace.objects.values())
        for url in self.pages():
            self.assertEqual(self.client.get(url).status_code, 200)
            self.assertEqual(self.client.head(url).status_code, 200)
            for method in ('post', 'put', 'patch', 'delete'):
                response = getattr(self.client, method)(url, {'email': 'changed@example.test', 'theme': 'dark'})
                self.assertEqual(response.status_code, 405)
        self.assertEqual(list(User.objects.values()), before)
        self.assertEqual(list(Workspace.objects.values()), workspace_before)

    def test_anonymous_and_expired_sessions_cannot_read_account_pages(self):
        self.client.logout()
        for url in self.pages():
            self.assertRedirects(self.client.get(url), '/?next=' + url, fetch_redirect_response=False)
        self.client.force_login(self.owner)
        session = self.client.session
        session.set_expiry(-1)
        session.save()
        for url in self.pages():
            self.assertEqual(self.client.get(url).status_code, 302)

    @override_settings(MFA_REQUIRED=True)
    def test_password_only_session_is_blocked_and_verified_session_is_admitted(self):
        for url in self.pages():
            self.assertRedirects(self.client.get(url), '/', fetch_redirect_response=False)
        session = self.client.session
        session['mfa_verified'] = True
        session.save()
        for url in self.pages():
            self.assertEqual(self.client.get(url).status_code, 200)

    @override_settings(MFA_REQUIRED=True)
    def test_enrollment_required_login_cannot_read_account_pages(self):
        from rest_framework.test import APIClient
        client = APIClient(enforce_csrf_checks=True)
        token = client.get('/api/auth/csrf').json()['csrfToken']
        response = client.post('/api/auth/login', {'username': self.owner.username, 'password': 'fixture'},
                               format='json', HTTP_X_CSRFTOKEN=token)
        self.assertTrue(response.json()['mfa_enrollment_required'])
        for url in self.pages():
            self.assertRedirects(client.get(url), '/', fetch_redirect_response=False)

    @override_settings(MFA_REQUIRED=True)
    def test_pending_second_factor_cannot_read_account_pages(self):
        import time
        from accounts import mfa, totp
        from rest_framework.test import APIClient
        secret, _ = mfa.begin_enrollment(self.owner)
        past = time.time() - 90
        mfa.confirm_enrollment(self.owner, totp.totp_at(secret, past), now=past)
        client = APIClient(enforce_csrf_checks=True)
        token = client.get('/api/auth/csrf').json()['csrfToken']
        response = client.post('/api/auth/login', {'username': self.owner.username, 'password': 'fixture'},
                               format='json', HTTP_X_CSRFTOKEN=token)
        self.assertTrue(response.json()['mfa_required'])
        self.assertNotIn('_auth_user_id', client.session)
        for url in self.pages():
            self.assertEqual(client.get(url).status_code, 302)
