from django.test import TestCase, override_settings
from django.urls import reverse

from accounts.models import User, Workspace
from applications.models import Application, Override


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
        for text in ("+ New application", "/app/account/", "/app/workspaces/new/"):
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
