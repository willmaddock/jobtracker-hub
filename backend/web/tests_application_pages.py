"""UI-04A read-only detail, ownership and navigation contracts on disposable data."""
from datetime import timedelta
from html.parser import HTMLParser
from urllib.parse import parse_qs, urlencode, urlsplit
from unittest import mock

from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from django.utils.html import escape

from accounts.models import MfaDevice, User, Workspace
from applications.models import Application, CompanyAlias, Override, StatusHistory
from documents.models import Document


class Links(HTMLParser):
    def __init__(self, response):
        super().__init__()
        self.links = []
        self.feed(response.content.decode())

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            self.links.append(dict(attrs))

    def by_class(self, name):
        return next(link["href"] for link in self.links if name in link.get("class", "").split())


@override_settings(JTH_GATEWAY=False, MFA_REQUIRED=False)
class ApplicationDetailTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.owner = User.objects.create_user("detail-owner", password="disposable-password")
        cls.other = User.objects.create_user("detail-other", password="disposable-password")
        cls.workspace = Workspace.objects.create(owner=cls.owner, name="Research & development")
        cls.second = Workspace.objects.create(owner=cls.owner, name="Second owned workspace")
        cls.foreign = Workspace.objects.create(owner=cls.other, name="FOREIGN WORKSPACE")
        cls.application = Application.objects.create(
            workspace=cls.workspace, section="applications", company="R&D + C# 50% München 東京",
            role_label="Research Analyst", status="applied")
        cls.second_app = Application.objects.create(
            workspace=cls.second, section="applications", company="SECOND WORKSPACE RECORD")
        cls.foreign_app = Application.objects.create(
            workspace=cls.foreign, section="applications", company="FOREIGN APPLICATION")
        cls.override = Override.objects.create(
            application=cls.application, manual_status="ghosted", date_applied_mode="manual",
            date_applied=timezone.localdate() - timedelta(days=7), activity_override=timezone.localdate(),
            notes="First line\nSecond line", next_action="Contact recruiter",
            next_action_date=timezone.localdate() + timedelta(days=2))
        for index in range(10):
            StatusHistory.objects.create(application=cls.application, status="applied",
                                         source=f"event-{index}",
                                         changed_at=timezone.now() - timedelta(days=10-index))

    def setUp(self):
        self.client.force_login(self.owner)

    def url(self, workspace=None, application=None):
        return reverse("web:application-detail", args=[
            (workspace or self.workspace).pk, (application or self.application).pk])

    def domain_snapshot(self):
        return {model._meta.label: list(model.objects.order_by("pk").values())
                for model in [Application, Override, StatusHistory, CompanyAlias, Workspace, Document, MfaDevice]}

    def test_named_route_projects_existing_metadata_notes_and_complete_history(self):
        response = self.client.get(self.url())
        self.assertEqual(self.url(), f"/app/w/{self.workspace.pk}/applications/{self.application.pk}/")
        self.assertContains(response, "Research Analyst")
        self.assertContains(response, "First line\nSecond line")
        self.assertContains(response, "Manual override")
        self.assertContains(response, "Ghosted")
        self.assertContains(response, "Days since activity reset")
        self.assertContains(response, "Contact recruiter")
        self.assertEqual(len(response.context["application"]["history"]), 10)
        self.assertLess(response.content.index(b"event-9"), response.content.index(b"event-0"))
        self.assertTemplateUsed(response, "web/base.html")
        self.assertTemplateUsed(response, "web/includes/application_summary.html")
        self.assertContains(response, "data-private-actor=")
        self.assertIn("no-store", response["Cache-Control"])

    def test_projection_reuses_company_alias_and_automatic_status_without_writing(self):
        CompanyAlias.objects.create(workspace=self.workspace, alias=self.application.company,
                                    canonical="Canonical & company")
        self.override.delete()
        before = self.domain_snapshot()
        response = self.client.get(self.url())
        self.assertContains(response, "Canonical &amp; company")
        self.assertContains(response, "Automatic")
        self.assertEqual(response.context["application"]["effective_status"], "applied")
        self.assertEqual(self.domain_snapshot(), before)

    def test_workspace_and_child_identifiers_are_independently_scoped(self):
        for workspace, app in [(self.workspace, self.second_app), (self.workspace, self.foreign_app),
                               (self.foreign, self.foreign_app), (self.foreign, self.application)]:
            with self.subTest(workspace=workspace.pk, app=app.pk):
                response = self.client.get(self.url(workspace, app))
                self.assertEqual(response.status_code, 404)
                self.assertNotContains(response, "FOREIGN APPLICATION", status_code=404)
                self.assertNotContains(response, "SECOND WORKSPACE RECORD", status_code=404)
        self.assertContains(self.client.get(self.url(self.second, self.second_app)), "SECOND WORKSPACE RECORD")

    def test_missing_trashed_and_non_application_records_have_same_safe_error(self):
        other_section = Application.objects.create(workspace=self.workspace, section="credentials",
                                                    company="PRIVATE CREDENTIAL RECORD")
        trashed = Application.objects.create(workspace=self.workspace, section="applications",
                                             company="TRASHED RECORD", trashed_at=timezone.now())
        for pk in [0, 999999, 2**80, other_section.pk, trashed.pk, self.foreign_app.pk]:
            with self.subTest(pk=pk):
                url = reverse("web:application-detail", args=[self.workspace.pk, pk])
                response = self.client.get(url, {"selected": self.foreign_app.pk, "q": "R&D"})
                self.assertContains(response, "Application unavailable", status_code=404)
                self.assertNotContains(response, "PRIVATE CREDENTIAL RECORD", status_code=404)
                self.assertNotContains(response, "TRASHED RECORD", status_code=404)
                self.assertIsNone(response.context["query_state"].selected)
                self.assertNotIn("selected", parse_qs(urlsplit(Links(response).by_class("detail-back")).query))

    def test_get_head_and_rejected_unsafe_methods_preserve_domain_records(self):
        before = self.domain_snapshot()
        self.assertEqual(self.client.get(self.url()).status_code, 200)
        response = self.client.head(self.url())
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, b"")
        for method in ["post", "put", "patch", "delete"]:
            self.assertEqual(getattr(self.client, method)(self.url(), {"status": "rejected"}).status_code, 405)
        self.assertEqual(self.domain_snapshot(), before)

    def test_concurrent_trash_between_lookup_and_projection_has_safe_missing_state(self):
        from core.services import load_applications

        def concurrent_trash(queryset):
            Application.objects.filter(pk=self.application.pk).update(trashed_at=timezone.now())
            return load_applications(queryset)

        with mock.patch("web.application_views.load_applications", side_effect=concurrent_trash):
            response = self.client.get(self.url())
        self.assertContains(response, "Application unavailable", status_code=404)
        self.assertNotContains(response, "Research Analyst", status_code=404)
        self.assertEqual(StatusHistory.objects.filter(application=self.application).count(), 10)

    def test_all_user_controlled_presentation_is_escaped(self):
        self.application.company = '<script>alert("company")</script>'
        self.application.role_label = '<img src=x onerror="role()">'
        self.application.save(update_fields=["company", "role_label"])
        self.override.notes = '<script>alert("notes")</script>\n& next line'
        self.override.next_action = '<svg onload="action()">'
        self.override.save()
        StatusHistory.objects.create(application=self.application, changed_at=timezone.now(),
                                     status="applied", source='<img src="history">')
        response = self.client.get(self.url())
        for unsafe in [self.application.company, self.application.role_label, self.override.notes,
                       self.override.next_action, '<img src="history">']:
            self.assertNotIn(unsafe.encode(), response.content)
        self.assertContains(response, "&lt;script&gt;")
        self.assertContains(response, "&amp; next line")

    def test_empty_optional_content_is_explicit(self):
        app = Application.objects.create(workspace=self.workspace, section="applications", company="Empty fields")
        response = self.client.get(self.url(application=app))
        self.assertContains(response, "No notes have been added.")
        self.assertContains(response, "No status changes recorded yet.")
        self.assertContains(response, "Unknown")
        self.assertContains(response, "Not provided")

    def test_archive_is_presented_separately_from_status(self):
        self.override.archived = True
        self.override.save(update_fields=["archived"])
        response = self.client.get(self.url(), {"archived": "1"})
        self.assertContains(response, "Archived application.")
        self.assertContains(response, "Ghosted")
        self.assertTrue(response.context["application"]["archived"])

    def test_back_breadcrumb_and_view_links_preserve_encoded_query_state(self):
        for view in ["list", "kanban"]:
            params = {"q": "R&D + C# 50% München 東京", "status": ["applied", "ghosted"],
                      "sort": "quiet", "archived": "1", "view": view, "selected": self.application.pk}
            response = self.client.get(self.url() + "?" + urlencode(params, doseq=True))
            links = Links(response)
            expected = {k: [str(v)] if not isinstance(v, list) else v for k, v in params.items()}
            back = links.by_class("detail-back")
            self.assertEqual(urlsplit(back).path, reverse("web:pipeline", args=[self.workspace.pk]))
            self.assertEqual(parse_qs(urlsplit(back).query), expected)
            self.assertContains(response, f'<li><a href="{escape(back)}">Applications</a></li>', html=True)
            for target_view in ["list", "kanban"]:
                href = response.context[target_view + "_href"]
                self.assertEqual(parse_qs(urlsplit(href).query), {**expected, "view": [target_view]})

    def test_foreign_or_malformed_selection_never_overrides_the_authorized_route(self):
        for value in [self.foreign_app.pk, "bad", "-1", "0", "9" * 100]:
            response = self.client.get(self.url(), {"selected": value, "next": "https://foreign.invalid/"})
            self.assertEqual(response.context["query_state"].selected, self.application.pk)
            href = Links(response).by_class("detail-back")
            self.assertEqual(parse_qs(urlsplit(href).query)["selected"], [str(self.application.pk)])
            self.assertNotIn("next=", href)

    def test_list_and_kanban_detail_links_keep_their_original_view(self):
        for view in ["list", "kanban"]:
            response = self.client.get(reverse("web:pipeline", args=[self.workspace.pk]),
                                       {"view": view, "q": "R&D", "status": ["applied", "ghosted"]})
            href = Links(response).by_class("application-detail-link")
            self.assertEqual(urlsplit(href).path, self.url())
            self.assertEqual(parse_qs(urlsplit(href).query), {
                "q": ["R&D"], "status": ["applied", "ghosted"], "sort": ["recent"],
                "view": [view], "selected": [str(self.application.pk)]})

    def test_anonymous_access_never_displays_application_content(self):
        self.client.logout()
        response = self.client.get(self.url())
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response["Location"].startswith("/?next="))
        self.assertNotContains(response, "Research Analyst", status_code=302)

    @override_settings(MFA_REQUIRED=True)
    def test_unverified_and_pending_mfa_are_denied_then_verified_session_is_admitted(self):
        self.assertEqual(self.client.get(self.url())["Location"], "/")
        MfaDevice.objects.create(user=self.owner, secret_encrypted="synthetic-unread-secret",
                                confirmed_at=timezone.now())
        self.client.logout()
        primary = self.client.post("/api/auth/login", {"username": self.owner.username,
                                                       "password": "disposable-password"})
        self.assertEqual(primary.status_code, 200)
        self.assertTrue(primary.json()["mfa_required"])
        response = self.client.get(self.url())
        self.assertEqual(response.status_code, 302)
        self.assertNotContains(response, "Research Analyst", status_code=302)
        self.client.force_login(self.owner)
        session = self.client.session
        session.pop("mfa_pending", None)
        session["mfa_verified"] = True
        session.save()
        self.assertContains(self.client.get(self.url()), "Research Analyst")

    @override_settings(MFA_REQUIRED=True)
    def test_enrollment_required_session_is_not_admitted(self):
        self.client.logout()
        primary = self.client.post("/api/auth/login", {"username": self.owner.username,
                                                       "password": "disposable-password"})
        self.assertTrue(primary.json()["mfa_enrollment_required"])
        self.assertEqual(self.client.get(self.url())["Location"], "/")
