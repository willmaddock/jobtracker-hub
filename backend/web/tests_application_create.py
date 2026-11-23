"""Native creation uses the existing transactional authority on disposable data."""
from datetime import timedelta
from unittest.mock import patch
import uuid

from django.db import OperationalError
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from accounts.models import User, Workspace, MfaDevice
from applications.models import Application, Override, StatusHistory
from core.models import ApplicationRequestIntent
from documents.models import Category, CategoryMembership


@override_settings(JTH_GATEWAY=False, MFA_REQUIRED=False)
class ApplicationCreationPageTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user('creator', password='disposable-password')
        cls.other = User.objects.create_user('other-creator')
        cls.workspace = Workspace.objects.create(owner=cls.user, name='Research & development')
        cls.second = Workspace.objects.create(owner=cls.user, name='Second owned workspace')
        cls.foreign = Workspace.objects.create(owner=cls.other, name='FOREIGN WORKSPACE')
        cls.category = Category.objects.create(workspace=cls.workspace, name='Research', section='leads')
        cls.foreign_category = Category.objects.create(workspace=cls.foreign, name='FOREIGN CATEGORY', section='leads')

    def setUp(self):
        self.client.force_login(self.user)
        self.url = reverse('web:application-create', args=[self.workspace.pk])
        self.body = {'company': 'Acme & Partners', 'role_label': 'Engineer', 'status': 'applied',
                     'category_id': '', 'request_key': uuid.uuid4().hex}

    def post(self, **changes):
        return self.client.post(self.url, {**self.body, **changes})

    def snapshot(self):
        return {model._meta.label: list(model.objects.order_by('pk').values())
                for model in [Application, Override, StatusHistory, ApplicationRequestIntent, CategoryMembership]}

    def warning(self):
        Application.objects.create(workspace=self.workspace, section='applications',
            company=self.body['company'], role_label=self.body['role_label'])
        response = self.post()
        self.assertEqual(response.status_code, 409)
        return response.context['challenge']

    def test_get_head_render_shell_form_without_allocation(self):
        before = self.snapshot()
        response = self.client.get(self.url)
        self.assertContains(response, 'New application')
        self.assertTemplateUsed(response, 'web/base.html')
        self.assertContains(response, 'data-private-actor=')
        self.assertIn('no-store', response['Cache-Control'])
        self.assertEqual(len(response.context['form']['request_key'].value()), 43)
        self.assertEqual(self.client.head(self.url).content, b'')
        self.assertEqual(before, self.snapshot())

    def test_create_redirects_to_detail_and_uses_existing_manual_status_derivation(self):
        response = self.post(category_id=self.category.pk)
        self.assertEqual(response.status_code, 303)
        app = Application.objects.get()
        self.assertEqual((app.workspace_id, app.section, app.company),
                         (self.workspace.pk, 'applications', self.body['company']))
        self.assertEqual(app.override.manual_status, 'applied')
        self.assertEqual(app.status_history.get().source, 'manual_create')
        self.assertEqual(app.category_membership.category_id, self.category.pk)
        self.assertEqual(ApplicationRequestIntent.objects.get().actor_id, self.user.pk)
        self.assertTrue(response['Location'].startswith(reverse('web:application-detail', args=[self.workspace.pk, app.pk])))
        self.assertContains(self.client.get(response['Location']), 'Engineer')

    def test_only_company_is_required_and_automatic_status_is_service_owned(self):
        response = self.post(role_label='', status='')
        self.assertEqual(response.status_code, 303)
        app = Application.objects.get()
        self.assertEqual(app.role_label, '')
        self.assertEqual(app.status, 'unknown')
        self.assertFalse(Override.objects.exists())

    def test_invalid_required_company_has_accessible_errors_and_no_writes(self):
        before = self.snapshot()
        response = self.post(company='  ')
        self.assertEqual(response.status_code, 400)
        self.assertContains(response, 'id="id_company_errors"', status_code=400)
        self.assertContains(response, 'aria-invalid="true"', status_code=400)
        self.assertContains(response, 'aria-describedby="id_company_help id_company_errors"', status_code=400)
        self.assertContains(response, 'href="#id_company"', status_code=400)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.post().status_code, 303)  # correction retains the unallocated key

    def test_malformed_fields_use_existing_validation_without_side_effects(self):
        for changes in [{'company': 'x'*256}, {'role_label': 'x'*256}, {'company': 'NUL\x00'},
                        {'status': 'invented'}, {'status': 'ghosted'}, {'category_id': '-1'},
                        {'category_id': 'bad'}, {'request_key': '../bad'}, {'request_key': ''}]:
            with self.subTest(changes=changes):
                before = self.snapshot()
                self.assertEqual(self.post(**changes).status_code, 400)
                self.assertEqual(self.snapshot(), before)

    def test_route_owned_scope_unknown_fields_and_ambiguous_repetition_are_refused(self):
        for field in ['workspace', 'workspace_id', 'owner', 'section', 'notes', 'date_applied']:
            self.assertEqual(self.post(**{field: str(self.foreign.pk)}).status_code, 400)
        self.assertEqual(self.post(company=['one', 'two']).status_code, 400)
        self.assertFalse(Application.objects.exists())
        self.assertFalse(ApplicationRequestIntent.objects.exists())

    def test_repeated_submissions_and_lost_response_replay_create_once(self):
        first = self.post()
        before = self.snapshot()
        for _ in range(3):
            repeated = self.post()
            self.assertEqual(repeated.status_code, 303)
            self.assertEqual(repeated['Location'], first['Location'])
            self.assertEqual(self.snapshot(), before)

    def test_api_and_native_submission_replay_the_same_existing_intent(self):
        body = {'company': self.body['company'], 'role_label': 'Engineer', 'status': 'applied',
                'section': 'applications', 'category_id': None}
        response = self.client.post(f'/api/workspaces/{self.workspace.pk}/applications/', body,
            content_type='application/json', HTTP_IDEMPOTENCY_KEY=self.body['request_key'])
        self.assertEqual(response.status_code, 201)
        before = self.snapshot()
        self.assertEqual(self.post().status_code, 303)
        self.assertEqual(before, self.snapshot())

    def test_two_owned_workspace_tabs_keep_independent_creation_and_replay(self):
        first = self.post()
        second_url = reverse('web:application-create', args=[self.second.pk])
        second = self.client.post(second_url, self.body)
        self.assertEqual((first.status_code, second.status_code), (303, 303))
        self.assertNotEqual(first['Location'], second['Location'])
        self.assertEqual(Application.objects.filter(workspace=self.workspace).count(), 1)
        self.assertEqual(Application.objects.filter(workspace=self.second).count(), 1)
        before = self.snapshot()
        self.assertEqual(self.post()['Location'], first['Location'])
        self.assertEqual(self.client.post(second_url, self.body)['Location'], second['Location'])
        self.assertEqual(before, self.snapshot())

    def test_changed_payload_cannot_reuse_completed_or_pending_request_key(self):
        for pending in [True, False]:
            with self.subTest(pending=pending):
                self.body['request_key'] = uuid.uuid4().hex
                if pending:
                    self.warning()
                else:
                    self.post(role_label='Different role')
                before = self.snapshot()
                response = self.post(company='Changed company')
                self.assertContains(response, 'different details', status_code=409)
                self.assertEqual(before, self.snapshot())
                self.assertNotContains(response, 'value="confirm"', status_code=409)

    def test_duplicate_warning_explicit_confirmation_then_replay(self):
        token = self.warning()
        self.assertEqual(Application.objects.count(), 1)
        warning = self.client.get(self.url)
        self.assertNotContains(warning, 'Possible existing applications')
        response = self.post(action='confirm', challenge=token)
        self.assertEqual(response.status_code, 303)
        self.assertEqual(Application.objects.count(), 2)
        before = self.snapshot()
        self.assertEqual(self.post(action='confirm', challenge=token).status_code, 303)
        self.assertEqual(before, self.snapshot())

    def test_expired_and_stale_challenges_require_deliberate_fresh_review(self):
        token = self.warning()
        intent = ApplicationRequestIntent.objects.get()
        intent.challenge_expires_at = timezone.now()-timedelta(seconds=1)
        intent.save()
        response = self.post(action='confirm', challenge=token)
        self.assertContains(response, 'review expired', status_code=409)
        self.assertContains(response, 'Review matches again', status_code=409)
        refreshed = self.post(action='refresh', challenge=token)
        new_token = refreshed.context['challenge']
        self.assertNotEqual(new_token, token)
        app = Application.objects.get()
        app.role_label = 'Changed by another tab'
        app.save()
        response = self.post(action='confirm', challenge=new_token)
        self.assertContains(response, 'matching applications changed', status_code=409)
        self.assertEqual(Application.objects.count(), 1)

    def test_invalid_or_missing_confirmation_cannot_allocate(self):
        self.warning()
        for changes in [{'action': 'confirm'}, {'action': 'confirm', 'challenge': 'é'},
                        {'action': 'confirm', 'challenge': 'wrong'}, {'action': 'create', 'challenge': 'wrong'},
                        {'action': 'delete'}]:
            self.assertIn(self.post(**changes).status_code, [400, 409])
            self.assertEqual(Application.objects.count(), 1)

    def test_duplicate_candidates_include_archive_and_trash_without_foreign_data(self):
        self.warning()
        app = Application.objects.get()
        app.trashed_at = timezone.now()
        app.save()
        Override.objects.create(application=app, archived=True)
        Application.objects.create(workspace=self.foreign, section='applications',
                                   company='FOREIGN RECORD', role_label='Private')
        response = self.post()
        self.assertContains(response, 'In Trash', status_code=409)
        self.assertContains(response, 'Archived', status_code=409)
        self.assertNotContains(response, 'View existing application', status_code=409)
        self.assertNotContains(response, 'FOREIGN RECORD', status_code=409)

    def test_owner_and_category_checks_do_not_leak_other_workspace_content(self):
        foreign_url = reverse('web:application-create', args=[self.foreign.pk])
        self.assertEqual(self.client.get(foreign_url).status_code, 404)
        self.assertEqual(self.client.post(foreign_url, self.body).status_code, 404)
        self.assertNotContains(self.client.get(self.url), 'FOREIGN CATEGORY')
        self.assertEqual(self.post(category_id=self.foreign_category.pk).status_code, 400)
        self.category.trashed_at = timezone.now()
        self.category.save()
        self.assertEqual(self.post(category_id=self.category.pk).status_code, 400)
        self.assertFalse(Application.objects.exists())

    def test_return_query_encoding_and_selection_are_scoped(self):
        url = self.url+'?view=kanban&sort=quiet&q=R%26D+%2B+C%23&status=applied&status=ghosted&archived=1&selected=99999&next=https://foreign.invalid/'
        response = self.client.get(url)
        self.assertNotIn('selected=', response.context['return_href'])
        response = self.client.post(url, self.body)
        href = response['Location']
        self.assertIn('status=applied&status=ghosted', href)
        self.assertIn('q=R%26D+%2B+C%23', href)
        self.assertIn('view=kanban', href)
        self.assertIn('archived=1', href)
        self.assertNotIn('foreign.invalid', href)
        self.assertContains(self.client.get(href), 'Back to Kanban')
        # A new explicit intent warns; inspecting its candidate retains the same results context.
        self.body['request_key'] = uuid.uuid4().hex
        response = self.client.post(url, self.body)
        self.assertEqual(response.status_code, 409)
        self.assertContains(response, 'q=R%26D+%2B+C%23', status_code=409)
        self.assertContains(response, 'status=applied&amp;status=ghosted', status_code=409)

    def test_input_and_duplicate_warning_are_safely_escaped(self):
        unsafe = '<img src=x onerror=alert(1)>'
        response = self.post(company=unsafe, role_label='x'*256)
        self.assertNotContains(response, unsafe, status_code=400)
        Application.objects.create(workspace=self.workspace, section='applications', company=unsafe, role_label='Engineer')
        response = self.post(company=unsafe)
        self.assertNotContains(response, unsafe, status_code=409)
        self.assertContains(response, '&lt;img', status_code=409)

    def test_replayed_trashed_or_removed_result_does_not_create_replacement(self):
        self.post()
        app = Application.objects.get()
        app.trashed_at = timezone.now()
        app.save()
        self.assertContains(self.post(), 'No replacement was created', status_code=410)
        app.delete()
        self.assertEqual(self.post().status_code, 410)
        self.assertFalse(Application.objects.exists())

    def test_contention_retains_key_and_never_replays_automatically(self):
        with patch('web.application_create_views.request_creation', side_effect=OperationalError('database is locked')) as attempt:
            response = self.post()
        self.assertEqual(attempt.call_count, 1)
        self.assertContains(response, 'Check this submission', status_code=503)
        self.assertContains(response, self.body['request_key'], status_code=503)
        self.assertEqual(self.post(action='reconcile').status_code, 303)

    def test_csrf_enforced_and_unauthenticated_and_unsafe_requests_denied(self):
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.user)
        self.assertEqual(client.post(self.url, self.body).status_code, 403)
        client.get(self.url)
        self.assertEqual(client.post(self.url, self.body,
            HTTP_X_CSRFTOKEN=client.cookies['csrftoken'].value).status_code, 303)
        self.assertEqual(self.client.put(self.url).status_code, 405)
        self.client.logout()
        self.assertEqual(self.client.post(self.url, self.body).status_code, 302)

    @override_settings(MFA_REQUIRED=True)
    def test_pending_and_enrollment_required_sessions_cannot_create(self):
        for enrolled in [False, True]:
            if enrolled:
                MfaDevice.objects.create(user=self.user, secret_encrypted='synthetic-unread-secret', confirmed_at=timezone.now())
            self.client.logout()
            self.client.post('/api/auth/login', {'username': self.user.username, 'password': 'disposable-password'})
            before = self.snapshot()
            self.assertEqual(self.client.get(self.url).status_code, 302)
            self.assertEqual(self.post().status_code, 302)
            self.assertEqual(before, self.snapshot())

    @override_settings(MFA_REQUIRED=True)
    def test_existing_verified_session_is_admitted(self):
        MfaDevice.objects.create(user=self.user, secret_encrypted='synthetic-unread-secret', confirmed_at=timezone.now())
        session = self.client.session
        session['mfa_verified'] = True
        session.save()
        self.assertEqual(self.client.get(self.url).status_code, 200)
        self.assertEqual(self.post().status_code, 303)
